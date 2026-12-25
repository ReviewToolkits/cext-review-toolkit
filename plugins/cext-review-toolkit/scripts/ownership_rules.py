#!/usr/bin/env python3
"""Read the generated, versioned C API ownership rules.

``data/ownership_rules.json`` stores each API once, with the CPython versions
each rule applies to. ``flat_list()`` turns it into the plain name lists the
scanners use today. Nothing here imports tree-sitter.
"""

import json
from pathlib import Path

_DATA_DIR = Path(__file__).resolve().parent.parent / "data"
RULES_PATH = _DATA_DIR / "ownership_rules.json"

# kind -> description. Each kind is a property of one API in one version.
FLAT_LIST_KINDS = {
    "new_ref_apis": "returns a new reference",
    "borrowed_ref_apis": "returns a borrowed reference",
    "always_null_apis": "returns NULL on every call (PyErr_Format and similar)",
    "steal_ref_apis": "steals a reference to an argument",
    "fails_without_exception_apis": "can fail without setting an exception",
}


def load_ownership_rules(path: Path | None = None) -> dict:
    """Load the generated rules file."""
    with open(path or RULES_PATH, encoding="utf-8") as f:
        return json.load(f)


def versions(rules: dict) -> list[str]:
    """CPython versions covered by the rules, in file order."""
    return [s["version"] for s in rules["sources"]]


def _variant_kinds(variant: dict) -> set[str]:
    kinds = set()
    ownership = variant["return"]["ownership"]
    if ownership == "new":
        kinds.add("new_ref_apis")
    elif ownership == "borrowed":
        kinds.add("borrowed_ref_apis")
    elif ownership == "always_null":
        kinds.add("always_null_apis")
    if variant["failure"].get("without_exception"):
        kinds.add("fails_without_exception_apis")
    for param in variant["params"]:
        if param.get("transfer", "").startswith("steals"):
            kinds.add("steal_ref_apis")
    return kinds


def flat_list(
    rules: dict, kind: str, wanted_versions: list[str] | None = None
) -> dict[str, list[str]]:
    """Names that have ``kind`` in at least one wanted version.

    Returns ``{api name: [versions where it has that kind]}``, sorted by name.
    ``wanted_versions=None`` means every version, i.e. the union across
    versions, and the values say which versions each name comes from.
    Raises ValueError for a version the rules do not cover.
    """
    if kind not in FLAT_LIST_KINDS:
        raise ValueError(f"unknown kind {kind!r}")
    known = versions(rules)
    unknown = [v for v in wanted_versions or [] if v not in known]
    if unknown:
        raise ValueError(f"unknown version(s) {unknown}; the rules cover {known}")
    wanted = set(wanted_versions) if wanted_versions else set(known)
    result: dict[str, list[str]] = {}
    for name in sorted(rules["apis"]):
        found: list[str] = []
        for variant in rules["apis"][name]["variants"]:
            if kind in _variant_kinds(variant):
                found.extend(v for v in variant["versions"] if v in wanted)
        if found:
            order = versions(rules)
            result[name] = sorted(set(found), key=order.index)
    return result
