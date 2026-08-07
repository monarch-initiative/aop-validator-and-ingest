"""
Stage 1 of the AOP-Wiki <-> Monarch KG alignment pipeline.

Reads whatever AOP-Wiki content has been dropped into the data directory and emits a
normalized Key Event table into the output directory. Follows this repo's convention:
`data/` holds downloaded source data, `output/` holds generated artifacts (both gitignored).

The important work here is title normalization: AOP KE titles use a "<Direction>, <Object>"
convention, and Monarch's /ground endpoint phrase-quotes its input, so an unnormalized
title matches nothing at all. See .claude/skills/references/ke-normalization.md.

Input: *.json AOP event exports. Only `title` and the event id are interpreted; every other
property is left alone and stays joinable on `ke_id`.

Usage:
    uv run python scripts/aop_parse.py parse
"""

from __future__ import annotations

import csv
import json
import re
import sys
import unicodedata
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterator, List

import typer
from loguru import logger
from typing import Annotated

app = typer.Typer(help="Parse AOP-Wiki content into a normalized Key Event table.")

# Leading fragments that describe *how* something changed rather than *what* changed.
# Order matters only for the "<Direction> of <Object>" form, where longer phrases must be
# tried first so "Up Regulation of X" isn't matched by a shorter prefix.
#
# This list was derived empirically from the leading/trailing comma fragments and
# first-word frequencies of a real 1595-event AOP-Wiki export, not from convention alone.
# Terms deliberately EXCLUDED even though they appear in leading position: "hyperplasia",
# "atrophy", "necrosis" and similar -- they are phenotypes in their own right (and exist as
# HP/MP terms), so stripping them would destroy the very thing we are trying to match.
DIRECTION_TERMS = [
    "not otherwise specified",
    "down regulation",
    "down-regulation",
    "downregulation",
    "up regulation",
    "up-regulation",
    "upregulation",
    "overactivation",
    "hyperactivation",
    "dysregulation",
    "dysregulated",
    "deactivation",
    "inactivation",
    "accumulation",
    "accumulated",
    "alterations",
    "alteration",
    "abnormality",
    "occurrences",
    "suppression",
    "suppressed",
    "impairment",
    "disruption",
    "disrupted",
    "occurrence",
    "activation",
    "inhibition",
    "modulation",
    "modulated",
    "activated",
    "inhibited",
    "increasing",
    "decreasing",
    "elevation",
    "depletion",
    "formation",
    "reduction",
    "induction",
    "impaired",
    "increased",
    "decreased",
    "abnormal",
    "elevated",
    "depleted",
    "altered",
    "induced",
    "changed",
    "changes",
    "reduced",
    "formed",
    "increase",
    "decrease",
    "change",
    "loss",
    "lost",
    "n/a",
    # Added from corpus frequency analysis -- absent from the convention-derived list.
    "promotion",
    "promoted",
    "antagonism",
    "antagonized",
    "agonism",
    "agonist",
    "antagonist",
    "activate",
    "activates",
    "inhibit",
    "inhibits",
    "prolonged",
    "prolongation",
    "diminished",
    "decline",
    "declined",
    "sustained",
    "enhanced",
    "enhancement",
    "elevation",
    "perturbation",
    "perturbed",
    "deficiency",
    "deficient",
    "excessive",
    "aberrant",
    "insufficient",
    "insufficiency",
    "weakened",
    "dimerization",
    # Found in the KE 700-800 range; note the British -isation spellings.
    "disorganization",
    "disorganisation",
]

