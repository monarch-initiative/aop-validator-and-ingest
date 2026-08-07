# Open questions — AOP ↔ Monarch alignment

A parking lot for design questions that are **genuinely unresolved**, so the pipeline can be
used as-is without the open items being silently forgotten or re-litigated from scratch.

Nothing here blocks running the pipeline. Each item explains what is currently happening,
what the evidence is, and what would have to be decided to close it.

Companion docs: `ke-normalization.md` (how titles are parsed), `tiering.md` (how matches are
scored). Settled decisions live there; only unsettled ones live here.

---

## 1. Directions vs. processes — RESOLVED

**Status: resolved. 265 KEs (17%) carry a process term.**

The governing test: **can the term take "increased" or "decreased" as a modifier?**
*"Increased activation"* parses, so `activation` is the process being modified.
*"Increased increase"* does not, so `increase` is a direction.

Everything failing that test moved to `PROCESS_NOT_DIRECTION` in `aop_parse.py`: `binding`,
`activation`, `inhibition`, `induction`, `formation`, `accumulation`, `dimerization`,
`modulation`, `perturbation`, `agonism`/`antagonism`, `translocation`, `phosphorylation`,
`dephosphorylation`, `hyperpolarization`, `depolarization`, `hypertrophy`, and inflections.

A process is **split onto its own axis**, not discarded and not left in place — see
question 2, which this resolved simultaneously. Full rationale and the measured cost of the
two wrong alternatives are in `ke-normalization.md`.

**Still open, minor:** grounding bare process words against GO succeeds for only 27 of 265,
because GO labels compound terms (`membrane hyperpolarization`) rather than bare verbs.
Composing the process with its object before grounding might do better, and is untried.

**Also worth revisiting:** a handful of terms remain classified as directions but are
arguably processes under the same test — `suppression`, `depletion`, `impairment`,
`disruption`, `promotion`, `dysregulation`. Each is direction-bearing (they all imply a
decrease or a perturbation), which is why they were left, but the line is not sharp.

---

## 2. Should a Key Event map to one entity, or several axes? — RESOLVED

**Status: resolved. Three axes.**

A KE title routinely encodes more than one thing, and the pipeline now models that
explicitly:

| Axis | Field | Grounded against | Affects the tier? |
| --- | --- | --- | --- |
| Object | `ke_title_norm` → `primary` | everything | **yes** — this alone |
| Process | `process_term` | GO | no |
| Cellular/tissue/organ context | `context_term` | CL, UBERON | no |

```
"Increase, Cytotoxicity (hepatocytes)"  ->  object "Cytotoxicity"
                                            context "hepatocytes" -> CL:0000182
"Activation, AhR"                       ->  object "AhR" -> HGNC:348
                                            process "Activation"
```

Only the object drives the tier, so "how many KEs align" stays a single countable number and
the extra axes cannot inflate it. That is what makes multi-axis modelling safe here.

**Still open:** whether a compound object (`"Learning and memory"` → `GO:0007612` +
`GO:0007613`) should count as one alignment or two. It currently counts once.

---

## 3. Compound anatomy contexts do not ground

**Status: open, low impact. 26 of 51 contexts ungrounded.**

Single-token contexts resolve cleanly against CL/UBERON:

| Context | Result |
| --- | --- |
| `hepatocytes` | `CL:0000182` hepatocyte |
| `club cells` | `CL:0000158` club cell |
| `Leydig cells` | `CL:0000178` Leydig cell |

Multi-word qualified anatomy does not, because `/ground` phrase-quotes its input:
`renal tubular cell`, `follicular cell`, `tubular epithelial cells`,
`glandular epithelial cells of endometrium`.

A `/search` fallback was **tried and rejected** — it returns near-misses that would assert a
wrong mapping (`follicular cell` → "follicular dendritic cell", `renal tubular cell` →
"proximal tubular epithelium"). Leaving the context ungrounded is more honest than filling it
with a plausible-but-wrong term.

**To close:** either accept partial coverage, or add a curated crosswalk for the recurring
compound contexts (there are few enough to enumerate).

---

## 4. The WEAK bucket is the real lever, and it is unexamined

**Status: open. 739 KEs (46%).**

The headline counts EXACT + STRONG only. WEAK means an entity came back but nothing matched
by string — a deliberately conservative floor, not an estimate.

Nobody has yet sampled the WEAK rows to find out what fraction are actually correct concepts
under a different label. Until that happens the true alignment rate is unknown; it is
somewhere between the reported figure and that figure plus most of 46%.

**To close:** stratified sample of 20–30 WEAK rows, hand-adjudicated. That single number
would let the report state a defensible range instead of only a floor.

Worth noting how easily a label mismatch hides a real match: `"Mitochondrial dysfunction"`
looks like a miss because the entity is displayed as
`HP:0003287 "Abnormality of mitochondrial metabolism"` — but it carries
`"Mitochondrial dysfunction"` as an `exact_synonym`, so it is EXACT.

