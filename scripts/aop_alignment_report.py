"""
Stage 3 of the AOP-Wiki <-> Monarch KG alignment pipeline.

Reads output/alignment.json and renders report.md plus a self-contained report.html
alongside it.
This stage never calls the API -- alignment.json is the single source of truth, so the
report can be restyled or re-cut without spending a single request.

Usage:
    uv run python scripts/aop_alignment_report.py report
"""

from __future__ import annotations

import html
import json
from pathlib import Path
from typing import Any, Dict, List

import typer
from loguru import logger
from typing import Annotated

app = typer.Typer(help="Render the AOP <-> Monarch alignment report.")


@app.callback()
def _main() -> None:
    """Keep Typer in subcommand mode so `report` stays an explicit verb, matching the
    other two stages of the pipeline."""

TIERS = ["EXACT", "STRONG", "WEAK", "NONE"]

TIER_BLURB = {
    "EXACT": "title is string-equal to an entity name, exact synonym, symbol, or full name",
    "STRONG": "recognised by the KG's named-entity annotator, or equal to a looser synonym",
    "WEAK": "an entity came back but nothing matched by string - needs human review",
    "NONE": "no entity returned by any endpoint",
}

# Flags that mean "this matched, but a human should look at it".
REVIEW_FLAGS = {
    "no_human_ortholog": "gene has no human ortholog in the KG",
    "short_ner_span": "matched only a short abbreviation inside the title",
    "cross_species_duplicate": "same concept exists under several species namespaces",
}


def pct(numerator: int, denominator: int) -> str:
    return f"{numerator / denominator:.1%}" if denominator else "n/a"


def bar(value: int, total: int, width: int = 28) -> str:
    filled = round(width * value / total) if total else 0
    return "█" * filled + "·" * (width - filled)


def strip_prefix(category: str) -> str:
    return (category or "").replace("biolink:", "") or "(none)"


def poor_primary_rows(matches: List[dict]) -> List[dict]:
    """Aligned KEs whose primary is a lab test or a model-organism-only term.

    These count toward coverage -- the string match is real -- but the entity chosen may not
    be what a toxicologist means, so they are listed explicitly rather than buried.
    """
    rows = []
    for match in matches:
        primary = match.get("primary")
        if not primary or match["tier"] not in ("EXACT", "STRONG"):
            continue
        curie = primary.get("curie", "")
        prefix = curie.split(":", 1)[0] if ":" in curie else ""
        reason = ""
        if primary.get("category") == "biolink:ClinicalMeasurement":
            reason = "clinical measurement (LOINC), not a biological entity"
        elif prefix in ("Reactome", "REACT") and "R-HSA-" not in curie:
            reason = "non-human Reactome pathway"
        elif prefix in ("FBcv", "FB", "FYPO", "WBPhenotype", "ZP", "XPO", "DDPHENO", "APO"):
            reason = f"model-organism-only namespace ({prefix})"
        elif primary.get("taxon") and primary["taxon"] != "Homo sapiens":
            reason = f"non-human taxon ({primary['taxon']})"
        if reason:
            rows.append({**match, "_reason": reason})
    return rows