# Terms that appear in the direction position but are NOT directions.
#
# The test: can the term take "increased" or "decreased" as a modifier? "Increased
# activation" and "reduced activation" both parse, so `activation` is the process being
# modified, not the modifier. "Increased increase" does not parse, so `increase` is a
# direction. Anything failing this test names a biological process or a phenotype in its own
# right, and stripping it would destroy the event the Key Event describes -- the same reason
# "hyperplasia", "atrophy" and "necrosis" were never in the vocabulary.
#
#   binding            GO:0005488
#   activation         cf. "reduced activation" / "increased activation"
#   inhibition         cf. "increased inhibition"
#   translocation      GO:0006810  transport / protein translocation
#   phosphorylation    GO:0016310
#   dephosphorylation  GO:0016311
#   hyperpolarization  GO:0060081  membrane hyperpolarization
#   depolarization     GO:0051899  membrane depolarization
#   formation          GO:0009058  biosynthetic process
#   dimerization       GO:0051260  protein homooligomerization
#   hypertrophy        a phenotype (HP/MP)
#
# When one of these leads a title, the title is left intact and matching falls to the NER
# annotator over the raw title, which resolves both the process and its object.
PROCESS_NOT_DIRECTION = {
    "binding", "bound",
    "activation", "activated", "activate", "activates",
    "deactivation", "inactivation", "overactivation", "hyperactivation",
    "inhibition", "inhibited", "inhibit", "inhibits",
    "induction", "induced",
    "formation", "formed",
    "accumulation", "accumulated",
    "dimerization",
    "modulation", "modulated",
    "perturbation", "perturbed",
    "agonism", "agonist", "antagonism", "antagonist", "antagonized",
    "translocation", "phosphorylation", "dephosphorylation", "hypertrophy",
    "hyperpolarization", "hyperpolarisation", "depolarization", "depolarisation",
    "disorganization", "disorganisation",
}

# DIRECTION_TERMS records what the corpus actually contains; the exclusion set above records
# which of those are not directions. Subtracting keeps both facts visible.
#
# A process term is NOT simply discarded. It is split off onto its own axis, exactly as the
# cellular/tissue/organ context is, so that:
#   - the object stays matchable       "Activation, AhR"  -> AhR       -> HGNC:348
#   - the process is kept, not lost    "Activation, AhR"  -> activation -> GO term
# Leaving the process inside the title instead destroys the object match: it breaks string
# equality and dilutes the NER coverage ratio, so AHR is still found but drops from EXACT to
# WEAK. Splitting is what makes both halves recoverable.
_DIRECTION_SET = set(DIRECTION_TERMS) - PROCESS_NOT_DIRECTION

# CURIEs an AOP may already carry, e.g. GO:0007612, HP:0001397, CHEBI:26523, MONDO:0002691.
CURIE_RE = re.compile(r"\b([A-Za-z][A-Za-z0-9_.]{1,20}):([A-Za-z0-9][A-Za-z0-9_.\-]{0,30})\b")

# Prefixes we treat as real ontology references when scraping free text for existing CURIEs.
KNOWN_PREFIXES = {
    "GO", "HP", "MP", "UPHENO", "MONDO", "CHEBI", "CL", "UBERON", "HGNC", "NCBIGene",
    "MGI", "RGD", "ZFIN", "WB", "ZP", "XPO", "FYPO", "WBPhenotype", "REACT", "PR", "VT",
}


# Words that mark a trailing parenthetical as CELLULAR / TISSUE / ORGAN context rather than
# an abbreviation of the phrase in front of it. Such a context is groundable in its own
# right -- CL for cell types, UBERON for tissues and organs.
TISSUE_WORDS = {
    "cell", "cells", "epithelium", "epithelial", "tissue", "tissues", "gland", "organ",
    "membrane", "mucosa", "cortex", "medulla", "lumen", "duct", "tubular", "tubule",
    "neuron", "neurons", "neuronal", "serum", "plasma", "blood", "liver", "kidney",
    "lung", "brain", "heart", "muscle", "bone", "skin", "thyroid", "ovary", "testis",
    "endometrium", "hepatocyte", "hepatocytes", "follicular", "urothelial", "corneal",
    "renal", "hepatic", "pulmonary", "bronchiolar", "forestomach", "hypothalamus",
    "pituitary", "adrenal", "prostate", "uterus", "placenta", "embryo", "larva",
    "mammary", "pleura", "peritoneum", "bronchioloalveolar", "alveolar", "bronchiole",
    "glomerulus", "glomerular", "stroma", "stromal", "parenchyma", "endothelium",
    "endothelial", "myocardium", "nephron", "synapse", "synaptic", "axon", "dendrite",
}

# Suffixes that mark a word as a cell type or tissue layer without needing to enumerate
# every one: podocyte, astrocyte, osteoblast, endothelium, mesoderm, ...
TISSUE_SUFFIXES = ("cyte", "cytes", "blast", "blasts", "thelium", "thelial", "derm")


