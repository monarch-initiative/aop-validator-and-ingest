"""
Stage 2 of the AOP-Wiki <-> Monarch KG alignment pipeline.

Reads output/key_events.tsv (from aop_parse.py) and matches every Key Event against the
Monarch KG via the hosted v3 API. Writes output/ke_matches.tsv (one row per candidate) and
output/alignment.json (full structured result plus the summary counts).

The API response cache lives under data/, not output/, deliberately: `just clean` removes
output/, and the cache represents ~30 minutes of upstream fetching that should survive it.

The matching contract is documented in .claude/skills/references/tiering.md. In short:
/ground returns no relevance score, so tiers are decided by client-side string comparison,
and the headline coverage number is EXACT + STRONG only.

Usage:
    uv run python scripts/aop_monarch_align.py align
"""

from __future__ import annotations

import csv
import hashlib
import json
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx
import typer
from loguru import logger
from typing import Annotated

from aop_parse import KeyEvent, comparable, read_tsv

app = typer.Typer(help="Align AOP Key Events against the Monarch Knowledge Graph.")

DEFAULT_API = "https://api-v3.monarchinitiative.org/v3/api"

TIER_ORDER = {"EXACT": 0, "STRONG": 1, "WEAK": 2, "NONE": 3}

# Preference for picking the primary candidate among equal tiers. AOP Key Events are
# predominantly phenotypes and processes; Pathway is last because Reactome's per-species
# duplicates otherwise win generic process words on raw string match.
CATEGORY_PREFERENCE = [
    "biolink:PhenotypicFeature",
    "biolink:BiologicalProcess",
    "biolink:MolecularActivity",
    "biolink:CellularComponent",
    "biolink:Gene",
    # Monarch collapses genes and their reference proteins (see docs/Principles/
    # modeling-principles.md), so Protein sits directly beside Gene. Leaving it off the list
    # entirely was a bug: 356 protein candidates were ranking below every named category.
    "biolink:Protein",
    "biolink:Disease",
    "biolink:ChemicalEntity",
    "biolink:MolecularEntity",
    "biolink:AnatomicalEntity",
    "biolink:Cell",
    "biolink:Pathway",
    "biolink:SequenceVariant",
    "biolink:Genotype",
    "biolink:OrganismTaxon",
    "biolink:Case",
    # NamedThing is the fallback for entities with no specific category (PATO qualities,
    # FBcv, some UPHENO terms). It carries no information, so it ranks near the bottom --
    # but still above a clinical lab test. Every category the KG actually returns must
    # appear somewhere in this list; an unlisted one sorts last, which silently buried
    # 356 Protein candidates behind lab tests.
    "biolink:NamedThing",
    # Clinical measurements are lab-test concepts, not biology. They routinely win bare
    # nouns on string match ("vision" -> LOINC:54543-4) and are almost never the intended
    # referent of a Key Event, so they rank below everything else.
    "biolink:ClinicalMeasurement",
]

PHENOTYPE_PREFIX_PREFERENCE = ["HP", "UPHENO", "MP"]

# Namespaces that are specific to a non-human model organism. These are legitimate matches
# and are always retained as candidates, but when a species-agnostic or human alternative
# exists at the SAME tier, the latter is the better primary: reporting "Apoptosis" as a
# bovine Reactome pathway or "Increased Mortality" as a FlyBase term is technically a hit
# and practically useless.
NON_HUMAN_NAMESPACES = {
    "FB", "FBcv", "FBbt", "FBdv", "ZFIN", "ZP", "ZFA", "WB", "WBPhenotype", "WBbt",
    "WBLS", "MGI", "RGD", "XPO", "XAO", "DDPHENO", "FYPO", "PLANP", "APO", "SGD",
    "TAIR", "dictyBase", "PHIPO", "MP", "EMAPA", "MGPO",
}

# Reactome ids embed a species code: R-HSA- is human, R-BTA- bovine, R-DRE- zebrafish, etc.
HUMAN_REACTOME_MARKER = "R-HSA-"

# Minimum NER span length allowed to promote a candidate to STRONG. Short spans are almost
# always abbreviations inside a longer title -- "T4" in "Thyroxine (T4) in serum" matches
# the gene symbol T4, which is a false positive that would inflate the headline count.
MIN_NER_SPAN_CHARS = 4

