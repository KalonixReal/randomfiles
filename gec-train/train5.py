#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Tagger training v5: SCALED-UP, STAGED ("in parts") training.

Part A (stage A): general mixture — synthetic corruption + authored + GLM
  distilled errors + hard negatives (same pipeline as train4).
Part B (stage B): REAL annotated learner data — FCE train 25,496 sentences
  (BEA-19 FCE v2.1, human-annotated) upweighted x2 + authored x2 +
  hard negatives to keep clean-text false alerts suppressed.

Scale via env (see CONFIG block). proj_to_d removes the legacy 96-dim
encoder bottleneck for scaled models.

Optimizations: EMA weight averaging (best of raw/EMA wins the best slot),
label smoothing, optional bf16 autocast (auto-benchmarked per CPU),
length-bucketed batches, resumable chunks (--budget seconds/invocation).

Per-epoch eval: internal dev (251) + fce_dev_probe (464 real sentences,
never trained) + hard-negative FA probe.
Selection key: 0.5*dev_f05 + 0.5*probe_f05 - 2*max(0, dev_FA-0.01) - neg_fa.

Saves checkpoints/tr5_{a,b}_{last,best}.pt. `last` carries optimizer + EMA
shadow for resume; `best` is model-only (no optimizer state).
"""
import argparse
import json
import math
import os
import sys
import time
import random
from collections import Counter

import torch
import torch.nn.functional as F

torch.set_num_threads(int(os.environ.get("GEC_THREADS", "2")))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from gec_model import TinyTransformerTagger, Vocab, tokenize
from train_models import evaluate

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "data_built")
CKPT = os.path.join(HERE, "checkpoints")
os.makedirs(CKPT, exist_ok=True)  # fresh clones / CI runners lack this dir

# ------------------------------------------------------------------ CONFIG
MODEL_CFG = dict(
    d=int(os.environ.get("GEC_D", 192)),
    heads=int(os.environ.get("GEC_HEADS", 6)),
    ff=int(os.environ.get("GEC_FF", 768)),
    layers=int(os.environ.get("GEC_LAYERS", 4)),
    maxlen=96,
)
PROJ_TO_D = os.environ.get("GEC_PROJ_D", "0") == "1"
LR_A = float(os.environ.get("GEC_LR_A", "8e-4"))
LR_B = float(os.environ.get("GEC_LR_B", "2.5e-4"))
WARMUP = int(os.environ.get("GEC_WARMUP", "300"))
AUG_VARIANTS = int(os.environ.get("GEC_AUG", "1"))
LABEL_SMOOTH = float(os.environ.get("GEC_LS", "0.0"))
EMA_DECAY = float(os.environ.get("GEC_EMA", "0"))  # 0 = off
EST_EPOCH = float(os.environ.get("GEC_EST_EPOCH", "330"))
BF16_MODE = os.environ.get("GEC_BF16", "0")  # 0 | 1 | auto

MAXTOK = 80  # hard cap: longer items are skipped (5 rows in the whole corpus)
               # a single 400-token item in a batch spikes attention memory to GBs
               # (this is what OOM-killed earlier runs)


def load_split(name):
    p = os.path.join(DATA, name + ".jsonl")
    return [json.loads(l) for l in open(p)]


def build_fallback(train_items, vocab):
    pair_c = Counter()
    for it in train_items:
        for e in it["edits"]:
            if e["rep"]:
                o_t = e["orig"].strip().split()
                r_t = e["rep"].strip().split()
                if len(o_t) == 1 and len(r_t) == 1:
                    pair_c[(o_t[0].lower(), r_t[0].lower())] += 1
    fb = {}
    for (o, r), c in pair_c.items():
        if o not in fb or c > fb[o][1]:
            fb[o] = (r, c)
    vocab.fallback_map = {k: v[0] for k, v in fb.items()}
    import gec_model as G
    for b in G.VERB_BASES:
        if b.endswith(("s", "x", "z", "ch", "sh", "o")):
            s3 = b + "es"
        elif b.endswith("y") and len(b) > 1 and b[-2] not in "aeiou":
            s3 = b[:-1] + "ies"
        else:
            s3 = b + "s"
        vocab.fallback_map.setdefault(b, s3)
        vocab.fallback_map.setdefault(b + "ed", b)
    for a, b in G.HOMOPHONE_SWAPS + G.CONTR_EXPAND + G.PRONOUN_FIX + G.PLURAL_FIX:
        vocab.fallback_map.setdefault(a, b)


def sel_key(m, p, f):
    return (0.5 * m["f05"] + 0.5 * p["f05"]
            - 2.0 * max(0.0, m["false_alert_rate"] - 0.01) - 1.0 * f)


class EMA:
    """Exponential moving average of model weights; often beats raw at eval."""

    def __init__(self, model, decay):
        self.decay = decay
        self.shadow = {k: v.detach().clone().float()
                       for k, v in model.state_dict().items()}

    @torch.no_grad()
    def update(self, model):
        d = self.decay
        for k, v in model.state_dict().items():
            s = self.shadow[k]
            if v.dtype.is_floating_point:
                s.mul_(d).add_(v.detach().float(), alpha=1.0 - d)
            else:
                s.copy_(v)


def bench_bf16(model, vocab, items, steps=6, batch=48):
    """Return (use_bf16, t_fp32, t_bf16): True if bf16 autocast wins >8%."""
    subset = items[:batch * steps]

    def run(amp):
        o = torch.optim.AdamW(model.parameters(), lr=1e-7)
        model.train()
        t0 = time.time()
        for bi in range(0, len(subset), batch):
            chunk = subset[bi:bi + batch]
            feats = [vocab.featurize(it["text"]) for it in chunk]
            toks = [tokenize(it["text"]) for it in chunk]
            lengths = [len(f) for f in feats]
            tgt = [vocab.labels_for(it["text"], it["edits"]) for it in chunk]
            B, T = len(chunk), max(lengths)
            tgt_t = torch.zeros(B, T, dtype=torch.long)
            for b in range(B):
                for i, vv in enumerate(tgt[b]):
                    tgt_t[b, i] = vv
            with torch.autocast("cpu", dtype=torch.bfloat16, enabled=amp):
                logits = model(feats, toks, lengths)
                loss = F.cross_entropy(logits.reshape(-1, logits.size(-1)),
                                       tgt_t.reshape(-1))
            o.zero_grad()
            loss.backward()
            o.step()
        return time.time() - t0

    t32 = run(False)
    tbf = run(True)
    return tbf < 0.92 * t32, t32, tbf


def run_stage(model, opt, train_items, dev_items, probe_items, neg_eval,
              epochs, lr, stage_name, step, warmup=300, base_key=0.0,
              best_which="a", budget_seconds=None, ema=None, ls=0.0,
              amp=False):
    vocab = model.vocab
    batch = 48
    steps_per_epoch = (len(train_items) + batch - 1) // batch
    total_steps = steps_per_epoch * epochs
    keep_ids = [vocab.edit2id["$KEEP"]]
    gen = torch.Generator().manual_seed(0)
    best_key = base_key
    best_ep = -1
    ck_last = os.path.join(CKPT, f"tr5_{best_which}_last.pt")
    hist_path = os.path.join(CKPT, f"tr5_hist_{best_which}.json")
    history = []
    start_ep = 0
    t_start = time.time()
    if os.path.exists(ck_last):
        ck = torch.load(ck_last, weights_only=False)
        assert ck.get("vocab_words") == vocab.word2id, "vocab drift on resume!"
        model.load_state_dict(ck["model"])
        opt.load_state_dict(ck["opt"])
        step = ck["step"]
        start_ep = ck["epoch"] + 1
        best_key = ck.get("best_key", base_key)
        if ema is not None and ck.get("ema"):
            ema.shadow = ck["ema"]
        history = json.load(open(hist_path)) if os.path.exists(hist_path) else []
        print(f"resume stage {stage_name} at epoch {start_ep} "
              f"(best_key={best_key:.4f})", flush=True)

    def lr_at(s):
        if s < warmup and stage_name != "B":  # stage B: no re-warmup
            return s / max(1, warmup)
        t = (s) / max(1, total_steps)
        return max(0.05, 0.5 * (1 + math.cos(math.pi * t)))

    def neg_fa(thresh=0.995):
        from engine import tagger_findings
        flagged = 0
        for r in neg_eval:
            f = tagger_findings(model, vocab, r["text"], thresh)
            if f:
                flagged += 1
        return flagged / max(1, len(neg_eval))

    def eval_with(sd):
        raw_sd = {k: v.detach().clone() for k, v in model.state_dict().items()}
        model.load_state_dict(sd)
        m = evaluate(model, vocab, dev_items, thresh=0.0)
        p = evaluate(model, vocab, probe_items, thresh=0.0)
        f = neg_fa(0.995)
        model.load_state_dict(raw_sd)
        return m, p, f

    for ep in range(start_ep, epochs):
        # stop BEFORE an epoch that won't fit the budget of this invocation
        est = (history[-1]["time"] if history else EST_EPOCH) + 30  # +eval margin
        if budget_seconds and (time.time() - t_start) + est > budget_seconds:
            print(f"BUDGET_STOP stage {stage_name} before ep {ep} "
                  f"(elapsed {time.time() - t_start:.0f}s, est {est:.0f}s)", flush=True)
            return best_key, best_ep, history, step, True
        # length-bucketed shuffled batches: shuffle -> sort within chunks of
        # 1024 by token count -> batch. Bounds per-batch T (no OOM spikes)
        # and cuts padding waste.
        order = torch.randperm(len(train_items), generator=gen).tolist()
        lens = {i: len(tokenize(train_items[i]["text"])) for i in order}
        bucketed = []
        CH = 1024
        for c in range(0, len(order), CH):
            bucketed.extend(sorted(order[c:c + CH], key=lambda i: lens[i]))
        perm = bucketed
        model.train()
        t0 = time.time()
        losses = []
        for bi in range(0, len(perm), batch):
            chunk = [train_items[i] for i in perm[bi:bi + batch]]
            feats = [vocab.featurize(it["text"]) for it in chunk]
            toks = [tokenize(it["text"]) for it in chunk]
            lengths = [len(f) for f in feats]
            tgt = [vocab.labels_for(it["text"], it["edits"]) for it in chunk]
            B = len(chunk)
            T = max(lengths)
            if T > MAXTOK + 4:  # paranoia: never build a huge batch
                continue
            tgt_t = torch.zeros(B, T, dtype=torch.long)
            for b in range(B):
                for i, vv in enumerate(tgt[b]):
                    tgt_t[b, i] = vv
            for g in opt.param_groups:
                g["lr"] = lr * lr_at(step)
            with torch.autocast("cpu", dtype=torch.bfloat16, enabled=amp):
                logits = model(feats, toks, lengths)
                mask = torch.zeros(B, T, dtype=torch.float)
                for b in range(B):
                    mask[b, :lengths[b]] = 1.0
                w = mask * torch.where(tgt_t == keep_ids[0], 1.0, 8.0)
                loss = (F.cross_entropy(logits.reshape(-1, logits.size(-1)),
                                        tgt_t.reshape(-1),
                                        reduction="none",
                                        label_smoothing=ls).reshape(B, T) * w
                        ).sum() / w.sum()
            loss = loss.float()
            opt.zero_grad()
            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), 3.0)
            opt.step()
            if ema is not None:
                ema.update(model)
            losses.append(float(loss))
            step += 1
        # ---- epoch eval: raw first, EMA challenger; better one wins the slot
        metrics = evaluate(model, vocab, dev_items, thresh=0.0)
        probe = evaluate(model, vocab, probe_items, thresh=0.0)
        fa = neg_fa(0.995)
        key = sel_key(metrics, probe, fa)
        used_ema = False
        if ema is not None:
            m2, p2, f2 = eval_with(ema.shadow)
            k2 = sel_key(m2, p2, f2)
            if k2 >= key:
                metrics, probe, fa, key = m2, p2, f2, k2
                used_ema = True
        train_loss = sum(losses) / max(1, len(losses))
        rec = {"stage": stage_name, "epoch": ep, "loss": train_loss,
               "dev": metrics, "probe": probe, "neg_fa0995": fa,
               "ema": used_ema,
               "time": time.time() - t0, "train_items": len(train_items)}
        history.append(rec)
        print(f"[{stage_name}] ep {ep} loss {train_loss:.4f} "
              f"dev P={metrics['precision']:.3f} R={metrics['recall']:.3f} "
              f"F05={metrics['f05']:.3f} FA={metrics['false_alert_rate']:.3f} | "
              f"probe P={probe['precision']:.3f} R={probe['recall']:.3f} "
              f"F05={probe['f05']:.3f} | negFA={fa:.3f}"
              f"{' | ema' if used_ema else ''} "
              f"({time.time() - t0:.0f}s)", flush=True)
        ck = {"model": model.state_dict(), "opt": opt.state_dict(), "step": step,
              "epoch": ep, "stage": stage_name, "best_key": best_key,
              "vocab_words": vocab.word2id, "vocab_edits": vocab.id2edit,
              "model_type": "tiny-transformer", "cfg": model.cfg,
              "fallback": vocab.fallback_map,
              "ema": (ema.shadow if ema is not None else None)}
        torch.save(ck, ck_last)
        if key > best_key:
            best_key = key
            best_ep = ep
            ck_best = {k: v for k, v in ck.items() if k not in ("opt", "ema")}
            if used_ema:
                ck_best["model"] = ema.shadow
            ck_best["ema"] = used_ema
            torch.save(ck_best, os.path.join(CKPT, f"tr5_{best_which}_best.pt"))
            with open(os.path.join(CKPT, f"tr5_{best_which}_best.json"), "w") as f:
                json.dump({"stage": stage_name, "epoch": ep, "key": key,
                           "dev": metrics, "probe": probe, "neg_fa": fa,
                           "ema": used_ema, "cfg": model.cfg}, f)
        with open(hist_path, "w") as f:
            json.dump(history, f)
        if budget_seconds and (time.time() - t_start) > budget_seconds:
            print(f"BUDGET_STOP stage {stage_name} after ep {ep}", flush=True)
            return best_key, best_ep, history, step, True
    return best_key, best_ep, history, step, False


def _short(items):
    return [x for x in items if 1 <= len(tokenize(x["text"])) <= MAXTOK]


def main(epochs_a, epochs_b, neg_w, budget_seconds):
    torch.manual_seed(0)
    rng = random.Random(0)
    train_items = load_split("train")
    auth = [x for x in train_items if x["origin"].startswith("authored")]
    from train2 import augment
    aug = augment(train_items, variants=AUG_VARIANTS)
    train_aug = load_split("train_aug")
    hard_neg = [r for r in train_aug if not r["edits"]]
    glm_err = [r for r in train_aug if r["edits"]]
    fce = load_split("fce_train")
    probe = load_split("fce_dev_probe")
    dev_items = load_split("dev")

    stage_a = _short(train_items + aug + auth * 2 + glm_err * 2 + hard_neg * neg_w)
    stage_b = _short(fce * 2 + auth * 2 + glm_err + hard_neg * neg_w)
    probe = _short(probe)
    dev_items = _short(dev_items)
    print(f"stage A items={len(stage_a)} | stage B items={len(stage_b)} "
          f"(fce={len(fce)}x2, auth={len(auth)}x2, hard_neg x{neg_w})", flush=True)

    # vocab from BOTH parts (so FCE replacement tags exist before stage B)
    vocab, _ = Vocab.build(stage_a + fce)
    print(f"vocab: words={vocab.n_words} edits={len(vocab.edit2id)}", flush=True)
    build_fallback(stage_a + fce, vocab)

    model = TinyTransformerTagger(vocab, proj_to_d=PROJ_TO_D, **MODEL_CFG)
    nparams = sum(p.numel() for p in model.parameters())
    print(f"scaled TinyTransformer params={nparams} cfg={model.cfg}", flush=True)

    amp = BF16_MODE == "1"
    if BF16_MODE == "auto":
        use, t32, tbf = bench_bf16(model, vocab, stage_a)
        amp = use
        print(f"bf16 bench: fp32 {t32:.1f}s vs bf16 {tbf:.1f}s -> "
              f"{'bf16' if amp else 'fp32'}", flush=True)
    print(f"config: lr_a={LR_A} lr_b={LR_B} warmup={WARMUP} "
          f"aug={AUG_VARIANTS} ls={LABEL_SMOOTH} "
          f"ema={EMA_DECAY or 'off'} amp={amp} est_epoch={EST_EPOCH}",
          flush=True)

    opt = torch.optim.AdamW(model.parameters(), lr=LR_A, weight_decay=0.02)
    ema = EMA(model, EMA_DECAY) if EMA_DECAY > 0 else None

    done_a = os.path.join(CKPT, "tr5_stageA.done")
    step = 0
    best_key = -1.0
    hist_a, hist_b = [], []
    if not os.path.exists(done_a):
        print("=== STAGE A: general mixture ===", flush=True)
        best_key, best_ep, hist_a, step, stopped = run_stage(
            model, opt, stage_a, dev_items, probe, hard_neg,
            epochs_a, LR_A, "A", 0, warmup=WARMUP, base_key=-1.0,
            best_which="a", budget_seconds=budget_seconds,
            ema=ema, ls=LABEL_SMOOTH, amp=amp)
        print(f"stage A best key={best_key:.4f}", flush=True)
        if stopped:
            print("CHUNK_END (stage A unfinished - rerun to continue)", flush=True)
            return
        open(done_a, "w").write(str(time.time()))
    else:
        print("stage A already complete", flush=True)
        # Once stage B has a checkpoint it owns the resume state; drop the
        # heavy stage-A last (saves ~0.7GB/hop in CI caches and artifacts).
        b_last = os.path.join(CKPT, "tr5_b_last.pt")
        a_last = os.path.join(CKPT, "tr5_a_last.pt")
        if os.path.exists(b_last) and os.path.exists(a_last):
            os.remove(a_last)
            print("pruned tr5_a_last.pt (stage B owns resume state)", flush=True)
        ck = torch.load(b_last if os.path.exists(b_last) else a_last,
                        weights_only=False)
        model.load_state_dict(ck["model"])
        opt.load_state_dict(ck["opt"])
        step = ck["step"]
        best_key = ck.get("best_key", -1.0)

    print("=== STAGE B: real FCE fine-tune ===", flush=True)
    best_key_b, best_ep_b, hist_b, step, stopped = run_stage(
        model, opt, stage_b, dev_items, probe, hard_neg,
        epochs_b, LR_B, "B", step, warmup=0, base_key=best_key,
        best_which="b", budget_seconds=budget_seconds,
        ema=ema, ls=LABEL_SMOOTH, amp=amp)
    print(f"stage B best key={best_key_b:.4f}", flush=True)
    if stopped:
        print("CHUNK_END (stage B unfinished - rerun to continue)", flush=True)
        return
    open(os.path.join(CKPT, "tr5_stageB.done"), "w").write(str(time.time()))
    with open(os.path.join(CKPT, "tr5_history.json"), "w") as f:
        json.dump({"A": json.load(open(os.path.join(CKPT, "tr5_hist_a.json"))),
                   "B": json.load(open(os.path.join(CKPT, "tr5_hist_b.json"))),
                   "cfg": model.cfg, "params": nparams}, f)
    print("DONE", flush=True)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--epochs_a", type=int, default=8)
    ap.add_argument("--epochs_b", type=int, default=6)
    ap.add_argument("--neg_w", type=int, default=4)
    ap.add_argument("--budget", type=int, default=None,
                    help="stop after N seconds of this invocation (resumable)")
    a = ap.parse_args()
    main(a.epochs_a, a.epochs_b, a.neg_w, a.budget)