---

## 5. Some aligned matches point at the wrong kind of thing

**Status: partially mitigated. 61 aligned KEs flagged.**

These count toward coverage — the string match is real — but the entity may not be what a
toxicologist means. The report lists them under "Aligned, but worth checking".

| KE | Matches | Why it is not clearly wrong |
| --- | --- | --- |
| `Thyroperoxidase, Inhibition` | `LOINC:LP17727-6` (a lab test) | Monarch has no protein entity under that name — a genuine coverage gap, not a query bug |
| `Increased Mortality` | `FBcv:0002004` (FlyBase) | Genuinely the best *string* match; `HP:0040006` is "Mortality/Aging", not equal |

Mitigations in place: `is_poor_primary` triggers a wider `/search` rescue, and a species
penalty prefers human/species-agnostic terms at equal tier. Both only work when a better
candidate is retrievable at all.

**To close:** decide whether LOINC should be excluded from candidacy outright rather than
merely deprioritised.

---

## 6. Source properties beyond `title` and `ke_id` are unused

**Status: deliberate, by instruction.**

The input carries ~25 further properties per event (`aop_ids`, `aop_count`,
`level_of_biological_organization`, `is_ao`, `taxonomy_terms`, `organ_term`, `cell_term`,
`life_stage_terms`, `sex_terms`, …). None are interpreted, because their meanings were not
defined and guessing would bake wrong assumptions into the results.

They remain joinable on `ke_id`. Wiring already exists and renders conditionally, so these
light up with no code change once populated:

- `aop_id` / `aop_title` → per-AOP coverage breakdown
- `ke_type` (MIE/KE/AO) → coverage by Key Event role
- `bio_level` → coverage by biological level

Two are especially relevant to alignment: `organ_term` and `cell_term` may already carry the
cellular/tissue/organ context that question 3 is trying to recover from free text, and
`taxonomy_terms` would resolve the species ambiguity behind the ZFA-vs-CL/UBERON preference.

---

## 7. Long-tail title forms still unhandled

**Status: open, ~2% of titles.**

Roughly 21% of titles carry no direction term, which is mostly correct — `Apoptosis`,
`Neuroinflammation`, `Heart failure`, `SARS-CoV-2 cell entry` are bare biology and should be
left alone. Within that, a small tail probably should have been split:

```
Death/Failure, Colony
Weakened, Colony              (handled)
dimerization, AHR/ARNT        (see question 1)
oxidation, ...                (deliberately not stripped — a real GO process)
malformation, ...             (deliberately not stripped — a real phenotype)
```

The cost of missing these is low: an unstripped title is still grounded raw and still sent to
the NER annotator, so it gets two chances regardless.

**Guard rail for anyone extending the vocabulary:** never add a term that names a phenotype
or process in its own right. `hyperplasia`, `atrophy`, `necrosis`, `oxidation` and
`malformation` are excluded for exactly this reason, and question 1 exists because that rule
was applied inconsistently.

---

## Settled — do not re-litigate

Recorded here so these are not rediscovered the hard way. Each was verified empirically
against the live API.

- **Titles must be normalized before grounding.** `/ground` phrase-quotes its input:
  `"Activation, AhR"` returns 0 results, `"AhR"` returns 3.
- **Ground the raw title too.** Stripping is not always an improvement —
  `"Loss of vision"` → `HP:0000572`, but bare `"vision"` → a LOINC lab test.
- **Never ground a bare abbreviation.** `LH` → the FlyBase gene `lh`; `PDH` →
  *pyruvate dehydrogenase deficiency*, the opposite of the KE's meaning. Both produced false
  EXACT matches.
- **Recombine tissue context adjectivally.** `Hyperplasia` → `MONDO:0005043` (generic);
  `urothelial hyperplasia` → `MONDO:0024483`.
- **Prefer the more specific matching variant.** Lowest-CURIE tie-breaking silently
  discarded tissue specificity.
- **Tier by string comparison, client-side.** `/ground` returns no relevance score.
- **Force `prefix=HGNC` for genes.** Bare grounding returns dog/pig/mouse orthologs.
- **Ground anatomy against CL/UBERON only, and singularize.** Structures like *hepatocyte*
  exist across species, so a species-scoped ontology is the wrong target when the KE does not
  name a species. `hepatocytes` under CL/UBERON returns nothing; `hepatocyte` returns
  `CL:0000182`.
- **A term that can take "increased"/"decreased" is a process, not a direction.** Split it
  onto its own axis: discarding it loses the process, leaving it in place costs 62 object
  matches.
- **Every biolink category the KG returns must appear in `CATEGORY_PREFERENCE`.** An unlisted
  category sorts last — which silently buried 356 Protein candidates behind LOINC lab tests,
  so KEs about acetylcholinesterase, BDNF and myelin basic protein matched the assay instead
  of the protein.