# Tokens that carry no matching signal when measuring annotator span coverage.
STOPWORDS = {
    "a", "an", "and", "or", "of", "in", "the", "to", "for", "by", "with", "on", "at",
    "from", "into", "via", "level", "levels", "activity", "function", "production",
}


@dataclass
class Candidate:
    curie: str
    label: str = ""
    category: str = ""
    taxon: str = ""
    tier: str = "WEAK"
    source_step: str = ""
    matched_on: str = ""
    # Index of the earliest title variant this candidate matched. Variants are ordered
    # most-specific-first, so a lower number means a more specific match: "urothelial
    # hyperplasia" (0) is preferred over bare "hyperplasia" (1) when both are EXACT.
    variant_rank: int = 99
    flags: List[str] = field(default_factory=list)


@dataclass
class KeMatch:
    aop_id: str
    aop_title: str
    ke_id: str
    ke_title: str
    ke_title_norm: str
    ke_type: str
    bio_level: str
    tier: str
    primary: Optional[Dict[str, Any]]
    candidates: List[Dict[str, Any]]
    # Cellular / tissue / organ context, grounded separately from the KE's subject.
    context_term: str = ""
    context_curie: str = ""
    context_label: str = ""
    # A biological process occupying the direction slot ("Activation, AhR"), grounded
    # against GO. A third axis, like context -- never part of the tier.
    process_term: str = ""
    process_curie: str = ""
    process_label: str = ""


MATCH_COLUMNS = [
    "aop_id", "ke_id", "ke_title", "ke_title_norm", "ke_type", "bio_level",
    "ke_tier", "context_term", "context_curie", "context_label",
    "process_term", "process_curie", "process_label",
    "is_primary", "curie", "label", "category", "taxon",
    "candidate_tier", "source_step", "matched_on", "flags",
]

# The cellular/tissue/organ context is grounded against the cross-species ontologies only.
# Structures like "hepatocyte" or "hypothalamus" exist across species, so the species-scoped
# representation (ZFA, EMAPA, FBbt, ...) is the wrong target unless the KE is about that
# species -- and AOP titles do not say. CL covers cell types, UBERON tissues and organs.
CONTEXT_PREFIXES = ["UBERON", "CL"]

# Processes and molecular activities live in GO.
PROCESS_PREFIXES = ["GO"]

# Cache directory name, created inside the data directory. Kept out of output/ so that
# `just clean` cannot discard ~30 minutes of upstream fetching.
CACHE_DIRNAME = "monarch-api-cache"


class MonarchClient:
    """Throttled, retrying, on-disk-cached client for the Monarch v3 API.

    The cache is keyed on (path, params) so a rerun after a tiering change costs no
    requests at all -- which matters because tiering is the part most likely to be revised.
    """

    def __init__(self, base_url: str, cache_dir: Path, rate: float = 5.0, no_cache: bool = False):
        self.base_url = base_url.rstrip("/")
        self.cache_dir = cache_dir
        self.no_cache = no_cache
        self.min_interval = 1.0 / rate if rate > 0 else 0.0
        self._last_call = 0.0
        self.hits = 0
        self.misses = 0
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.client = httpx.Client(timeout=30.0, headers={"User-Agent": "aop-ingest/aop-alignment"})

    def _cache_path(self, path: str, params: Dict[str, Any]) -> Path:
        key = json.dumps({"path": path, "params": params}, sort_keys=True)
        digest = hashlib.sha256(key.encode()).hexdigest()[:20]
        return self.cache_dir / f"{path.strip('/').replace('/', '_')}_{digest}.json"

    def get(self, path: str, params: Optional[Dict[str, Any]] = None) -> Any:
        params = params or {}
        cache_file = self._cache_path(path, params)
        if not self.no_cache and cache_file.exists():
            self.hits += 1
            return json.loads(cache_file.read_text())

        self.misses += 1
        elapsed = time.monotonic() - self._last_call
        if elapsed < self.min_interval:
            time.sleep(self.min_interval - elapsed)

        payload: Any = None
        for attempt in range(4):
            try:
                response = self.client.get(f"{self.base_url}/{path.lstrip('/')}", params=params)
                self._last_call = time.monotonic()
                if response.status_code == 404:
                    payload = None
                    break
                if response.status_code in (429, 500, 502, 503, 504):
                    raise httpx.HTTPStatusError("retryable", request=response.request, response=response)
                response.raise_for_status()
                payload = response.json()
                break
            except (httpx.HTTPError, json.JSONDecodeError) as exc:
                if attempt == 3:
                    logger.error(f"{path} {params} failed after 4 attempts: {exc}")
                    payload = None
                    break
                backoff = 2**attempt
                logger.warning(f"{path} {params} attempt {attempt + 1} failed ({exc}); retrying in {backoff}s")
                time.sleep(backoff)

        cache_file.write_text(json.dumps(payload))
        return payload

    def close(self) -> None:
        self.client.close()


