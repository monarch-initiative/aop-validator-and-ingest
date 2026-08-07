# AOP Key Event title normalization

AOP-Wiki KE titles overwhelmingly follow a `"<Direction>, <Object>"` convention. The
direction term describes *how* the biological object changes; the object is the thing that
exists in an ontology. Monarch can only match the object.

This is not a cosmetic cleanup. `/v3/api/ground` quotes its input and matches it as a single
phrase (`build_grounding_query`, `monarch-app: backend/src/monarch_py/implementations/solr/solr_query_utils.py:307`),
so an unnormalized title returns **zero** results:

| Input to `/ground` | Results |
| --- | --- |
| `Activation, AhR` | 0 |
| `AhR` | 3 |
| `Increase, Reactive oxygen species` | 0 |
| `Reactive oxygen species` | 1 (`CHEBI:26523`) |

## The rule

1. Split the raw title on the **first** comma. If the leading fragment matches the direction
   vocabulary below (case-insensitive, after folding), drop it and keep the remainder as
   `ke_title_norm`. Record the dropped fragment as `direction_term`.
2. Otherwise split on the **last** comma and check the trailing fragment the same way —
   AOP-Wiki also uses `"<Object>, <Direction>"` (`"Thyroid hormone synthesis, decreased"`).
3. Otherwise try the `"<Direction> of <Object>"` form: split on the first ` of ` and check
   the head in folded space. Folding rather than pattern-matching the raw term is what makes
   `"Up Regulation of"` / `"Up-regulation of"` / `"Upregulation of"` all work from one rule.
4. If no pattern matches, `ke_title_norm` is the title with only whitespace/case cleanup,
   and `direction_term` is empty.
4. Classify a **trailing** parenthetical (never a mid-string one — in
   `"Estrogen receptor (ER) activity"` it is part of the name). See below.
5. Collapse internal whitespace, strip surrounding punctuation, and lowercase for comparison
   purposes. Keep the original casing in the emitted `ke_title_norm` — Monarch's matching is
   case-insensitive and the original reads better in reports.

**Always retain the raw `ke_title` unchanged**, and ground *both* forms.

Stripping is usually necessary but not always an improvement, so stage 2 grounds the raw
title as well as the normalized one and keeps whichever produces the better tier:

| Title | `/ground` result |
| --- | --- |
| `Loss of vision` (raw) | `HP:0000572` Visual loss ✅ |
| `vision` (normalized) | `LOINC:54543-4` Vision ❌ |

The raw title is also what goes to `/annotate/entities` — spaCy finds tokens inside the full
string and copes with compound titles (`"Impairment, Learning and memory"` → `GO:0007612` +
`GO:0007613`), so normalizing the annotator's input would lose information.

## Trailing parentheticals: three different things

AOP titles use trailing parentheses for unrelated purposes, and treating them alike loses
the information that matters most.

| Title | Parenthetical | Kind |
| --- | --- | --- |
| `Increase, Cytotoxicity (hepatocytes)` | `hepatocytes` | **cellular/tissue/organ context** |
| `Increased, Luteinizing hormone (LH)` | `LH` | **abbreviation** of the phrase in front |
| `Decrease, Activity (complex I)` | `complex I` | **molecular** — neither of the above |

Classification requires *positive* evidence, in this order:

1. **Context** — a word in the anatomy vocabulary or ending `-cyte`/`-blast`/`-thelium`/
   `-derm`, and *no* molecular head noun (`factor`, `receptor`, `protein`, `enzyme`,
   `complex`, …). The molecular check comes first because a protein name can contain an
   anatomical word: `brain-derived neurotrophic factor` is not a brain.
2. **Abbreviation** — short, no spaces, all-caps or containing a digit (`LH`, `PDH`,
   `T4/T3`), or the initials of the preceding words.
3. **Neither** — the title is left unsplit, so the parenthetical still reaches grounding as
   part of the raw title.

On a real 1595-event corpus this yields 51 contexts and 52 abbreviations.

### Why the distinction earns its keep

**Context is the discriminating information.** Seven KEs in one corpus reduce to the bare
string `Hyperplasia`; without the tissue they are indistinguishable and all match the same
generic entity. Recombined adjectivally — the way the same concept is written when it is not
parenthesised, as in `Endometrial adenocarcinomas` — they resolve correctly:

| Grounding query | Result |
| --- | --- |
| `Hyperplasia` | `MONDO:0005043` hyperplasia (generic) |
| `urothelial hyperplasia` | `MONDO:0024483` urothelial hyperplasia ✅ |

So the context is emitted both as its own `context_term` (grounded separately against **CL**
for cell types and **UBERON** for tissues and organs) and as a recombined grounding variant.

**Abbreviations must never be grounded on their own.** Two- and three-letter strings match
far too eagerly. `LH` returns the FlyBase gene `lh`; `PDH` returns
*pyruvate dehydrogenase deficiency* — a disease meaning the opposite of the KE
`Increased, Induction of pyruvate dehydrogenase (PDH)`. Both produced false EXACT matches
until abbreviations were removed from the variant list. They are kept as metadata only.

