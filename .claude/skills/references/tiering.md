# Match tiers and disambiguation

Every Key Event is assigned **exactly one** tier. Candidates are never discarded — each KE
carries every candidate found, each tagged with its own tier and the step that produced it —
but the KE's tier is the best tier among its candidates, and its `primary` candidate is the
one selected by the disambiguation rules below.

## Tiers

Tier is decided by **string-match quality alone**, independent of which endpoint produced
the candidate. The endpoint is recorded separately in `source_step` as provenance. A search
hit whose label is exactly the title is an exact match; the retrieval mechanism does not
make it worse.

| Tier | Definition |
| --- | --- |
| `EXACT` | The KE carried a CURIE that resolved via `/entity`, **or** the title is string-equal to a candidate's `name`, one of its `exact_synonym`s, its `symbol`, or its `full_name`. |
| `STRONG` | An `/annotate/entities` token covers the substantive part of the title, **or** the title is string-equal to a non-exact `synonym` (related/narrow/broad scope). |
| `WEAK` | A candidate was returned but nothing matched by string. Recorded with its label so the mismatch is visible. |
| `NONE` | No endpoint returned anything. |

Both the normalized and the raw title are tested; the best result across the two wins.

"String-equal" means equal after: lowercasing, Unicode NFKD normalization, replacing
hyphens/underscores/slashes with spaces, stripping all other punctuation, and collapsing
whitespace. `"Hepatic steatosis"` == `"hepatic steatosis"`. `"Up-regulation"` ==
`"up regulation"`.

"Substantive part of the title" means the annotator's matched span, after removing direction
terms and stopwords, covers at least 60% of the normalized title's remaining tokens. This
keeps `"Learning and memory"` → {`learning`, `memory`} at STRONG (100% coverage across two
tokens) while a stray one-word hit inside a long title stays WEAK.

## The headline number

```
aligned = EXACT + STRONG
coverage = aligned / total_KEs
```

**WEAK is never folded into the coverage figure.** It is reported as a separate review
worklist with the candidate label alongside the KE title, because that side-by-side is the
only way to judge whether a loose hit is real. `"Mitochondrial dysfunction"` →
`HP:0003287 Abnormality of mitochondrial metabolism` is the canonical example: arguably the
right concept, definitely not the same string, and a human should decide.

## Disambiguation — picking the primary candidate

Applied in order. These only choose which candidate is `primary`; the rest stay in the
`candidates` list.

1. **Tier first.** An EXACT candidate always outranks a STRONG one, which always outranks a
   WEAK one.

2. **Category preference**, to break ties within a tier:

   ```
   PhenotypicFeature > BiologicalProcess > Gene > Disease > ChemicalEntity > Pathway > everything else
   ```

   Rationale: AOP KEs are predominantly phenotypes and processes. Pathway is last because
   Reactome's per-species duplicates otherwise win generic process words on raw string match.

3. **Prefix preference within phenotype**: `HP` > `UPHENO` > `MP` > anything else. The
   others are retained and flagged `cross_species_duplicate` so the report can show that
   e.g. `HP:0001397` / `MP:0002628` / `UPHENO:7000257` are one concept, not three matches.

4. **Genes are always re-grounded with `prefix=HGNC`.** Bare `/ground` on a gene symbol
   returns dog/pig/mouse orthologs (see the `monarch-lookup` Skill). If the HGNC re-ground returns a
   hit, that becomes the primary gene candidate; if it returns nothing, fall back to the
   `/annotate/entities` hit and flag `no_human_ortholog`.

5. **Stable tie-break**: lowest CURIE, so reruns produce byte-identical output.

## Counting rules

- One KE contributes exactly 1 to exactly one tier bucket. A KE with two STRONG candidates
  (`Learning and memory`) counts once as STRONG, not twice.
- Cross-species duplicates of the primary do not increase any count.
- A KE appearing in multiple AOPs is counted once per `(aop_id, ke_id)` row in the per-AOP
  breakdown, and once per distinct `ke_id` in the overall total. The report states both,
  because AOP-Wiki reuses KEs heavily across AOPs and conflating the two inflates coverage.