def entity_labels(entity: Dict[str, Any]) -> Dict[str, str]:
    """Every string on an entity that a title could legitimately be equal to.

    Keyed by which field it came from so the match reason survives into the output.
    """
    labels: Dict[str, str] = {}

    def add(value: Any, source: str) -> None:
        if isinstance(value, str) and value.strip():
            labels.setdefault(comparable(value), source)
        elif isinstance(value, list):
            for item in value:
                if isinstance(item, str) and item.strip():
                    labels.setdefault(comparable(item), source)

    add(entity.get("name"), "name")
    add(entity.get("symbol"), "symbol")
    add(entity.get("full_name"), "full_name")
    add(entity.get("exact_synonym"), "exact_synonym")
    return labels


def loose_labels(entity: Dict[str, Any]) -> Dict[str, str]:
    """Non-exact synonym scopes -- equality against these is STRONG, not EXACT."""
    labels: Dict[str, str] = {}
    for key in ("synonym", "related_synonym", "narrow_synonym", "broad_synonym"):
        value = entity.get(key)
        if isinstance(value, list):
            for item in value:
                if isinstance(item, str) and item.strip():
                    labels.setdefault(comparable(item), key)
    return labels


def make_candidate(entity: Dict[str, Any], step: str, *titles: str) -> Candidate:
    """Build a candidate and decide its own tier by comparing labels to the KE titles."""
    exact = entity_labels(entity)
    loose = loose_labels(entity)

    tier, matched_on, variant_rank = "WEAK", "", 99
    for index, title in enumerate(titles):
        folded = comparable(title)
        if not folded:
            continue
        if folded in exact:
            tier, matched_on, variant_rank = "EXACT", exact[folded], index
            break
        if folded in loose and tier == "WEAK":
            tier, matched_on, variant_rank = "STRONG", loose[folded], index

    return Candidate(
        curie=entity.get("id", ""),
        label=entity.get("name") or entity.get("symbol") or "",
        category=entity.get("category") or "",
        taxon=entity.get("in_taxon_label") or "",
        tier=tier,
        source_step=step,
        matched_on=matched_on,
        variant_rank=variant_rank,
    )


def significant_tokens(text: str) -> List[str]:
    return [t for t in comparable(text).split() if t and t not in STOPWORDS]


def annotation_coverage(spans: List[str], title: str) -> float:
    """Fraction of the title's significant tokens covered by annotator spans."""
    tokens = significant_tokens(title)
    if not tokens:
        return 0.0
    covered = set()
    for span in spans:
        for token in significant_tokens(span):
            if token in tokens:
                covered.add(token)
    return len(covered) / len(tokens)


def context_probes(term: str) -> List[str]:
    """Surface forms to try when grounding a cellular/tissue/organ context.

    AOP titles pluralise ("hepatocytes", "corneal cells") but CL and UBERON label their
    terms in the singular, so the plural form alone misses: grounding "hepatocytes" under
    CL/UBERON returns nothing while "hepatocyte" returns CL:0000182. (Unrestricted, the
    plural matches ZFA, which carries plural synonyms -- the wrong ontology for a structure
    that exists across species.)
    """
    term = (term or "").strip()
    if not term:
        return []
    probes = [term]
    words = term.split()
    if words and len(words[-1]) > 3 and words[-1].lower().endswith("s"):
        probes.append(" ".join(words[:-1] + [words[-1][:-1]]))
    return probes