## Grounding variants

The parser emits an ordered list of surface forms, most specific first:

```
"Increase, Hyperplasia (urothelial)"
  -> ["urothelial Hyperplasia", "Hyperplasia", "Increase, Hyperplasia (urothelial)"]
```

Slash-joined objects expand too — `Adenomas/carcinomas` also yields `Adenomas` and
`carcinomas` — but only when every part is a plausible standalone word, so
`Glutamate-gated chloride channel` and ratios like `T4/T3` are not shredded.

Order matters: the align stage records **which** variant a candidate matched and prefers the
earliest one, so a tissue-specific hit beats a generic hit of the same tier. Without that,
lowest-CURIE tie-breaking silently discarded the specificity.

## Directions vs. processes

The slot before the comma holds two different kinds of word, and conflating them was the
single most consequential parsing error in this pipeline.

**The test: can the term take "increased" or "decreased" as a modifier?**

> *"Increased activation"* and *"reduced activation"* both parse — so `activation` is the
> **process** being modified, not the modifier.
> *"Increased increase"* does not parse — so `increase` is a **direction**.

Anything failing this test names a biological process or a phenotype in its own right:

| Term | Is |
| --- | --- |
| `binding` | GO:0005488 |
| `translocation` | GO:0006810 transport / protein translocation |
| `phosphorylation` | GO:0016310 |
| `hyperpolarization` | GO:0060081 membrane hyperpolarization |
| `formation` | GO:0009058 biosynthetic process |
| `dimerization` | GO:0051260 |
| `hypertrophy` | a phenotype (HP/MP) |
| `activation`, `inhibition`, `induction`, `accumulation`, `agonism`, `antagonism`, … | processes |

### A process gets its own axis — it is not discarded, and not left in place

Neither extreme works:

- **Stripping it as if it were a direction** loses the process entirely.
- **Leaving it in the title** destroys the *object* match. `"Activation, AhR"` still surfaces
  AHR via the annotator, but the extra word breaks string equality and dilutes the NER
  coverage ratio, so it drops from EXACT to WEAK. Measured across the corpus, leaving
  processes in place cost **62 alignments** (595 → 533).

So a process term is split off onto its own axis, exactly like the cellular/tissue/organ
context:

```
"Activation, AhR"  ->  object  "AhR"         -> HGNC:348 AHR   (drives the tier)
                       process "Activation"  -> grounded against GO, never part of the tier
```

Both halves stay recoverable, and the headline is unchanged by the correction (595 either
way) because the object still matches.

Grounding bare process words against GO is mostly unsuccessful — 27 of 265 — because GO
labels compound terms (`membrane hyperpolarization`), not bare verbs. The term is recorded
regardless.

### Implied direction

AOP titles that state no direction carry a silent implied *increased*: `"Activation, AhR"`
means increased activation. This is recorded as `direction_implied` rather than asserted as
a direction term, so nothing invents a word the author did not write.

## Direction vocabulary

Match these as the leading fragment. Both the bare form and the `-d`/`-ed` inflection.

```
Increase, Increased, Increasing
Decrease, Decreased, Decreasing
Reduction, Reduced
Elevation, Elevated
Activation, Activated
Inhibition, Inhibited
Induction, Induced
Impairment, Impaired
Alteration, Altered, Alterations
Disruption, Disrupted
Dysregulation, Dysregulated
Suppression, Suppressed
Accumulation, Accumulated
Depletion, Depleted
Formation, Formed
Binding, Bound
Loss, Lost
Occurrence, Occurrences
Up Regulation, Upregulation, Up-regulation
Down Regulation, Downregulation, Down-regulation
Overactivation, Hyperactivation
Deactivation, Inactivation
Modulation, Modulated
Change, Changed, Changes
Abnormal, Abnormality
Promotion, Antagonism, Agonism, Prolonged, Diminished, Decline
Disorganization / Disorganisation
Hyperpolarization / Hyperpolarisation, Depolarization / Depolarisation
N/A
Not Otherwise Specified
```

Note the British `-isation` spellings — the corpus contains both.

`N/A` and `Not Otherwise Specified` are AOP-Wiki's explicit "no direction" placeholders and
appear verbatim in real titles (`"N/A, Liver Cancer"` → `Liver Cancer` → `MONDO:0002691`).

## Cases the rule deliberately does not handle

- **Objects containing a comma before the direction split.** Rare; splitting on the *first*
  comma only, and requiring the leading fragment to be in the vocabulary, keeps false
  splits from happening. A title whose first fragment is not a direction term is left alone.
- **Compound objects joined by "and".** `"Learning and memory"` does not ground as a unit.
  This is expected — `/annotate/entities` on the raw title recovers both GO terms and the KE
  is tiered STRONG with two candidates. Do not try to split these in stage 1.
- **Titles that are already a bare ontology label.** They pass through untouched, which is
  the desired behaviour (`"Hepatic steatosis"` → `HP:0001397` EXACT).
