#!/usr/bin/env python3
"""Generate data/ownership_rules.json from the vendored refcounts.dat files.

Reads ``data/sources/refcounts/*.dat`` (CPython's ``Doc/data/refcounts.dat``
for each supported version) and ``data/ownership_overrides.json`` (reviewed
corrections), and writes one file that stores every API once, with the
versions each rule applies to.

Usage:
    python generate_ownership_rules.py            # rewrite ownership_rules.json
    python generate_ownership_rules.py --check    # exit 1 if it is out of date
    python generate_ownership_rules.py --compare  # report disagreements with
                                                  # data/api_tables.json
"""

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ownership_rules import RULES_PATH, flat_list, load_ownership_rules

_DATA_DIR = Path(__file__).resolve().parent.parent / "data"
_SOURCE_DIR = _DATA_DIR / "sources" / "refcounts"
_OVERRIDES_PATH = _DATA_DIR / "ownership_overrides.json"
_API_TABLES_PATH = _DATA_DIR / "api_tables.json"
SCHEMA_VERSION = 1

# PyObject* and the typed pointers CPython uses for object subtypes
# (PyTypeObject*, PyCodeObject*, PyFrameObject*, PyVarObject*, ...).
_OBJECT_POINTER = re.compile(r"Py\w*Object\*")

# refcount field of a PyObject* parameter -> what the function does with it.
_PARAM_EFFECT = {"0": "borrows", "+1": "increfs", "-1": "decrefs"}


class GenerationError(Exception):
    """The vendored data or the overrides cannot be turned into rules."""


def _split_line(line: str) -> list[str]:
    """Split ``function:type:param:refcount:comment`` (comment may hold ':')."""
    parts = line.split(":", 4)
    while len(parts) < 5:
        parts.append("")
    return [p.strip() for p in parts]


def parse_refcounts(text: str, corrections: dict[int, tuple[str, str]] | None = None):
    """Parse one refcounts.dat into ``{function: record}``.

    A function's lines form a block: the first line (empty param field) is the
    return value, the rest are parameters in order. ``corrections`` maps a
    1-based line number to ``(expected name, replacement name)``.

    Raises GenerationError, listing every problem found, if the text does not
    follow that structure.
    """
    corrections = corrections or {}
    apis: dict[str, dict] = {}
    errors: list[str] = []
    seen_lines: set[int] = set()
    current: str | None = None
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            current = None
            continue
        name, type_, param, refcount, comment = _split_line(line)
        if number in corrections:
            expected, replacement = corrections[number]
            if name != expected:
                errors.append(
                    f"line {number}: correction expects {expected!r}, found {name!r}"
                )
            else:
                name = replacement
            seen_lines.add(number)
        if name != current:
            if name in apis:
                errors.append(f"line {number}: {name} appears in two separate blocks")
                current = name
                continue
            if param:
                errors.append(
                    f"line {number}: block for {name} starts with parameter "
                    f"{param!r}, not a return line"
                )
                current = name
                continue
            apis[name] = {
                "return": {"type": type_, "refcount": refcount},
                "params": [],
            }
            if comment.strip(":"):
                apis[name]["return"]["comment"] = comment
            current = name
            continue
        if not param:
            errors.append(f"line {number}: second return line for {name}")
            continue
        entry = {"name": param, "type": type_, "refcount": refcount}
        if comment.strip(":"):
            entry["comment"] = comment
        apis[name]["params"].append(entry)
    for number in corrections:
        if number not in seen_lines:
            errors.append(f"line {number}: correction points past the end of the file")
    if errors:
        raise GenerationError("\n".join(errors))
    return apis


def _is_object_pointer(type_: str) -> bool:
    """True for ``PyObject*`` and typed object pointers, spaces ignored."""
    return bool(_OBJECT_POINTER.fullmatch(type_.replace(" ", "")))


def _derive(record: dict) -> dict:
    """Add ownership and failure fields that follow from the raw data."""
    ret = dict(record["return"])
    type_, refcount = ret["type"], ret["refcount"]
    if _is_object_pointer(type_):
        ownership = {"+1": "new", "0": "borrowed", "null": "always_null"}.get(
            refcount, "unknown"
        )
    else:
        ownership = "not_object"
    ret["ownership"] = ownership

    if ownership in ("new", "borrowed", "always_null"):
        failure = {"value": "NULL"}
    elif type_ == "void":
        failure = {"value": "none"}
    else:
        failure = {"value": "unknown"}

    params = []
    for p in record["params"]:
        p = dict(p)
        if _is_object_pointer(p["type"]):
            p["effect"] = _PARAM_EFFECT.get(p["refcount"], "unknown")
        else:
            p["effect"] = "not_object"
        params.append(p)
    return {"return": ret, "failure": failure, "params": params}


def _apply_overrides(per_version: dict, overrides: dict) -> None:
    """Apply ``rules`` overrides in place; fail if one no longer matches."""
    for rule in overrides.get("rules", []):
        for key in ("api", "source", "note"):
            if not rule.get(key):
                raise GenerationError(f"override {rule!r} is missing {key!r}")
        api = rule["api"]
        hit = False
        for version, apis in per_version.items():
            record = apis.get(api)
            if record is None:
                continue
            hit = True
            if "failure" in rule:
                record["failure"].update(rule["failure"])
            if "transfer" in rule:
                wanted = rule["param"]
                for name in [wanted] if isinstance(wanted, str) else wanted:
                    params = [p for p in record["params"] if p["name"] == name]
                    if len(params) != 1:
                        raise GenerationError(
                            f"override for {api}: no parameter {name!r} in {version}"
                        )
                    params[0]["transfer"] = rule["transfer"]
        if not hit:
            raise GenerationError(f"override for {api}: not in any vendored file")