def is_poor_primary(candidate: Candidate) -> bool:
    """True if this candidate is a technically-valid but practically-unhelpful primary.

    A bovine Reactome pathway for "Apoptosis" or a LOINC lab test for "Thyroperoxidase" is
    a real string match, but not the entity a toxicologist means. When the primary looks
    like this we widen retrieval (step E) before accepting it.
    """
    prefix = candidate.curie.split(":", 1)[0] if ":" in candidate.curie else ""
    if candidate.category == "biolink:ClinicalMeasurement":
        return True
    if prefix in NON_HUMAN_NAMESPACES:
        return True
    if prefix in ("Reactome", "REACT") and HUMAN_REACTOME_MARKER not in candidate.curie:
        return True
    return bool(candidate.taxon) and candidate.taxon != "Homo sapiens"


def better(a: Candidate, b: Candidate) -> Candidate:
    """Pick the preferred of two candidates: tier, then category, then prefix, then CURIE."""

    def rank(c: Candidate) -> tuple:
        category_rank = CATEGORY_PREFERENCE.index(c.category) if c.category in CATEGORY_PREFERENCE else len(CATEGORY_PREFERENCE)
        prefix = c.curie.split(":", 1)[0] if ":" in c.curie else ""

        # Species penalty, applied before category so a human/agnostic term of a slightly
        # less-preferred category still beats a model-organism one at the same tier.
        species_rank = 0
        if prefix in NON_HUMAN_NAMESPACES:
            species_rank = 1
        elif prefix in ("Reactome", "REACT") and HUMAN_REACTOME_MARKER not in c.curie:
            species_rank = 1
        elif c.taxon and c.taxon != "Homo sapiens":
            species_rank = 1

        if c.category == "biolink:PhenotypicFeature" and prefix in PHENOTYPE_PREFIX_PREFERENCE:
            prefix_rank = PHENOTYPE_PREFIX_PREFERENCE.index(prefix)
        elif c.category == "biolink:Gene":
            prefix_rank = 0 if prefix == "HGNC" else 1
        else:
            prefix_rank = 0
        # variant_rank before the CURIE tie-break: when two candidates are otherwise equal,
        # the one matching the more specific surface form wins. Without this, lowest-CURIE
        # ordering silently discarded tissue specificity -- MONDO:0005043 "hyperplasia"
        # beat MONDO:0024483 "urothelial hyperplasia" for a KE about urothelium.
        return (TIER_ORDER[c.tier], species_rank, category_rank, prefix_rank,
                c.variant_rank, c.curie)

    return a if rank(a) <= rank(b) else b


