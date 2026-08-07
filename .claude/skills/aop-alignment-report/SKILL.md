---
name: aop-alignment-report
description: Renders the AOP-to-Monarch alignment results as a Markdown report and a shareable HTML page. Use this when the user asks for a report, summary, or shareable view of the AOP alignment results.
---

# Report on AOP ↔ Monarch alignment

This Skill is stage 3 of the AOP-Wiki ↔ Monarch alignment pipeline. It turns
`alignment.json` into a written report and a self-contained HTML page.

## Prerequisites

`output/alignment.json` must exist — run the `aop-monarch-align` Skill first.

This stage **never calls the API**. `alignment.json` is the single source of truth, so the
report can be re-cut or restyled without spending a request.

## Step-by-Step Process

### 1. Render both outputs

```bash
uv run python scripts/aop_alignment_report.py report
```

Writes `output/report.md` and `output/report.html`.

### 2. Read the Markdown report

Read `output/report.md` before summarizing. Do not restate the numbers from memory —
quote the generated figures.

### 3. Publish the HTML page as an Artifact

Load the `artifact-design` skill first, then publish:

- `file_path`: `output/report.html`
- `favicon`: `🔗` (keep it stable across redeploys)
- `description`: one sentence naming the coverage figure

The page is already self-contained and theme-aware — it inlines all CSS, uses no external
resources, and supports both `prefers-color-scheme` and the viewer's `data-theme` toggle.
If the user wants charts beyond the built-in tier bar, load the `dataviz` skill before
writing any chart code.

### 4. Summarize honestly

Lead with the headline, then the caveats:

- `[n]/[total] ([pct])` of Key Events align — EXACT + STRONG.
- WEAK is excluded and listed as a review worklist. Say how many.
- Say how many aligned KEs carry a review flag (the "Aligned, but worth checking" section):
  clinical-measurement matches, model-organism-only namespaces, non-human taxa.

Do not present the coverage figure without the review-flag count. A match that is real but
points at a bovine pathway or a LOINC lab test is still counted, and the user needs to know
how much of the number is like that.

## What the report contains

| Section | Content |
| --- | --- |
| Headline | Aligned count, coverage percentage, stacked tier bar |
| Tier breakdown | Counts and shares for EXACT / STRONG / WEAK / NONE |
| Matched categories | Which biolink categories the aligned KEs resolved to |
| By KE type / biological level | Coverage cut by MIE-KE-AO and by level, when present |
| Aligned, but worth checking | Real matches whose primary may not be the intended referent |
| Review worklist | Every WEAK match beside its best candidate |
| Unmatched | Every KE that returned nothing |
| Method | How matching and tiering worked |

## Files Modified

- `output/report.md`
- `output/report.html`

## Troubleshooting

**"alignment.json not found"**: run `aop-monarch-align` first.

**Sections missing**: `By Key Event type` and `By biological level` only render when the
source data carried those properties. Their absence is expected when the input defined only
titles and ids.

**Tables truncated**: the review worklist caps at 80 rows and flagged matches at 60, with a
pointer to `ke_matches.tsv`. Raise the slices in `render_markdown` / `render_html` if the
user wants the full list inline.

## Notes

- Both outputs come from the same `alignment.json`, so the Markdown and HTML can never
  disagree.
- `ke_matches.tsv` is the flat, spreadsheet-friendly view: one row per candidate with tier,
  source step, matched field, and flags.
- The HTML deliberately has no JavaScript, so it renders under a strict CSP.