def render_markdown(data: Dict[str, Any]) -> str:
    summary = data["summary"]
    matches = data["matches"]
    total = summary["total_rows"]
    lines: List[str] = []

    lines.append("# AOP Key Events aligned to the Monarch Knowledge Graph\n")
    lines.append(
        f"**{summary['aligned']} of {total} Key Events ({pct(summary['aligned'], total)}) "
        f"align with an entity in the Monarch KG.**\n"
    )
    lines.append(
        "Alignment means EXACT + STRONG. WEAK matches are excluded from that number and "
        "listed separately for review, because a returned entity is not the same thing as "
        "a correct one.\n"
    )
    lines.append(f"- Source API: `{data.get('api', 'n/a')}`")
    lines.append(f"- Distinct Key Events: {summary['distinct_key_events']}")
    if summary["distinct_key_events"] != total:
        lines.append(
            f"- Coverage over distinct KEs: {summary['distinct_aligned']}/"
            f"{summary['distinct_key_events']} ({pct(summary['distinct_aligned'], summary['distinct_key_events'])})"
        )
    lines.append("")

    lines.append("## Tier breakdown\n")
    lines.append("| Tier | Count | Share | | Meaning |")
    lines.append("| --- | ---: | ---: | --- | --- |")
    for tier in TIERS:
        count = summary["tiers"][tier]
        lines.append(
            f"| `{tier}` | {count} | {pct(count, total)} | `{bar(count, total)}` | {TIER_BLURB[tier]} |"
        )
    lines.append("")

    if summary.get("matched_categories"):
        lines.append("## What the aligned Key Events matched to\n")
        lines.append("| Biolink category | Count |")
        lines.append("| --- | ---: |")
        for category, count in summary["matched_categories"].items():
            lines.append(f"| {strip_prefix(category)} | {count} |")
        lines.append("")

    for attr, heading in (("by_ke_type", "By Key Event type"), ("by_bio_level", "By biological level")):
        table = summary.get(attr) or {}
        meaningful = {k: v for k, v in table.items() if k != "(unspecified)"}
        if not meaningful:
            continue
        lines.append(f"## {heading}\n")
        lines.append("| " + heading.replace("By ", "").capitalize() + " | Total | Aligned | Coverage |")
        lines.append("| --- | ---: | ---: | ---: |")
        for key, bucket in sorted(meaningful.items(), key=lambda kv: -kv[1]["total"]):
            aligned = bucket["EXACT"] + bucket["STRONG"]
            lines.append(f"| {key} | {bucket['total']} | {aligned} | {pct(aligned, bucket['total'])} |")
        lines.append("")

    poor = poor_primary_rows(matches)
    if poor:
        lines.append("## Aligned, but worth checking\n")
        lines.append(
            f"{len(poor)} aligned Key Events matched an entity that is real but may not be "
            "the intended referent. These are counted as aligned; review them before "
            "quoting the headline number.\n"
        )
        lines.append("| KE | Matched | Why flagged |")
        lines.append("| --- | --- | --- |")
        for row in poor[:60]:
            primary = row["primary"]
            lines.append(
                f"| {row['ke_title']} | `{primary['curie']}` {primary['label']} | {row['_reason']} |"
            )
        if len(poor) > 60:
            lines.append(f"\n_{len(poor) - 60} more in `ke_matches.tsv`._")
        lines.append("")

    weak = [m for m in matches if m["tier"] == "WEAK"]
    if weak:
        lines.append("## Review worklist - WEAK matches\n")
        lines.append(
            f"{len(weak)} Key Events returned an entity that did not match by string. "
            "Each row shows the KE beside its best candidate so the mismatch is visible; "
            "some are correct concepts under a different label, many are not.\n"
        )
        lines.append("| KE title | Best candidate | Category |")
        lines.append("| --- | --- | --- |")
        for match in weak[:80]:
            primary = match.get("primary") or {}
            lines.append(
                f"| {match['ke_title']} | `{primary.get('curie', '')}` {primary.get('label', '')} "
                f"| {strip_prefix(primary.get('category', ''))} |"
            )
        if len(weak) > 80:
            lines.append(f"\n_{len(weak) - 80} more in `ke_matches.tsv` (filter `ke_tier == WEAK`)._")
        lines.append("")

    none = [m for m in matches if m["tier"] == "NONE"]
    if none:
        lines.append("## Unmatched Key Events\n")
        lines.append(f"{len(none)} Key Events returned nothing from any endpoint.\n")
        for match in none:
            lines.append(f"- {match['ke_title']}")
        lines.append("")

    lines.append("## Method\n")
    lines.append(
        "Each KE title is normalized (the AOP direction term is stripped: "
        "`\"Increase, Reactive oxygen species\"` -> `\"Reactive oxygen species\"`) and then "
        "matched against Monarch by, in order: resolving any CURIE the AOP already carries; "
        "grounding both the normalized and the raw title; running the KG's named-entity "
        "annotator over the raw title; and falling back to full-text search. Tiers are "
        "assigned by client-side string comparison, because the grounding endpoint returns "
        "no relevance score."
    )
    lines.append(
        "\nSee `.claude/skills/references/tiering.md` and `ke-normalization.md` for the full rules."
    )
    return "\n".join(lines)