def align_key_event(event: KeyEvent, client: MonarchClient) -> KeMatch:
    """Run one KE through steps A-D and assign its tier."""
    # Every surface form the KE could legitimately be written as: the tissue-recombined
    # form first ("urothelial hyperplasia"), then the bare object, then the raw title.
    # Recombination matters -- bare "Hyperplasia" grounds to a FlyBase term while
    # "urothelial hyperplasia" grounds to MONDO:0024483.
    titles = list(event.variants) or [t for t in (event.ke_title_norm, event.ke_title) if t]
    candidates: List[Candidate] = []
    seen: set[str] = set()

    def push(candidate: Candidate) -> None:
        if candidate.curie and candidate.curie not in seen:
            seen.add(candidate.curie)
            candidates.append(candidate)

    # Step A -- a CURIE the AOP already carries is the strongest possible evidence.
    for curie in event.existing_curies:
        entity = client.get(f"entity/{curie}")
        if entity and entity.get("id"):
            candidate = make_candidate(entity, "entity", *titles)
            candidate.tier = "EXACT"
            candidate.matched_on = candidate.matched_on or "declared_curie"
            candidate.flags.append("from_aop_annotation")
            push(candidate)

    # Step B -- ground BOTH the normalized and the raw title. Stripping the direction term
    # is usually right but not always ("Loss of vision" beats "vision"), so try both.
    for title in titles:
        for entity in client.get("ground", {"text": title}) or []:
            push(make_candidate(entity, "ground", *titles))

    # Step C -- NER over the RAW title. Catches gene symbols and compound titles that
    # /ground cannot handle as a single phrase.
    segments = client.get("annotate/entities", {"text": event.ke_title}) or []
    annotated_spans = [
        segment.get("text") or ""
        for segment in segments
        if any(token.get("id") for token in segment.get("tokens") or [])
    ]
    coverage = annotation_coverage(annotated_spans, event.ke_title_norm or event.ke_title)

    for segment in segments:
        span = segment.get("text") or ""
        # A short span is an abbreviation inside a longer title, not the title's subject --
        # unless it IS the whole title (e.g. the KE "AhR").
        span_is_usable = (
            len(span.strip()) >= MIN_NER_SPAN_CHARS
            or comparable(span) == comparable(event.ke_title_norm or event.ke_title)
        )
        for token in segment.get("tokens") or []:
            candidate = make_candidate(token, "annotate", *titles)
            if candidate.tier == "WEAK" and coverage >= 0.6 and span_is_usable:
                candidate.tier = "STRONG"
                candidate.matched_on = f"ner_span:{span}"
            elif candidate.tier == "WEAK" and not span_is_usable:
                candidate.flags.append("short_ner_span")
            push(candidate)

    # Step D -- fuzzy fallback only if nothing above produced a usable candidate. A search
    # hit is never better than WEAK.
    if not any(c.tier in ("EXACT", "STRONG") for c in candidates):
        for title in titles:
            results = client.get("search", {"q": title, "limit": 10}) or {}
            for entity in results.get("items", [])[:10]:
                candidate = make_candidate(entity, "search", *titles)
                if candidate.tier == "STRONG":
                    candidate.tier = "STRONG"  # synonym equality still counts
                push(candidate)

    # Genes: bare grounding returns dog/pig/mouse orthologs, so force the human one.
    if any(c.category == "biolink:Gene" for c in candidates):
        human = None
        for title in titles:
            for entity in client.get("ground", {"text": title, "prefix": "HGNC"}) or []:
                human = make_candidate(entity, "ground:HGNC", *titles)
                human.flags.append("human_ortholog")
                push(human)
                break
            if human:
                break
        if human is None:
            for candidate in candidates:
                if candidate.category == "biolink:Gene":
                    candidate.flags.append("no_human_ortholog")

    # Mark cross-species phenotype duplicates so the report can show them as one concept.
    for candidate in candidates:
        if candidate.category == "biolink:PhenotypicFeature":
            prefix = candidate.curie.split(":", 1)[0]
            if prefix not in ("HP",) and any(
                other.category == "biolink:PhenotypicFeature"
                and other.curie != candidate.curie
                and comparable(other.label) == comparable(candidate.label)
                for other in candidates
            ):
                candidate.flags.append("cross_species_duplicate")

    # Step E -- rescue. /ground caps at 3 results, so a term whose top hits are all
    # model-organism duplicates never surfaces its human counterpart ("Apoptosis" returns
    # bovine/zebrafish/dicty Reactome, hiding R-HSA-109581). If the best candidate so far
    # is a poor primary, widen retrieval via /search before settling.
    if candidates:
        provisional = candidates[0]
        for candidate in candidates[1:]:
            provisional = better(provisional, candidate)
        if is_poor_primary(provisional):
            for title in titles:
                results = client.get("search", {"q": title, "limit": 20}) or {}
                for entity in results.get("items", []):
                    rescued = make_candidate(entity, "search:rescue", *titles)
                    # Tier is decided by string-match quality alone, so a rescued candidate
                    # is scored exactly like any other; we only decline ones that would be
                    # just as poor a primary as what we already have.
                    if not is_poor_primary(rescued):
                        rescued.flags.append("species_rescue")
                        push(rescued)

    # Ground the cellular/tissue/organ context separately, restricted to the cross-species
    # ontologies. This is a second axis of the KE, not a competitor to its subject, so it
    # never enters the candidate pool or affects the tier.
    context_curie = context_label = ""
    for probe in context_probes(event.context_term):
        hits = client.get("ground", {"text": probe, "prefix": CONTEXT_PREFIXES}) or []
        if hits:
            context_curie = hits[0].get("id", "")
            context_label = hits[0].get("name") or ""
            break

    # Same treatment for a process occupying the direction slot ("Activation, AhR").
    process_curie = process_label = ""
    if event.process_term:
        hits = client.get("ground", {"text": event.process_term, "prefix": PROCESS_PREFIXES}) or []
        if hits:
            process_curie = hits[0].get("id", "")
            process_label = hits[0].get("name") or ""

    if not candidates:
        return KeMatch(
            aop_id=event.aop_id, aop_title=event.aop_title, ke_id=event.ke_id,
            ke_title=event.ke_title, ke_title_norm=event.ke_title_norm,
            ke_type=event.ke_type, bio_level=event.bio_level,
            tier="NONE", primary=None, candidates=[],
            context_term=event.context_term, context_curie=context_curie,
            context_label=context_label,
            process_term=event.process_term, process_curie=process_curie,
            process_label=process_label,
        )

    primary = candidates[0]
    for candidate in candidates[1:]:
        primary = better(primary, candidate)

    ordered = sorted(
        candidates,
        key=lambda c: (TIER_ORDER[c.tier], c.curie != primary.curie, c.curie),
    )

    return KeMatch(
        aop_id=event.aop_id, aop_title=event.aop_title, ke_id=event.ke_id,
        ke_title=event.ke_title, ke_title_norm=event.ke_title_norm,
        ke_type=event.ke_type, bio_level=event.bio_level,
        tier=primary.tier,
        primary=asdict(primary),
        candidates=[asdict(c) for c in ordered],
        context_term=event.context_term,
        context_curie=context_curie,
        context_label=context_label,
        process_term=event.process_term,
        process_curie=process_curie,
        process_label=process_label,
    )


