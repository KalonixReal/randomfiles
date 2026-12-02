#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""train2.py — RECONSTRUCTED (original file was lost in a bundle move).

Only `augment()` is required by train3.py/train4.py: corruption-augmentation
of training items (train-only). Reconstruction follows the exact pattern of
build_dataset.py's natural-corruption loop (same corrupt.corrupt API, same
protected-content skip, same n_errors distribution). Functional equivalent of
the v2 augmentation; not bit-identical to the lost original (RNG draws differ).
"""
import random

import corrupt as C


def augment(items, variants=1, seed=200003):
    """Corrupted variants of training items (train-only augmentation).

    For every item we take its clean source (item['clean'] when the row is an
    error row, else item['text']) and emit up to `variants` corrupted copies
    with 1-2 errors each. Protected-content sentences are never corrupted.
    """
    rng = random.Random(seed)
    out = []
    for i, x in enumerate(items):
        clean = x.get("clean") or x.get("text")
        if not clean or not clean.strip():
            continue
        if C.PROTECT_RE.search(clean):
            continue
        made = 0
        attempts = 0
        while made < variants and attempts < variants * 3:
            attempts += 1
            rr = random.Random(seed * 100003 + i * 61 + made)
            n_err = 1 if rr.random() < 0.78 else 2
            try:
                ctext, edits = C.corrupt(clean, rr, n_errors=n_err)
            except AssertionError:
                # word-level diff cannot round-trip some punctuation/space
                # changes (e.g. backtick runs in tech prose) - skip the row
                continue
            if not edits or ctext == clean:
                continue
            out.append({
                "text": ctext,
                "edits": [{"start": a, "end": b, "orig": o, "rep": r, "type": t}
                          for (a, b, o, r, t) in edits],
                "clean": clean,
                "origin": "aug-corrupt",
            })
            made += 1
        rng.random()  # keep rng advancing for determinism across variants
    return out