@dataclass
class KeyEvent:
    aop_id: str = ""
    aop_title: str = ""
    ke_id: str = ""
    ke_title: str = ""
    ke_type: str = "KE"
    bio_level: str = ""
    ke_title_norm: str = ""
    direction_term: str = ""
    process_term: str = ""
    direction_implied: str = ""
    context_term: str = ""
    abbreviation: str = ""
    variants: List[str] = field(default_factory=list)
    existing_curies: List[str] = field(default_factory=list)
    source_file: str = ""


TSV_COLUMNS = [
    "aop_id", "aop_title", "ke_id", "ke_title", "ke_type", "bio_level",
    "ke_title_norm", "direction_term", "process_term", "direction_implied", "context_term",
    "abbreviation", "variants",
    "existing_curies", "source_file",
]


def squash(text: str) -> str:
    """Collapse whitespace and strip surrounding punctuation/quotes."""
    text = unicodedata.normalize("NFKC", text or "")
    text = re.sub(r"\s+", " ", text).strip()
    return text.strip(" \t\"'.;:")


def comparable(text: str) -> str:
    """Fold a string to the form used for equality comparisons.

    Lowercase, NFKD, hyphens/underscores/slashes to spaces, drop other punctuation,
    collapse whitespace. Shared with the align stage via import.
    """
    text = unicodedata.normalize("NFKD", text or "").lower()
    text = re.sub(r"[-_/]+", " ", text)
    text = re.sub(r"[^\w\s]", "", text)
    return re.sub(r"\s+", " ", text).strip()


# Direction terms folded into comparison space, built once. Note "n/a" folds to "na".
_COMPARABLE_DIRECTIONS = {comparable(term) for term in _DIRECTION_SET}
_COMPARABLE_PROCESSES = {comparable(term) for term in PROCESS_NOT_DIRECTION}


# Head nouns that mark a parenthetical as a MOLECULAR entity, not a place in the body.
# These take precedence over TISSUE_WORDS because a molecular name can legitimately contain
# an anatomical word -- "brain-derived neurotrophic factor" is a protein, not a brain.
MOLECULAR_WORDS = {
    "factor", "receptor", "protein", "enzyme", "complex", "kinase", "phosphatase",
    "channel", "transporter", "hormone", "gene", "mrna", "rna", "dna", "subunit",
    "pathway", "signaling", "signalling", "cascade", "domain", "ligand", "antibody",
    "cytokine", "chemokine", "isoform", "oxidase", "reductase", "synthase", "transferase",
}


def is_tissue_context(inner: str) -> bool:
    """True when a parenthetical names a cellular / tissue / organ context.

    Requires positive evidence. Treating "not an abbreviation" as "therefore context" was
    wrong: it classified "complex I" and "brain-derived neurotrophic factor" as places in
    the body.
    """
    words = comparable(inner).split()
    if not words:
        return False
    if any(word in MOLECULAR_WORDS for word in words):
        return False
    return any(
        word in TISSUE_WORDS or word.endswith(TISSUE_SUFFIXES)
        for word in words
    )


def looks_like_abbreviation(inner: str, preceding: str) -> bool:
    """Distinguish `(LH)` from `(hepatocytes)` in a trailing parenthetical.

    AOP titles use trailing parentheses for two unrelated purposes:

      "Increased, Luteinizing hormone (LH)"        -> LH abbreviates the phrase in front
      "Increase, Cytotoxicity (hepatocytes)"       -> hepatocytes is the cellular context

    Treating these alike is wrong: the abbreviation is a second name for the same entity,
    while the context is a separate entity that discriminates otherwise-identical KEs.
    """
    inner = inner.strip()
    if not inner:
        return False

    # Multi-word lowercase phrases are spelled-out names, not acronyms.
    if " " in inner and not inner.isupper():
        return False

    # Short, no spaces, and either all-caps or containing a digit: "LH", "PDH", "T4/T3".
    if len(inner) <= 10 and " " not in inner and (inner.isupper() or any(c.isdigit() for c in inner)):
        return True

    # Initials of the preceding words, e.g. "(CAR)" after "constitutive androstane receptor".
    initials = "".join(word[0] for word in comparable(preceding).split() if word)
    return bool(initials) and comparable(inner) == initials