def render_html(data: Dict[str, Any]) -> str:
    summary = data["summary"]
    matches = data["matches"]
    total = summary["total_rows"]
    esc = html.escape

    # Sequential ramp, dark-to-light, readable in both themes.
    tier_color = {
        "EXACT": "#1f6f54",
        "STRONG": "#4a9d7c",
        "WEAK": "#c9922f",
        "NONE": "#9a5b52",
    }

    def table(headers: List[str], rows: List[List[str]], aligns: List[str] | None = None) -> str:
        aligns = aligns or ["left"] * len(headers)
        head = "".join(f'<th style="text-align:{a}">{esc(h)}</th>' for h, a in zip(headers, aligns))
        body = "".join(
            "<tr>" + "".join(f'<td style="text-align:{a}">{c}</td>' for c, a in zip(row, aligns)) + "</tr>"
            for row in rows
        )
        return f'<div class="scroll"><table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>'

    segments = "".join(
        f'<div class="seg" style="width:{100 * summary["tiers"][t] / total if total else 0}%;'
        f'background:{tier_color[t]}" title="{t}: {summary["tiers"][t]}"></div>'
        for t in TIERS
    )
    legend = "".join(
        f'<span class="key"><i style="background:{tier_color[t]}"></i>{t} '
        f'<b>{summary["tiers"][t]}</b> <span class="muted">{pct(summary["tiers"][t], total)}</span></span>'
        for t in TIERS
    )

    parts: List[str] = []
    parts.append(f"""<header>
<h1>AOP Key Events aligned to the Monarch KG</h1>
<p class="lede"><b>{summary['aligned']} of {total}</b> Key Events
(<b>{pct(summary['aligned'], total)}</b>) align with an entity in the Monarch Knowledge Graph.</p>
<p class="muted">Alignment counts EXACT + STRONG only. WEAK matches are listed separately for
review &mdash; an entity coming back is not the same as it being correct.</p>
<div class="stack">{segments}</div>
<div class="legend">{legend}</div>
</header>""")

    parts.append("<h2>Tier breakdown</h2>")
    parts.append(table(
        ["Tier", "Count", "Share", "Meaning"],
        [[f'<code style="color:{tier_color[t]}">{t}</code>', str(summary["tiers"][t]),
          pct(summary["tiers"][t], total), esc(TIER_BLURB[t])] for t in TIERS],
        ["left", "right", "right", "left"],
    ))

    if summary.get("matched_categories"):
        top = max(summary["matched_categories"].values())
        rows = []
        for category, count in summary["matched_categories"].items():
            width = 100 * count / top if top else 0
            rows.append([
                esc(strip_prefix(category)),
                str(count),
                f'<div class="mini" style="width:{width}%"></div>',
            ])
        parts.append("<h2>What the aligned Key Events matched to</h2>")
        parts.append(table(["Biolink category", "Count", ""], rows, ["left", "right", "left"]))

    for attr, heading in (("by_ke_type", "By Key Event type"), ("by_bio_level", "By biological level")):
        data_table = {k: v for k, v in (summary.get(attr) or {}).items() if k != "(unspecified)"}
        if not data_table:
            continue
        rows = []
        for key, bucket in sorted(data_table.items(), key=lambda kv: -kv[1]["total"]):
            aligned = bucket["EXACT"] + bucket["STRONG"]
            rows.append([esc(key), str(bucket["total"]), str(aligned), pct(aligned, bucket["total"])])
        parts.append(f"<h2>{esc(heading)}</h2>")
        parts.append(table(["", "Total", "Aligned", "Coverage"], rows, ["left", "right", "right", "right"]))

    poor = poor_primary_rows(matches)
    if poor:
        parts.append("<h2>Aligned, but worth checking</h2>")
        parts.append(f'<p class="muted">{len(poor)} aligned Key Events matched something real that '
                     "may not be the intended referent. They are counted as aligned.</p>")
        parts.append(table(
            ["Key Event", "Matched", "Why flagged"],
            [[esc(r["ke_title"]),
              f'<code>{esc(r["primary"]["curie"])}</code> {esc(r["primary"]["label"])}',
              esc(r["_reason"])] for r in poor[:60]],
        ))

    weak = [m for m in matches if m["tier"] == "WEAK"]
    if weak:
        parts.append("<h2>Review worklist &mdash; WEAK matches</h2>")
        parts.append(f'<p class="muted">{len(weak)} Key Events returned an entity that did not match '
                     "by string. Shown beside the KE so the mismatch is visible.</p>")
        parts.append(table(
            ["Key Event", "Best candidate", "Category"],
            [[esc(m["ke_title"]),
              f'<code>{esc((m.get("primary") or {}).get("curie", ""))}</code> '
              f'{esc((m.get("primary") or {}).get("label", ""))}',
              esc(strip_prefix((m.get("primary") or {}).get("category", "")))] for m in weak[:80]],
        ))

    none = [m for m in matches if m["tier"] == "NONE"]
    if none:
        parts.append("<h2>Unmatched Key Events</h2>")
        parts.append(f'<p class="muted">{len(none)} returned nothing from any endpoint.</p>')
        parts.append('<ul class="plain">' + "".join(f"<li>{esc(m['ke_title'])}</li>" for m in none[:120]) + "</ul>")

    parts.append("""<h2>Method</h2>
<p>Each KE title is normalized &mdash; the AOP direction term is stripped, so
<code>"Increase, Reactive oxygen species"</code> becomes <code>"Reactive oxygen species"</code>
&mdash; then matched against Monarch by resolving any CURIE the AOP already carries, grounding
both the normalized and raw title, running the KG's named-entity annotator over the raw title,
and falling back to full-text search. Tiers are assigned by client-side string comparison,
because the grounding endpoint returns no relevance score.</p>""")

    body = "\n".join(parts)
    return f"""<title>AOP Key Events aligned to the Monarch KG</title>
<style>
:root {{
  --bg: #ffffff; --fg: #1a1c1e; --muted: #5f6672; --line: #e3e6ea;
  --card: #f7f8fa; --code: #eef1f4;
}}
@media (prefers-color-scheme: dark) {{
  :root {{ --bg:#14161a; --fg:#e6e9ee; --muted:#98a1b0; --line:#2a2f37; --card:#1c1f25; --code:#232830; }}
}}
:root[data-theme="dark"] {{ --bg:#14161a; --fg:#e6e9ee; --muted:#98a1b0; --line:#2a2f37; --card:#1c1f25; --code:#232830; }}
:root[data-theme="light"] {{ --bg:#ffffff; --fg:#1a1c1e; --muted:#5f6672; --line:#e3e6ea; --card:#f7f8fa; --code:#eef1f4; }}
body {{
  background: var(--bg); color: var(--fg); max-width: 60rem; margin: 0 auto; padding: 2rem 1.25rem 5rem;
  font: 16px/1.6 ui-sans-serif, -apple-system, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
  overflow-x: hidden;
}}
h1 {{ font-size: 1.7rem; line-height: 1.25; margin: 0 0 .75rem; letter-spacing: -.02em; }}
h2 {{ font-size: 1.15rem; margin: 2.75rem 0 .85rem; padding-bottom: .4rem; border-bottom: 1px solid var(--line); }}
.lede {{ font-size: 1.2rem; margin: 0 0 .5rem; }}
.muted {{ color: var(--muted); }}
header .muted {{ font-size: .93rem; }}
.stack {{ display: flex; height: 12px; border-radius: 6px; overflow: hidden; margin: 1.5rem 0 .85rem; background: var(--card); }}
.seg {{ height: 100%; }}
.legend {{ display: flex; flex-wrap: wrap; gap: .35rem 1.35rem; font-size: .87rem; }}
.key {{ display: inline-flex; align-items: center; gap: .4rem; }}
.key i {{ width: .68rem; height: .68rem; border-radius: 2px; display: inline-block; }}
.scroll {{ overflow-x: auto; margin: 0 0 1rem; }}
table {{ border-collapse: collapse; width: 100%; font-size: .9rem; }}
th, td {{ padding: .5rem .7rem; border-bottom: 1px solid var(--line); vertical-align: top; }}
th {{ font-weight: 600; color: var(--muted); font-size: .78rem; text-transform: uppercase; letter-spacing: .05em; white-space: nowrap; }}
tbody tr:hover {{ background: var(--card); }}
code {{ background: var(--code); padding: .1rem .35rem; border-radius: 4px; font-size: .85em;
        font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }}
.mini {{ height: 9px; background: #4a9d7c; border-radius: 2px; min-width: 2px; }}
ul.plain {{ padding-left: 1.1rem; font-size: .9rem; }}
ul.plain li {{ margin: .2rem 0; }}
</style>
{body}
"""


@app.command()
def report(
    output_dir: Annotated[Path, typer.Option(help="Directory holding alignment.json; reports are written here.")] = Path("output"),
) -> None:
    """Render report.md and report.html from alignment.json."""
    output_dir = output_dir.resolve()
    source = output_dir / "alignment.json"
    if not source.exists():
        raise typer.BadParameter(f"{source} not found. Run aop_monarch_align.py first.")

    data = json.loads(source.read_text())
    summary = data["summary"]

    (output_dir / "report.md").write_text(render_markdown(data), encoding="utf-8")
    (output_dir / "report.html").write_text(render_html(data), encoding="utf-8")

    logger.info(f"Wrote {output_dir / 'report.md'} and {output_dir / 'report.html'}")
    logger.info(
        f"Headline: {summary['aligned']}/{summary['total_rows']} "
        f"({pct(summary['aligned'], summary['total_rows'])}) aligned"
    )


if __name__ == "__main__":
    app()
