---
name: aop-monarch-align
description: Matches AOP Key Events against entities in the Monarch Knowledge Graph and assigns a confidence tier to each. Use this when the user asks how many Key Events align with Monarch, or to run the AOP-to-Monarch comparison.
---

# Align AOP Key Events to the Monarch KG

This Skill is stage 2 of the AOP-Wiki ↔ Monarch alignment pipeline. It answers the core
question: **how many Key Events align with entities in the Monarch KG?**

## Prerequisites

`output/key_events.tsv` must exist — run the `aop-parse` Skill first. The alignment
reads only that file and the hosted Monarch API; no local Solr or `monarch-py` setup is
needed.

## The matching pipeline

Each Key Event runs through these steps, and every candidate found is retained:

| Step | Endpoint | Purpose |
| --- | --- | --- |
| A | `/entity/{curie}` | Resolve any CURIE the AOP already carries |
| B | `/ground` | Ground **both** the normalized and the raw title |
| C | `/annotate/entities` | NER over the raw title — catches genes and compound titles |
| D | `/search` | Fuzzy fallback when A–C found nothing usable |
| E | `/search` | Rescue when the best candidate is a poor primary (see below) |

Step B grounds both forms because stripping the direction term is usually right but not
always: `"Loss of vision"` grounds to `HP:0000572` while bare `"vision"` grounds to a LOINC
lab test.

Step C is not a fallback but a complement — `/ground` phrase-quotes its input and cannot
handle `"Impairment, Learning and memory"`, while the annotator returns both `GO:0007612`
and `GO:0007613`.

Step E exists because `/ground` caps at 3 results. `"Apoptosis"` returns bovine, zebrafish,
and Dictyostelium Reactome pathways, hiding the human `R-HSA-109581`. When the provisional
primary is a non-human namespace, a non-human Reactome pathway, or a LOINC clinical
measurement, retrieval is widened via `/search`.

## Tiers

| Tier | Meaning |
| --- | --- |
| `EXACT` | Title is string-equal to an entity `name`, `exact_synonym`, `symbol`, or `full_name` |
| `STRONG` | Recognised by the NER annotator, or equal to a looser synonym scope |
| `WEAK` | An entity came back but nothing matched by string |
| `NONE` | No endpoint returned anything |

**The headline number is EXACT + STRONG.** WEAK is never folded in — `/ground` returns
something for almost any input, so counting bare returns would be meaningless. Full rules in
`.claude/skills/references/tiering.md`.

Tier is decided by client-side string comparison because `/ground` returns **no relevance
score** — the `Entity` model has no score field.

## Step-by-Step Process

### 1. Smoke run first

```bash
uv run python scripts/aop_monarch_align.py align \
    --limit 40
```

Roughly 45 seconds. Confirms the API is reachable and the tiering behaves before committing
to a long run.

### 2. Review the smoke sample

```bash
jq -r '.matches[] | "\(.tier)\t\(.ke_title) => \(.primary.curie // "-") \(.primary.label // "")"' \
  output/alignment.json | sort
```

Look for false EXACTs and wrong primaries — a model-organism term or a LOINC lab test
winning over the intended biology. If a systematic problem appears, fix it in
`CATEGORY_PREFERENCE`, `NON_HUMAN_NAMESPACES`, or `is_poor_primary` and re-run; the cache
makes re-runs instant.

### 3. Full run

```bash
uv run python scripts/aop_monarch_align.py align
```

About 1 second per Key Event at the default 5 req/s — roughly 30 minutes for 1600 KEs. Run
it in the background and continue other work.

### 4. Report the result

Give the tier counts and the headline coverage:

```
EXACT [n] | STRONG [n] | WEAK [n] | NONE [n]
ALIGNED (EXACT+STRONG) = [n]/[total] = [pct]
```

Always state that WEAK is excluded, and mention how many aligned matches carry a review flag.

## Spot-checks

These are verified behaviours. If any changes, something has regressed:

| KE title | Expected |
| --- | --- |
| `Increase, Reactive oxygen species` | EXACT `CHEBI:26523` |
| `Activation, AhR` | EXACT, primary `HGNC:348` — *not* the dog/pig/mouse orthologs |
| `Impairment, Learning and memory` | STRONG, both `GO:0007612` and `GO:0007613` |
| `Apoptosis` | EXACT, primary `Reactome:R-HSA-109581` — human, not bovine |
| `Thyroxine (T4) in serum, Decreased` | STRONG `CHEBI:30660` — *not* the gene `T4` |

Run one with:

```bash
uv run python scripts/aop_monarch_align.py lookup "Activation, AhR"
```

## Files Modified

- `output/ke_matches.tsv` — one row per KE per candidate, flat for spreadsheets
- `output/alignment.json` — full structured result plus summary; stage 3 input
- `data/monarch-api-cache/` — on-disk API response cache

## Troubleshooting

**Everything lands in NONE**: normalization probably failed. Check `key_events.tsv` —
if `ke_title_norm` still contains direction terms, fix stage 1 first.

**Run is slow**: expected. Raise `--rate` cautiously; the hosted API publishes no limit, and
429s trigger exponential backoff that makes an aggressive rate slower overall.

**Re-run is instant**: correct — the cache is keyed on `(endpoint, params)`, so tiering
changes cost no requests. Use `--no-cache` to force fresh calls.

**A gene matched a non-human ortholog**: `/ground` has no taxon preference. Gene candidates
are re-grounded with `prefix=HGNC`; if that returns nothing the candidate is flagged
`no_human_ortholog`.

## Notes

- Nothing is discarded — every candidate is kept with its own tier, source step, and flags,
  so a tiering decision can always be audited against what the API actually returned.
- A KE contributes exactly 1 to exactly one tier bucket; two STRONG candidates still count
  once.
- Both a per-row and a distinct-KE coverage figure are produced, because AOP-Wiki reuses
  Key Events heavily across AOPs and conflating the two inflates coverage.
- Known-unresolved items — including a subset of KE titles whose parsing is still contested,
  and the unexamined WEAK bucket that likely holds real matches — are tracked in
  `.claude/skills/references/open-questions.md`. Read it before quoting the headline number
  as if it were final.
