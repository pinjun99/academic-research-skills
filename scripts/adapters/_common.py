"""Shared helpers for ARS reference adapters.

These helpers are used by folder_scan.py, zotero.py, and obsidian.py.
They are also what a user-written adapter would copy and adapt.
"""
from __future__ import annotations
import datetime
import functools
import io
import json
import re
from collections import defaultdict
from collections.abc import Iterator
from itertools import chain, count, product
from pathlib import Path
from string import ascii_lowercase
from typing import Any

import yaml
from jsonschema import Draft202012Validator


def path_to_file_uri(path: Path | str) -> str:
    """Build an RFC 8089 ``file://`` URI from a filesystem path.

    Uses ``Path.as_uri()`` after resolving so spaces and reserved
    characters are percent-encoded (``Lee 2024 paper.pdf`` →
    ``file:///.../Lee%202024%20paper.pdf``). Naive ``f"file://{path}"``
    yields invalid URIs and is the codex-flagged P1 from T7.
    """
    return Path(path).resolve().as_uri()

ADAPTER_SPEC_VERSION = "1.0.0"  # bump when overview.md contract changes

_ENTRY_SCHEMA_PATH = (
    Path(__file__).resolve().parents[2]
    / "shared/contracts/passport/literature_corpus_entry.schema.json"
)
_RE_DOI_PREFIX = re.compile(r"^(?:https?://(?:dx\.|www\.)?doi\.org/|doi:)", re.I)
# Same pattern as `doi` in literature_corpus_entry.schema.json.
_RE_BARE_DOI = re.compile(r"10\.[0-9]{4,9}/[^\s]+")
_NON_ALNUM = re.compile(r"[^A-Za-z0-9]+")
_TITLE_WORD = re.compile(r"[A-Za-z]+")
_STOPWORDS = {
    "a", "an", "the", "of", "in", "on", "at", "by", "for", "to", "with",
    "and", "or", "but", "is", "are", "was", "were",
}


@functools.lru_cache(maxsize=1)
def _entry_validator() -> Draft202012Validator:
    schema = json.loads(_ENTRY_SCHEMA_PATH.read_text(encoding="utf-8"))
    return Draft202012Validator(schema, format_checker=Draft202012Validator.FORMAT_CHECKER)


def find_schema_problem(entry: dict[str, Any]) -> str | None:
    """Describe the first way `entry` fails the corpus entry schema, or return None.

    overview.md section 4 says an adapter must not emit an invalid entry, so
    a caller sends a failing entry to the rejection log as invalid_field_format.
    """
    errors = sorted(
        _entry_validator().iter_errors(entry),
        key=lambda error: [str(part) for part in error.absolute_path],
    )
    if not errors:
        return None
    where = ".".join(str(part) for part in errors[0].absolute_path) or "entry"
    return f"{where}: {errors[0].message[:200]}"


def strip_doi(doi: str | None) -> str | None:
    """Remove every leading DOI prefix. Blank input and bare prefixes give None."""
    if not doi:
        return None
    value = doi.strip()
    while prefix := _RE_DOI_PREFIX.match(value):
        value = value[prefix.end():].strip()
    return value or None


def coerce_doi(raw: Any) -> tuple[str | None, str | None]:
    """Turn a source DOI value into a bare DOI.

    Returns (doi, None) on success, where doi is None for an absent or blank
    value, or (None, error_detail) for a value that overview.md section 4
    sends to the rejection log as invalid_field_format.
    """
    if raw is None:
        return None, None
    if not isinstance(raw, str):
        return None, f"DOI must be a string, got {type(raw).__name__}"
    doi = strip_doi(raw)
    if doi and not _RE_BARE_DOI.fullmatch(doi):
        return None, f"DOI is not a bare DOI after removing prefixes: {doi}"
    return doi, None


def sanitize_citation_key(raw: str) -> str:
    """Strip non-alphanumeric characters. Does NOT lowercase."""
    return _NON_ALNUM.sub("", raw)


def _first_title_word_non_stopword(title_hint: str | None) -> str:
    if not title_hint:
        return ""
    for word in _TITLE_WORD.findall(title_hint):
        if word.lower() not in _STOPWORDS:
            return word.lower()
    return ""


def _alpha_suffixes() -> Iterator[str]:
    for length in count(1):
        for letters in product(ascii_lowercase, repeat=length):
            yield "".join(letters)


def _reserve_citation_key(
    base: str, existing: set[str], suffixes: Iterator[str] | None = None,
) -> str:
    """Reserve the first available key in the sequence base, basea, baseb, ..."""
    candidate = base
    if candidate in existing:
        for suffix in suffixes if suffixes is not None else _alpha_suffixes():
            candidate = base + suffix
            if candidate not in existing:
                break
    existing.add(candidate)
    return candidate


def make_citation_key(
    *, family: str, year: int, title_hint: str | None, existing: set[str]
) -> str:
    """Build a collision-safe citation key.

    Pattern: {family_lower}{year}{first_title_word_or_empty}. If that is
    already in `existing`, append `a`, `b`, `c`, ... (then aa, ab, ...).
    The chosen key is added to `existing` by reference.

    Falls back to "ref" when the sanitized base is empty (e.g., empty
    family with year=0 and no title_hint).
    """
    base = f"{family.lower()}{year}{_first_title_word_non_stopword(title_hint)}"
    base = sanitize_citation_key(base)
    # citation_key schema requires ^[A-Za-z]... so a pure-digit base
    # (e.g. family='' year=2024) would fail schema validation. Fall back.
    if not base or not base[0].isalpha():
        base = "ref"

    return _reserve_citation_key(base, existing)