def split_parenthetical(text: str) -> tuple[str, str, str]:
    """Split a trailing parenthetical off an object phrase.

    Returns (head, context, abbreviation) -- at most one of context/abbreviation is set.
    A parenthetical in the MIDDLE of a phrase is left alone: in
    "Estrogen receptor (ER) activity" the parenthetical is part of the name.

    A parenthetical that is neither a cellular/tissue/organ context nor an abbreviation --
    a molecular specification like "(complex I)" -- leaves the title unsplit, so it still
    reaches grounding intact as part of the raw title.
    """
    match = re.search(r"\s*\(([^()]*)\)\s*$", text)
    if not match:
        return text, "", ""
    head = text[: match.start()].strip()
    inner = squash(match.group(1))
    if not head or not inner:
        return text, "", ""
    if is_tissue_context(inner):
        return head, inner, ""
    if looks_like_abbreviation(inner, head):
        return head, "", inner
    return text, "", ""


def slash_alternatives(text: str) -> List[str]:
    """Expand a slash-joined phrase into its alternatives.

    "Adenomas/carcinomas" -> ["Adenomas", "carcinomas"]. Only splits when every part is a
    plausible standalone word, so "Glutamate-gated chloride channel" and ratios like
    "T4/T3" are not mangled into fragments.
    """
    if "/" not in text:
        return []
    parts = [p.strip() for p in text.split("/")]
    if len(parts) < 2 or not all(len(p) >= 4 and " " not in p for p in parts):
        return []
    return parts


def build_variants(norm: str, context: str, abbreviation: str, raw: str) -> List[str]:
    """Ordered alternate surface forms to try grounding, most specific first.

    The key move is recombining the cellular/tissue/organ context adjectivally, which is how
    the same concept is written when it is not parenthesised. This measurably improves
    grounding: bare "Hyperplasia" grounds to FBcv:0000444 (a fly term), while
    "urothelial hyperplasia" grounds to MONDO:0024483.
    """
    variants: List[str] = []

    def add(value: str) -> None:
        value = squash(value)
        if value and value not in variants:
            variants.append(value)

    if context:
        add(f"{context} {norm}")
        for part in slash_alternatives(norm):
            add(f"{context} {part}")
    add(norm)
    for part in slash_alternatives(norm):
        add(part)
    add(raw)

    # The abbreviation is deliberately NOT a grounding variant. Two- and three-letter
    # strings match far too eagerly: grounding "LH" returns the FlyBase gene `lh`, and
    # "PDH" returns "pyruvate dehydrogenase deficiency" -- a disease meaning the opposite
    # of the KE "Increased, Induction of pyruvate dehydrogenase (PDH)". It is kept on the
    # KeyEvent as metadata, not used as a query.
    return variants


@dataclass
class ParsedTitle:
    """The decomposition of one KE title."""

    norm: str = ""           # the object phrase, direction and trailing parenthetical removed
    direction: str = ""      # the stripped direction term, if any
    process: str = ""        # a biological process occupying the direction slot ("Activation")
    direction_implied: bool = False  # True when no direction was stated (AOP implies increased)
    context: str = ""        # cellular / tissue / organ context from a trailing parenthetical
    abbreviation: str = ""   # trailing parenthetical that abbreviates the phrase before it
    variants: List[str] = field(default_factory=list)  # surface forms to try grounding


