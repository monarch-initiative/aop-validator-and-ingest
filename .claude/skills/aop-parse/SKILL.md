---
name: aop-parse
description: Parses AOP-Wiki content into a normalized Key Event table, stripping the AOP direction terms from KE titles. Use this when the user asks to parse AOP data, load Key Events, or start an AOP-to-Monarch comparison.
---

# Parse AOP Key Events

This Skill is stage 1 of the AOP-Wiki ↔ Monarch alignment pipeline. It turns whatever
AOP-Wiki content the user has provided into a normalized Key Event table that the alignment
stage can consume.

## Prerequisites

The user must have placed their AOP content in the input directory:

```
data/
```

JSON only. Filenames do not matter — the parser dispatches on extension.

The backend environment provides the dependencies:

```bash
just install
```

## Why normalization matters

AOP KE titles use a `"<Direction>, <Object>"` convention. Monarch's `/ground` endpoint
phrase-quotes its input, so an unnormalized title matches **nothing**:

| Input | `/ground` results |
| --- | --- |
| `Activation, AhR` | 0 |
| `AhR` | 3 |

Roughly 79% of a real AOP corpus carries a direction term. Getting this wrong silently
zeroes out most of the alignment, which is why step 2 below is a mandatory review gate.

The full rules are in `.claude/skills/references/ke-normalization.md`.

**Never add a vocabulary term that names a phenotype or biological process in its own
right.** `hyperplasia`, `atrophy`, `necrosis`, `oxidation`, `phosphorylation` and
`translocation` are all excluded for this reason — stripping them destroys the event the Key
Event describes. A known-unresolved subset of titles sits in
`.claude/skills/references/open-questions.md`; read it before extending the vocabulary.

## Step-by-Step Process

### 1. Parse the input

```bash
uv run python scripts/aop_parse.py parse
```

This writes `output/key_events.tsv` and prints a summary plus a sample of normalized
titles.

### 2. Review the normalization sample — do not skip

The command prints a sample like:

```
'Increase, Oxidative Stress' -> 'Oxidative Stress'  [direction: Increase]
'Increased Mortality'        -> 'Mortality'         [direction: Increased]
'Apoptosis'                  -> 'Apoptosis'
```

Check that:
- Direction terms are being stripped where present.
- Titles that are already bare biology (`Apoptosis`, `Neuroinflammation`) are left alone.
- The "direction term found" percentage is plausible — around 75–85% for a typical corpus.
  Much lower means the vocabulary is missing forms used by this dataset.

If the percentage looks wrong, find the missing terms empirically rather than guessing:

```bash
# leading comma fragments, most frequent first
jq -r '.events[].title | select(contains(",")) | split(",")[0] | ascii_downcase' \
  data/<file>.json | sort | uniq -c | sort -rn | head -40
```

Add genuine direction terms to `DIRECTION_TERMS` in `scripts/aop_parse.py` and re-run.
**Do not add words that are phenotypes in their own right** — `hyperplasia`, `atrophy`,
`necrosis` all exist as HP/MP terms, and stripping them destroys the thing being matched.

### 3. Check the parenthetical classification

Trailing parentheses mean three different things, and the parser separates them:

```bash
uv run python scripts/aop_parse.py check "Increase, Hyperplasia (urothelial)"
uv run python scripts/aop_parse.py check "Increased, Luteinizing hormone (LH)"
```

The first yields `context: "urothelial"` — a cellular/tissue/organ context, recombined into
the grounding variant `"urothelial Hyperplasia"`. The second yields `abbreviation: "LH"`,
which is recorded but **never grounded on its own** (two-letter strings match far too
eagerly — `LH` returns a FlyBase gene).

Sanity-check the split across the corpus:

```bash
awk -F'\t' 'NR>1 && $9!=""{print $9}' output/key_events.tsv | sort | uniq -c | sort -rn
```

Column 9 is `context_term`; every value should be anatomy. If molecular names appear
(`complex I`, `NF-kB`), extend `MOLECULAR_WORDS` in `scripts/aop_parse.py`. If real anatomy
is being missed, extend `TISSUE_WORDS` or `TISSUE_SUFFIXES`.

### 4. Report to the user

State the KE count, the distinct-AOP count if known, the percentage with a direction term
stripped, and any KEs that normalized to an empty string (those cannot be matched at all).

## Files Modified

- `output/key_events.tsv` — the normalized KE table (stage 2 input)
- `scripts/aop_parse.py` — only if the direction vocabulary needed extending

## Input format

JSON only. The parser accepts `{"events": {id: {...}}}`, `{"events": [...]}`, a bare list,
or an id-keyed map. Only `title` and the event id are interpreted; every other property is
left alone and stays joinable on `ke_id`.

Handlers for XML, CSV and free text were deliberately removed rather than kept as untested
guesses at formats nobody has supplied. Add one back against a real file.

## Troubleshooting

**"no records with a 'title' property found"**: the JSON nests events somewhere
`_iter_json_events` does not look. Inspect with `jq 'keys'` and extend it.

**Direction percentage near 0%**: the corpus likely uses a convention not in the vocabulary.
Run the frequency analysis in step 2 before changing anything.

**A KE normalized to empty**: the whole title was a direction term. These are logged as a
warning and will land in the `NONE` tier.

## Notes

- The raw `ke_title` is always preserved alongside `ke_title_norm`. Stage 2 needs both —
  stripping is not always an improvement (`"Loss of vision"` grounds to `HP:0000572`, while
  bare `"vision"` grounds to a LOINC lab test).
- Rows are deduplicated on `(aop_id, ke_id, folded title)`.
- Properties in the source file beyond `title` and the event id are deliberately not
  interpreted. They remain joinable on `ke_id` whenever their meanings are defined.