def _corrections_for(overrides: dict, version: str) -> dict[int, tuple[str, str]]:
    result: dict[int, tuple[str, str]] = {}
    for c in overrides.get("name_corrections", []):
        for key in ("versions", "line", "found", "name", "source", "note"):
            if not c.get(key):
                raise GenerationError(f"name correction {c!r} is missing {key!r}")
        if version in c["versions"]:
            result[c["line"]] = (c["found"], c["name"])
    return result


def build_rules(source_dir: Path = _SOURCE_DIR, overrides_path: Path = _OVERRIDES_PATH):
    """Build the rules structure from the vendored files and the overrides."""
    manifest = json.loads((source_dir / "sources.json").read_text(encoding="utf-8"))
    overrides = json.loads(overrides_path.read_text(encoding="utf-8"))

    sources = []
    per_version: dict[str, dict] = {}
    for src in manifest["sources"]:
        path = source_dir / src["file"]
        data = path.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        if digest != src["sha256"]:
            raise GenerationError(
                f"{src['file']}: sha256 {digest} does not match sources.json"
            )
        version = src["version"]
        parsed = parse_refcounts(
            data.decode("utf-8"), _corrections_for(overrides, version)
        )
        per_version[version] = {name: _derive(rec) for name, rec in parsed.items()}
        sources.append(
            {
                "version": version,
                "ref": src["ref"],
                "commit": src["commit"],
                "file": f"sources/refcounts/{src['file']}",
                "sha256": digest,
            }
        )

    _apply_overrides(per_version, overrides)

    order = [s["version"] for s in sources]
    apis: dict[str, dict] = {}
    names = sorted({n for version in per_version.values() for n in version})
    for name in names:
        variants: list[dict] = []
        for version in order:
            record = per_version[version].get(name)
            if record is None:
                continue
            for variant in variants:
                if {k: variant[k] for k in record} == record:
                    variant["versions"].append(version)
                    break
            else:
                variants.append({"versions": [version], **record})
        apis[name] = {"variants": variants}

    return {
        "schema_version": SCHEMA_VERSION,
        "generated_by": "scripts/generate_ownership_rules.py",
        "upstream": manifest["upstream"],
        "upstream_path": manifest["path"],
        "sources": sources,
        "apis": apis,
    }


def render(rules: dict) -> str:
    """Serialize with one API per line, so diffs stay readable."""
    head = {k: v for k, v in rules.items() if k != "apis"}
    head_text = json.dumps(head, indent=2)[:-2]  # drop the closing brace
    lines = [
        f"    {json.dumps(name)}: {json.dumps(rules['apis'][name], separators=(',', ':'))}"
        for name in rules["apis"]
    ]
    return head_text + ',\n  "apis": {\n' + ",\n".join(lines) + "\n  }\n}\n"


def compare_with_api_tables(rules: dict, tables: dict) -> dict:
    """Report where the hand-written lists disagree with the generated rules.

    For each hand list: ``missing`` are generated names the hand list lacks,
    ``wrong`` are hand-list names whose generated rule says something else
    (with the reason), and ``unknown`` are names the vendored data does not
    cover at all.
    """
    pairs = {
        "new_ref_apis": "new_ref_apis",
        "borrowed_ref_apis": "borrowed_ref_apis",
        "steal_ref_apis": "steal_ref_apis",
    }
    report: dict[str, dict] = {}
    for table_key, kind in pairs.items():
        generated = flat_list(rules, kind)
        hand = list(tables[table_key])
        wrong = {}
        unknown = []
        for name in hand:
            if name in generated:
                continue
            api = rules["apis"].get(name)
            if api is None:
                unknown.append(name)
                continue
            variant = api["variants"][-1]
            wrong[name] = (
                f"return ownership is {variant['return']['ownership']!r}, "
                f"return type {variant['return']['type']!r}"
                if kind != "steal_ref_apis"
                else "no argument is marked as stolen"
            )
        report[table_key] = {
            "hand_count": len(hand),
            "generated_count": len(generated),
            "missing_from_hand_list": sorted(set(generated) - set(hand)),
            "wrong": wrong,
            "not_in_vendored_data": sorted(unknown),
        }
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--check", action="store_true", help="fail if out of date")
    group.add_argument(
        "--compare", action="store_true", help="compare with api_tables.json"
    )
    args = parser.parse_args(argv)

    try:
        if args.compare:
            tables = json.loads(_API_TABLES_PATH.read_text(encoding="utf-8"))
            print(
                json.dumps(
                    compare_with_api_tables(load_ownership_rules(), tables), indent=2
                )
            )
            return 0
        text = render(build_rules())
    except GenerationError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2

    if args.check:
        current = RULES_PATH.read_text(encoding="utf-8") if RULES_PATH.exists() else ""
        if current != text:
            print(
                "ownership_rules.json is out of date; run "
                "scripts/generate_ownership_rules.py",
                file=sys.stderr,
            )
            return 1
        return 0
    RULES_PATH.write_text(text, encoding="utf-8")
    print(f"wrote {RULES_PATH} ({len(text)} bytes)", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