def summarize(matches: List[KeMatch]) -> Dict[str, Any]:
    """Compute the headline coverage plus the breakdowns the report needs."""
    tiers = {t: sum(1 for m in matches if m.tier == t) for t in ("EXACT", "STRONG", "WEAK", "NONE")}
    total = len(matches)
    aligned = tiers["EXACT"] + tiers["STRONG"]

    # AOP-Wiki reuses KEs across AOPs, so a distinct-KE count is reported alongside the
    # per-(AOP, KE) row count. Conflating the two inflates coverage.
    by_ke_id: Dict[str, str] = {}
    for match in matches:
        key = match.ke_id or comparable(match.ke_title)
        if key not in by_ke_id or TIER_ORDER[match.tier] < TIER_ORDER[by_ke_id[key]]:
            by_ke_id[key] = match.tier
    distinct_tiers = {t: sum(1 for v in by_ke_id.values() if v == t) for t in ("EXACT", "STRONG", "WEAK", "NONE")}
    distinct_aligned = distinct_tiers["EXACT"] + distinct_tiers["STRONG"]

    def breakdown(attr: str) -> Dict[str, Dict[str, int]]:
        out: Dict[str, Dict[str, int]] = {}
        for match in matches:
            key = getattr(match, attr) or "(unspecified)"
            bucket = out.setdefault(key, {"EXACT": 0, "STRONG": 0, "WEAK": 0, "NONE": 0, "total": 0})
            bucket[match.tier] += 1
            bucket["total"] += 1
        return out

    categories: Dict[str, int] = {}
    for match in matches:
        if match.primary and match.tier in ("EXACT", "STRONG"):
            category = match.primary.get("category") or "(none)"
            categories[category] = categories.get(category, 0) + 1

    return {
        "total_rows": total,
        "distinct_key_events": len(by_ke_id),
        "tiers": tiers,
        "aligned": aligned,
        "coverage": round(aligned / total, 4) if total else 0.0,
        "distinct_tiers": distinct_tiers,
        "distinct_aligned": distinct_aligned,
        "distinct_coverage": round(distinct_aligned / len(by_ke_id), 4) if by_ke_id else 0.0,
        "by_ke_type": breakdown("ke_type"),
        "by_bio_level": breakdown("bio_level"),
        "by_aop": breakdown("aop_id"),
        "matched_categories": dict(sorted(categories.items(), key=lambda kv: -kv[1])),
    }


