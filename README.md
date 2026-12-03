# Notepad Grammar Engine 94 v3 — delivery (build v9.7.5)

- **`grammar-engine-v9.7.5-complete.zip`** — the complete v9.7.5 take-away
  (406 files, 449 MB, hash-verified in `BUNDLE_MANIFEST.json`; v9.7.4
  content + rules-2.12 and the v9.7.5 HTML). On GitHub:
  https://github.com/KalonixReal/randomfiles/releases/tag/v9.7.5-bundle
  (the v9.7.4 bundle remains at
  https://github.com/KalonixReal/randomfiles/releases/tag/v9.7.4-bundle)
- **`notepad-v9.7.5-grammar.html`** — the single-file offline Notepad build
  (v9.7.4 + rules-2.12: the wh-question false-positive class reported in
  the wild is fixed — "What happens if it is late?" no longer suggests
  "What is happens if it"; see MODEL_CARD v9.7.5)
  (fully offline): the grammar engine (rules-2.11, 179 rules), the Hunspell
  GB/US dictionaries with the expanded NZ/Māori/Pasifika/tech lexicon
  (907 words), the v9.3.4 original suggestions panel, and the dormant
  neural tagger. Open it in any modern browser.
- **`benchmark-public-models-fresh.xlsx`** — the head-to-head workbook:
  FRESH set (engine vs GLM self-pass vs T5-family vs LanguageTool /
  Harper / Hunspell, per-item matrix, false alerts) plus the new
  External benchmarks sheet (CoNLL-2014 / FCE / JFLEG, official scorers).
- `grammar-engine-results-report.docx` / `.pdf` — the measured-results report
  (v9.5.0 run; later numbers are in `model/MODEL_CARD.md` and
  `model/results/`).
- `model/` — trained model files (gru3 + tr4 + tr5 checkpoints, incl.
  the free-scale 15.9M/43.1M taggers), code, data (incl. X2/X3
  one-shot sets, the U1 natural-clean corpus, and the FRESH comparison
  set), results (incl. the v9.7.4 X3/dev/fresh evals, browser
  verification and the five tagger-deployment measurements), model
  card, SHA-256 hashes.

## What changed in v9.7.3 -> v9.7.4 (apostrophe fix + niche lexicon + external benchmarks)

v9.7.3 (rules-2.10) restricted final_period to prose shape (list items
like "Become an AI engineer" stay silent), split the finpunct message
type, added supplier SVA, length-sensitive dative fixes and the
aux-preserving verbform rules.

v9.7.4 (rules-2.11, 179 rules) fixes the user-reported
apostrophe/full-stop bug, verified in the real browser UI: a sentence
ending in a possessive apostrophe ("we lost the contract'") had its
missing-period suggestion silently dropped — the worker's
insertion-anchoring only accepted letters; it now accepts letters,
digits and apostrophes ("contract'" → "contract'.", "the drivers'" →
"the drivers'."). Second fix: lowercase sentence starts after a period
("present. he agreed") are capitalised by the new cap_mid_sentence rule
(105 abbreviation guards: Mr, Dr, e.g., et al., Hon., months, days...).
Plus: sing_noun_have ("the kākāpō programme have exceeded" → "has"),
tamariki_agr (te reo plural nouns + singular verb), and 8 rules mined
from the FCE learner corpus train split (28,350 sentences): Your
sincerely → Yours sincerely, in holidays → on holiday, good in -ing →
good at, listen music → listen to music, this + plural → these
(verb-homograph nouns pruned after a CoNLL-2014 false-positive audit),
different kind of → different kinds of, causative make/let + to, suggest
me → suggest to me. Lexicon v2 adds ~800 curated niche words (Māori
birds/kai/tikanga/places/iwi, Pasifika, NZ English, UK English, tech,
academic; macron + ASCII pairs) to both Hunspell dictionaries —
misspellings near niche words are still caught (kakappo → kakapo).

## Key measured results (same scorer across builds)

| set | build | P | R | F0.5 | clean false alerts |
| --- | --- | --- | --- | --- | --- |
| X2 one-shot (170) | v9.7.2–v9.7.4 | 0.933 | 0.886 (0.962 combined) | 0.923 | 0/97 |
| X3 one-shot (155) | v9.7.0–v9.7.4 | 0.962 | 0.926 | 0.954 | 0/104 |
| dev (251) | v9.7.4 | 0.944 | 0.911 | **0.938** | 0/140 |
| FRESH strict (115) | v9.7.4 | 0.961 | 0.980 | **0.965** | 0/65 |

FRESH set: **50/50 errors detected, 50/50 fully fixed (v9.7.2: 44/50),
0/65 false alerts** — tied with the GLM self-pass upper bound at ~1 ms
per sentence, fully offline.

## External public benchmarks (official scorers, offline)

| benchmark | n | metric | engine v9.7.4 | identity baseline |
| --- | --- | --- | --- | --- |
| CoNLL-2014 official test (10 refs) | 1,312 | M2 F0.5 (P) | 0.0637 (P 0.427) | 0 |
| FCE test (BEA-2019) | 2,695 | M2 F0.5 (P) | 0.1298 (P 0.572) | 0 |
| JFLEG test (4 refs) | 747 | GLEU | 0.4229 | 0.4047 |

Published neural GEC systems reach CoNLL-2014 F0.5 65–73 (restricted
setting, nlpprogress.com) with 0.2–11B-parameter models trained on
millions of learner corrections. This engine is a precision-first rule
system: on CoNLL-2014 it flags only 65/1,312 sentences but 42.7% of its
edits exactly match a gold annotator edit, and every rule ships only
after passing 653 clean + 63 adversarial sentences at zero false alerts.

## Neural tagger — five measurements, stays dormant

Measured five independent times (gru3, gru4/tr4, tr5-2.9M, then
free-scale 15.9M and 43.1M transformers trained ~10h each on free
GitHub Actions runners with real FCE data): the tagger never beats the
rules-only cascade at any threshold, at any scale. Latest round
(sweep_tr5big, fifth measurement): solo dev F0.5 rose 0.250 → 0.365
(15.9M) / 0.360 (43.1M), but the shipped cascade stays strictly better
— at threshold ≥ 0.9 the scaled taggers add literally nothing (identical
output to rules), below that they only add false alerts (up to 26/97
clean sentences at 0.5). The 43.1M model is worse than the 15.9M one in
cascade. Threshold stays 1.0 (tagger dormant, zero random suggestions by
construction); the shipped build keeps the 2.92M weights. Both scaled
checkpoints + training logs + sweep results are archived in
`model/checkpoints/` and `model/results/` (`tr5big_eval_summary.json`,
`sweep_tr5big_*.json`). Full story in `model/MODEL_CARD.md` (fifth
measurement). Earlier finding kept for the record: train4 checkpoints
were saved with a duplicate "model" key, so all prior tr4 checkpoints
contained no weights (resume silently never worked).