def ensure_unique_citekey(key: str, existing: set[str]) -> str:
    """Disambiguate a pre-existing citation key against ``existing``.

    The returned key is sanitized to satisfy the schema pattern
    ``^[A-Za-z][A-Za-z0-9_:-]*$`` and is added to ``existing`` by
    reference. Collisions get an alpha suffix (a, b, ..., z, aa, ...)
    just like ``make_citation_key``.

    An empty base becomes ``ref``. A nonempty base that starts with a
    nonletter gets the ``ref`` prefix.
    """
    return _reserve_citation_key(normalize_citekey(key), existing)


def normalize_citekey(key: str) -> str:
    """Convert a source citekey to a schema-valid base."""
    cleaned_chars = []
    for ch in key:
        if ch.isascii() and (ch.isalnum() or ch in "_:-"):
            cleaned_chars.append(ch)
    base = "".join(cleaned_chars)
    if not base or not base[0].isalpha():
        # Prefix with 'ref' so the result satisfies the schema's
        # leading-letter constraint while preserving the original
        # numeric/punctuated tail when one exists.
        base = f"ref{base}" if base else "ref"

    return base


def assign_citekeys(entries: list[tuple[str, dict]]) -> list[dict]:
    """Assign unique keys to validated entries paired with their source citekeys.

    Each entry must already have a normalized citation_key. During allocation,
    the occupied keys only grow, so a per-base suffix iterator can resume where
    it left off.
    """
    existing: set[str] = set()
    suffixes = defaultdict(_alpha_suffixes)
    unchanged = []
    newly_valid = []
    for raw_key, entry in entries:
        # The previous normalizer kept Unicode letters and digits, which the
        # schema rejected. Allocate keys for previously accepted entries first.
        if any(ch.isalnum() and not ch.isascii() for ch in raw_key):
            newly_valid.append(entry)
        else:
            unchanged.append(entry)

    for entry in chain(unchanged, newly_valid):
        base = entry["citation_key"]
        entry["citation_key"] = _reserve_citation_key(base, existing, suffixes[base])
    return [entry for _, entry in entries]


def parse_csl_name(raw: str) -> dict[str, str]:
    """Parse a single name string into a CSL-JSON name object.

    Rules:
    - "{Institution Name}" -> {"literal": "Institution Name"}
    - "Family, Given" -> {"family": "Family", "given": "Given"}
    - "Family" (single token) -> {"family": "Family"}
    """
    raw = raw.strip()
    if raw.startswith("{") and raw.endswith("}"):
        return {"literal": raw[1:-1].strip()}
    if "," in raw:
        family, _, given = raw.partition(",")
        return {"family": family.strip(), "given": given.strip()}
    return {"family": raw}


def parse_semicolon_names(raw: str) -> list[dict[str, str]]:
    """Parse 'A, B; C, D' into a CSL name list. Empty segments are skipped."""
    raw = raw.strip()
    if not raw:
        return []
    return [parse_csl_name(part) for part in raw.split(";") if part.strip()]


def dump_yaml_stable(data: Any) -> str:
    """Dump YAML with sorted keys and deterministic formatting."""
    buf = io.StringIO()
    yaml.safe_dump(
        data,
        buf,
        sort_keys=True,
        default_flow_style=False,
        allow_unicode=True,
        width=1000,
    )
    return buf.getvalue()


def now_iso() -> str:
    """ISO 8601 in UTC with trailing 'Z' (RFC 3339 compatible)."""
    return datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def write_passport(path: Path, entries: list[dict[str, Any]]) -> None:
    """Write passport.yaml with literature_corpus[] sorted by citation_key."""
    sorted_entries = sorted(entries, key=lambda e: e.get("citation_key", ""))
    doc = {"literature_corpus": sorted_entries}
    path.write_text(dump_yaml_stable(doc), encoding="utf-8")


def write_rejection_log(
    path: Path,
    *,
    adapter_name: str,
    adapter_version: str,
    rejected: list[dict[str, Any]],
    input_source: str | None = None,
    total_input: int | None = None,
    total_accepted: int | None = None,
) -> None:
    """Write rejection_log.yaml with rejected[] sorted by source.

    summary.total_rejected is always set from len(rejected). When the caller
    knows the upstream input or accept count, pass total_input / total_accepted
    so the summary tells the full story; otherwise those keys are omitted.
    """
    sorted_rejected = sorted(rejected, key=lambda r: r.get("source", ""))
    summary: dict[str, int] = {"total_rejected": len(sorted_rejected)}
    if total_input is not None:
        summary["total_input"] = total_input
    if total_accepted is not None:
        summary["total_accepted"] = total_accepted

    doc: dict[str, Any] = {
        "adapter_name": adapter_name,
        "adapter_version": adapter_version,
        "generated_at": now_iso(),
        "rejected": sorted_rejected,
        "summary": summary,
    }
    if input_source is not None:
        doc["input_source"] = input_source

    path.write_text(dump_yaml_stable(doc), encoding="utf-8")