def write_matches_tsv(matches: List[KeMatch], path: Path) -> None:
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=MATCH_COLUMNS, delimiter="\t", lineterminator="\n")
        writer.writeheader()
        for match in matches:
            base = {
                "aop_id": match.aop_id, "ke_id": match.ke_id, "ke_title": match.ke_title,
                "ke_title_norm": match.ke_title_norm, "ke_type": match.ke_type,
                "bio_level": match.bio_level, "ke_tier": match.tier,
                "context_term": match.context_term, "context_curie": match.context_curie,
                "context_label": match.context_label,
                "process_term": match.process_term,
                "process_curie": match.process_curie,
                "process_label": match.process_label,
            }
            if not match.candidates:
                writer.writerow({**base, "is_primary": "", "curie": "", "label": "",
                                 "category": "", "taxon": "", "candidate_tier": "NONE",
                                 "source_step": "", "matched_on": "", "flags": ""})
                continue
            primary_curie = (match.primary or {}).get("curie")
            for candidate in match.candidates:
                writer.writerow({
                    **base,
                    "is_primary": "yes" if candidate["curie"] == primary_curie else "",
                    "curie": candidate["curie"], "label": candidate["label"],
                    "category": candidate["category"], "taxon": candidate["taxon"],
                    "candidate_tier": candidate["tier"], "source_step": candidate["source_step"],
                    "matched_on": candidate["matched_on"], "flags": "|".join(candidate["flags"]),
                })


@app.command()
def align(
    output_dir: Annotated[Path, typer.Option(help="Directory holding key_events.tsv; results are written here.")] = Path("output"),
    data_dir: Annotated[Path, typer.Option(help="Directory holding the API response cache.")] = Path("data"),
    api: Annotated[str, typer.Option(help="Monarch v3 API base URL.")] = DEFAULT_API,
    limit: Annotated[int, typer.Option(help="Only process the first N key events (0 = all).")] = 0,
    rate: Annotated[float, typer.Option(help="Max requests per second.")] = 5.0,
    no_cache: Annotated[bool, typer.Option("--no-cache", help="Bypass the on-disk response cache.")] = False,
) -> None:
    """Match every Key Event in key_events.tsv against the Monarch KG."""
    output_dir = output_dir.resolve()
    data_dir = data_dir.resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    source = output_dir / "key_events.tsv"
    if not source.exists():
        raise typer.BadParameter(f"{source} not found. Run aop_parse.py first.")

    events = read_tsv(source)
    if limit:
        events = events[:limit]
    logger.info(f"Aligning {len(events)} key events against {api}")

    client = MonarchClient(api, data_dir / CACHE_DIRNAME, rate=rate, no_cache=no_cache)
    matches: List[KeMatch] = []
    try:
        for index, event in enumerate(events, start=1):
            matches.append(align_key_event(event, client))
            if index % 25 == 0 or index == len(events):
                logger.info(f"  {index}/{len(events)}")
    finally:
        client.close()

    summary = summarize(matches)
    write_matches_tsv(matches, output_dir / "ke_matches.tsv")
    (output_dir / "alignment.json").write_text(json.dumps(
        {"api": api, "summary": summary, "matches": [asdict(m) for m in matches]},
        indent=2,
    ))

    tiers = summary["tiers"]
    logger.info(f"Cache: {client.hits} hits, {client.misses} misses")
    logger.info(
        f"EXACT {tiers['EXACT']} | STRONG {tiers['STRONG']} | "
        f"WEAK {tiers['WEAK']} | NONE {tiers['NONE']}"
    )
    logger.info(
        f"ALIGNED (EXACT+STRONG) = {summary['aligned']}/{summary['total_rows']} "
        f"= {summary['coverage']:.1%}"
    )
    logger.info(f"Wrote {output_dir / 'ke_matches.tsv'} and {output_dir / 'alignment.json'}")


@app.command()
def lookup(
    title: Annotated[str, typer.Argument(help="A single KE title to align.")],
    api: Annotated[str, typer.Option(help="Monarch v3 API base URL.")] = DEFAULT_API,
    data_dir: Annotated[Path, typer.Option(help="Directory holding the API response cache.")] = Path("data"),
) -> None:
    """Align one KE title and print the full result. Useful for spot-checks."""
    from aop_parse import normalize_title

    parsed = normalize_title(title)
    event = KeyEvent(
        ke_title=title,
        ke_title_norm=parsed.norm,
        direction_term=parsed.direction,
        process_term=parsed.process,
        context_term=parsed.context,
        abbreviation=parsed.abbreviation,
        variants=parsed.variants,
    )
    client = MonarchClient(api, data_dir.resolve() / CACHE_DIRNAME)
    try:
        result = align_key_event(event, client)
    finally:
        client.close()
    print(json.dumps(asdict(result), indent=2))


if __name__ == "__main__":
    app()
