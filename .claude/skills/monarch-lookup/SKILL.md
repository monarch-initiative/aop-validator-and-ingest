---
name: monarch-lookup
description: Looks up a single term, Key Event title, or CURIE in the Monarch Knowledge Graph without running the full alignment pipeline. Use this when the user asks what a term maps to in Monarch, why something did or did not match, or to check one entity.
---

# Look up a term in the Monarch KG

This Skill is the ad-hoc companion to the AOP ↔ Monarch alignment pipeline. Use it to check
a single term or Key Event title, or to work out why something matched the way it did,
without running the full three-stage pipeline.

## Prerequisites

None. The hosted API needs no auth and no local setup:

```
https://api-v3.monarchinitiative.org/v3/api
```

`jq` is used in the examples below for readable output.

## Step-by-Step Process

### 1. Try the pipeline's own matcher first

This applies the same normalization, tiering, and disambiguation the full run uses, and is
almost always the right first move:

```bash
uv run python scripts/aop_monarch_align.py lookup "Activation, AhR"
```

Prints the tier, the chosen primary, and every candidate with its source step and flags.

### 2. Drop to raw endpoints to understand *why*

```bash
API=https://api-v3.monarchinitiative.org/v3/api

# Ground a string to entities (max 3 results, no relevance score)
curl -s -G "$API/ground" --data-urlencode "text=Hepatic steatosis" \
  | jq -r '.[] | "\(.id) | \(.category) | \(.name)"'

# Restrict by CURIE prefix or biolink category
curl -s -G "$API/ground" --data-urlencode "text=AhR" --data-urlencode "prefix=HGNC" \
  | jq -r '.[] | "\(.id) | \(.name) | \(.in_taxon_label)"'

# NER over free text -- handles compound titles that /ground cannot
curl -s -G "$API/annotate/entities" --data-urlencode "text=Impairment, Learning and memory" \
  | jq -r '.[] | select(.tokens) | . as $r | .tokens[] | "\($r.text) -> \(.id) | \(.name)"'

# Full-text search -- widest net, use when grounding returns nothing useful
curl -s -G "$API/search" --data-urlencode "q=apoptosis" --data-urlencode "limit=10" \
  | jq -r '.items[] | "\(.id) | \(.category) | \(.name)"'

# Resolve a CURIE directly, including its synonyms
curl -s "$API/entity/HP:0003287" | jq '{id, name, exact_synonym, synonym}'
```

### 3. Normalize a title without matching it

```bash
uv run python scripts/aop_parse.py check "Thyroxine (T4) in serum, Decreased"
```

## Why doesn't this ground?

Work down this list — these are the causes seen in practice.

**The title still has its AOP direction term.** `/ground` phrase-quotes its input, so
`"Activation, AhR"` returns zero results while `"AhR"` returns three. This is the single
most common cause. Normalize first.

**The title is compound.** `"Learning and memory"` grounds to nothing as a phrase, but
`/annotate/entities` returns `GO:0007612` *and* `GO:0007613`. Use the annotator for titles
naming more than one concept.

**Stripping went too far.** `"Loss of vision"` grounds to `HP:0000572` (Visual loss), but
bare `"vision"` grounds to `LOINC:54543-4`. Always try the raw title as well.

**The match exists under a synonym.** `"Mitochondrial dysfunction"` looks like a miss
because the entity is displayed as `HP:0003287 "Abnormality of mitochondrial metabolism"` —
but it carries `"Mitochondrial dysfunction"` as an `exact_synonym`. Check `/entity/{curie}`
before concluding a label mismatch is a bad match.

**Only three results come back.** `/ground` truncates to 3. `"Apoptosis"` returns bovine,
zebrafish, and Dictyostelium Reactome pathways, hiding human `R-HSA-109581`. Use `/search`
with a larger limit to see the full field.

**Genes come back as the wrong species.** `/ground` has no taxon preference — `"AhR"`
returns dog, pig, and mouse. Add `prefix=HGNC` for the human gene.

**Monarch genuinely has nothing better.** `"Thyroperoxidase"` returns only LOINC clinical
measurements; there is no protein entity under that name. This is a real coverage finding,
not a query bug.

## Categories and canonical prefixes

Categories come from `monarch-app: backend/src/monarch_py/datamodels/category_enums.py`. These are the
ones AOP Key Events actually hit:

| Biolink category | Canonical prefixes |
| --- | --- |
| `biolink:PhenotypicFeature` | `HP` (human), `UPHENO` (cross-species), `MP` (mouse), `ZP`, `XPO`, `WBPhenotype`, `FYPO` |
| `biolink:BiologicalProcess` / `MolecularActivity` / `CellularComponent` | `GO` |
| `biolink:Gene` | `HGNC` (human), `MGI`, `RGD`, `ZFIN`, `WB`, `NCBIGene` |
| `biolink:Disease` | `MONDO` |
| `biolink:ChemicalEntity` | `CHEBI` |
| `biolink:Pathway` | `Reactome`, species-coded (`R-HSA-` is human) |
| `biolink:AnatomicalEntity` / `Cell` | `UBERON` / `CL` |
| `biolink:ClinicalMeasurement` | `LOINC` |

Things that bite:

- **Chemicals are CHEBI-only.** MeSH is normalized to CHEBI at KG build time; there is no
  DrugBank, CAS, ChEMBL, or PubChem crosswalk in Monarch.
- **Reactome pathways are per-species** and flood generic process words — `apoptosis`
  returns bovine, zebrafish, and Dictyostelium entries before the human one.
- **`UPHENO` duplicates `HP`/`MP`** for the same concept by design. Those are one concept,
  not three matches.
- **`LOINC` clinical measurements** win bare nouns on string match and are almost never the
  intended referent of a Key Event.

## Rate limiting

The hosted API publishes no limit. Roughly 5 requests/second with retry and exponential
backoff on 429/5xx is safe; the pipeline caches responses on disk under `data/monarch-api-cache/`
so repeat lookups cost nothing.

## Files Modified

None. This Skill is read-only apart from the shared response cache under
`data/monarch-api-cache/`.

## Troubleshooting

**Empty array from `/ground`**: not an error — it means no entity matched the phrase. Work
through the causes above.

**`jq` parse error**: the API returned an error page rather than JSON. Re-run without the
`jq` pipe to see the raw response.

## Notes

- `/ground` returns **no relevance score**, so its ordering is not a confidence ranking.
  Never treat the first result as "the best" without comparing labels yourself.
- Grounding is fuzzy and will return something for almost any input. A returned entity is
  not evidence of a correct match — that is exactly why the pipeline tiers by string
  comparison rather than by whether a result came back.