def normalize_title(raw_title: str) -> ParsedTitle:
    """Decompose a KE title into its direction, object, and cellular/tissue/organ context.

    The raw title is never modified; stage 2 tries every variant, because stripping is not
    always an improvement -- "Loss of vision" grounds to HP:0000572 (Visual loss) while bare
    "vision" grounds to a LOINC clinical measurement.
    """
    title = squash(raw_title)
    if not title:
        return ParsedTitle()

    direction = ""
    process = ""
    obj = title

    def claim(fragment: str, remainder: str) -> bool:
        """Record a leading/trailing fragment as a direction or a process, if it is one."""
        nonlocal direction, process, obj
        folded = comparable(fragment)
        if not remainder.strip():
            return False
        if folded in _COMPARABLE_DIRECTIONS:
            direction = squash(fragment)
        elif folded in _COMPARABLE_PROCESSES:
            process = squash(fragment)
        else:
            return False
        obj = squash(remainder)
        return True

    # Form 1: "<Term>, <Object>" -- split on the FIRST comma only.
    if "," in title:
        head, _, tail = title.partition(",")
        claim(head, tail)

    # Form 2: "<Object>, <Term>" -- the trailing variant, e.g.
    # "Thyroid hormone synthesis, decreased" or "Thyroperoxidase, Inhibition".
    # Split on the LAST comma.
    if not (direction or process) and "," in title:
        head, _, tail = title.rpartition(",")
        claim(tail, head)

    # Form 3: "<Term> of <Object>" -- only if neither comma form applied. Split on the
    # first " of " and compare the head in folded space, so every spelling of a term
    # ("Up Regulation" / "Up-regulation" / "Upregulation") is handled by one rule.
    if not (direction or process):
        match = re.match(r"(?i)^(.{2,40}?)\s+of\s+(.+)$", title)
        if match:
            claim(match.group(1), match.group(2))

    # Form 4: "<Term> <Object>" with no comma and no "of" -- e.g. "Increased Mortality",
    # "Decreased SIRT1 expression". Roughly 10% of a real corpus. Only the FIRST word is
    # considered, and only if it is in the vocabulary, so "Mitochondrial dysfunction" and
    # "Influenza infection" are left intact.
    if not (direction or process):
        head, _, tail = title.partition(" ")
        claim(head, tail)

    obj, context, abbreviation = split_parenthetical(obj)
    obj = squash(obj)
    return ParsedTitle(
        norm=obj,
        direction=direction,
        process=process,
        # AOP titles that state no direction carry a silent implied "increased" --
        # "Activation, AhR" means increased activation of AhR. Recorded rather than
        # asserted, so downstream work can use it without the parser inventing a term
        # the author did not write.
        direction_implied=not direction,
        context=context,
        abbreviation=abbreviation,
        variants=build_variants(obj, context, abbreviation, title),
    )


def find_curies(*texts: str) -> List[str]:
    """Scrape recognized ontology CURIEs out of arbitrary text."""
    found: List[str] = []
    for text in texts:
        for prefix, local in CURIE_RE.findall(text or ""):
            if prefix in KNOWN_PREFIXES and f"{prefix}:{local}" not in found:
                found.append(f"{prefix}:{local}")
    return found


def _iter_json_events(payload: Any) -> Iterator[dict]:
    """Yield event dicts from the shapes an AOP export might use.

    Handles {"events": {id: {...}}}, {"events": [...]}, a bare list, and a bare id-keyed
    map. Anything else is rejected loudly rather than silently producing nothing.
    """
    container = payload.get("events", payload) if isinstance(payload, dict) else payload

    if isinstance(container, dict):
        for key, value in container.items():
            if isinstance(value, dict):
                yield {"_key": str(key), **value}
    elif isinstance(container, list):
        for value in container:
            if isinstance(value, dict):
                yield value


def parse_json(path: Path) -> Iterator[KeyEvent]:
    """Parse an AOP event-export JSON.

    Only `title` and the event id are interpreted. Every other property in the file is
    deliberately left alone -- their meanings are not yet defined, and guessing at them
    would bake wrong assumptions into the alignment. They remain available in the source
    file, joinable on `ke_id`, whenever they are specified.
    """
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        logger.error(f"{path.name}: not valid JSON ({exc}) - skipping")
        return

    count = 0
    for record in _iter_json_events(payload):
        title = squash(str(record.get("title") or ""))
        if not title:
            continue
        ke_id = record.get("ke_id") or record.get("id") or record.get("_key") or ""
        parsed = normalize_title(title)
        count += 1
        yield KeyEvent(
            ke_id=squash(str(ke_id)),
            ke_title=title,
            ke_title_norm=parsed.norm,
            direction_term=parsed.direction,
            process_term=parsed.process,
            direction_implied="increased" if parsed.direction_implied else "",
            context_term=parsed.context,
            abbreviation=parsed.abbreviation,
            variants=parsed.variants,
            existing_curies=find_curies(title),
            source_file=path.name,
        )

    if not count:
        logger.warning(f"{path.name}: no records with a 'title' property found")


# Only JSON is supported. Handlers for XML/CSV/text were removed rather than kept as
# untested guesses at formats nobody has supplied -- add one back against a real file.
PARSERS = {
    ".json": parse_json,
}


def collect(input_dir: Path) -> List[KeyEvent]:
    """Run the right parser over every recognized file in the input directory."""
    events: List[KeyEvent] = []
    files = sorted(p for p in input_dir.rglob("*") if p.is_file() and not p.name.startswith("."))
    if not files:
        raise typer.BadParameter(f"No files found in {input_dir}. Drop AOP-Wiki content there first.")

    for path in files:
        parser = PARSERS.get(path.suffix.lower())
        if parser is None:
            logger.warning(f"{path.name}: unsupported extension {path.suffix!r} - skipping")
            continue
        parsed = list(parser(path))
        logger.info(f"{path.name}: {len(parsed)} key events")
        events.extend(parsed)

    # Deduplicate on (aop_id, ke_id, comparable title); AOP exports repeat KEs heavily.
    seen: set[tuple[str, str, str]] = set()
    unique: List[KeyEvent] = []
    for event in events:
        key = (event.aop_id, event.ke_id, comparable(event.ke_title))
        if key in seen:
            continue
        seen.add(key)
        unique.append(event)

    dropped = len(events) - len(unique)
    if dropped:
        logger.info(f"Dropped {dropped} duplicate rows")
    return unique


def write_tsv(events: List[KeyEvent], path: Path) -> None:
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=TSV_COLUMNS, delimiter="\t", lineterminator="\n")
        writer.writeheader()
        for event in events:
            row = asdict(event)
            for column in ("existing_curies", "variants"):
                row[column] = "|".join(row[column])
            writer.writerow(row)


def read_tsv(path: Path) -> List[KeyEvent]:
    """Read key_events.tsv back. Used by the align stage."""
    with path.open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle, delimiter="\t")
        events = []
        for row in reader:
            lists = {
                column: [v for v in (row.pop(column, "") or "").split("|") if v]
                for column in ("existing_curies", "variants")
            }
            events.append(KeyEvent(**{**row, **lists}))
        return events


@app.command()
def parse(
    data_dir: Annotated[Path, typer.Option(help="Directory holding the AOP source export(s).")] = Path("data"),
    output_dir: Annotated[Path, typer.Option(help="Directory to write key_events.tsv into.")] = Path("output"),
    sample: Annotated[int, typer.Option(help="How many normalized titles to print for review.")] = 10,
) -> None:
    """Parse AOP-Wiki content in data/ into output/key_events.tsv."""
    input_dir = data_dir.resolve()
    output_dir = output_dir.resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    if not input_dir.is_dir():
        raise typer.BadParameter(f"{input_dir} does not exist. Create it and drop AOP-Wiki files in.")

    events = collect(input_dir)
    if not events:
        logger.error("No key events parsed. Check the input format against the skill docs.")
        raise typer.Exit(code=1)

    output = output_dir / "key_events.tsv"
    write_tsv(events, output)

    normalized = sum(1 for e in events if e.direction_term)
    empty = [e for e in events if not e.ke_title_norm]
    with_curies = sum(1 for e in events if e.existing_curies)
    aops = {e.aop_id for e in events if e.aop_id}
    types = {t: sum(1 for e in events if e.ke_type == t) for t in ("MIE", "KE", "AO")}

    logger.info(f"Wrote {len(events)} key events to {output}")
    logger.info(f"  distinct AOPs:        {len(aops) or 'unknown'}")
    logger.info(f"  MIE/KE/AO:            {types['MIE']}/{types['KE']}/{types['AO']}")
    logger.info(f"  direction term found: {normalized} ({normalized / len(events):.0%})")
    logger.info(f"  already carry CURIEs: {with_curies}")
    if empty:
        logger.warning(f"  {len(empty)} KE(s) normalized to an empty string - these cannot be matched")

    # Printed for eyeball review. A bad normalization rule silently poisons stage 2, so
    # this is checked BEFORE anyone runs the aligner.
    print(f"\nSample of {min(sample, len(events))} normalized titles:\n", file=sys.stderr)
    for event in events[:sample]:
        arrow = f"{event.ke_title!r} -> {event.ke_title_norm!r}"
        suffix = f"  [direction: {event.direction_term}]" if event.direction_term else ""
        print(f"  {arrow}{suffix}", file=sys.stderr)


@app.command()
def check(
    title: Annotated[str, typer.Argument(help="A single KE title to normalize.")],
) -> None:
    """Normalize one KE title and print the result. Useful for debugging the rules."""
    parsed = normalize_title(title)
    print(json.dumps({"raw": title, **asdict(parsed)}, indent=2))


if __name__ == "__main__":
    app()
