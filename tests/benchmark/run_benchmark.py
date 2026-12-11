"""Labelled benchmark for the core C scanners.

Each file under ``cases/<scanner>/`` is a small C extension fragment whose
real bugs are labelled with a marker comment on the line the scanner is
documented to report (see README.md for the line convention):

    return NULL;  /* expect: potential_leak_on_error var=first */

A scanner finding that matches a marker is a true positive. A finding with no
marker is a false positive. A marker with no finding is a missed bug.

Known false positives and misses are recorded in ``baseline.json``. The run
fails when a result differs from the baseline in either direction, so a
regression cannot slip in and an improvement has to be written down.

Usage:
    python tests/benchmark/run_benchmark.py                   # check
    python tests/benchmark/run_benchmark.py --update-baseline # record results
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
TESTS_DIR = HERE.parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from helpers import import_script

CASES_DIR = HERE / "cases"
BASELINE_PATH = HERE / "baseline.json"

# One marker per expected finding: /* expect: <finding type> [var=<name>] */
_MARKER = re.compile(r"/\*\s*expect:\s*(\w+)((?:\s+\w+=\w+)*)\s*\*/")


class CaseError(Exception):
    """A case file or scanner run is unusable, so results would be wrong."""


def parse_markers(source: str) -> list[dict]:
    """Return the expected findings labelled in a case file."""
    expected = []
    for lineno, text in enumerate(source.splitlines(), 1):
        for m in _MARKER.finditer(text):
            options = dict(part.split("=", 1) for part in m.group(2).split())
            unknown = set(options) - {"var"}
            if unknown:
                raise CaseError(
                    f"line {lineno}: unknown marker option(s) {sorted(unknown)}"
                )
            expected.append(
                {
                    "line": lineno,
                    "type": m.group(1),
                    "variable": options.get("var"),
                }
            )
    return expected


def finding_variable(finding: dict) -> str | None:
    return finding.get("variable") or finding.get("borrowed_var")


def lint_case(path: Path, source: str) -> None:
    """Reject case files that would silently hide findings.

    The scanners skip a finding when a nearby comment contains a suppression
    keyword such as "intentional" or "expected". A case comment that does so
    would turn a false positive or a true positive into nothing at all.
    """
    common = import_script("scan_common")
    utils = import_script("tree_sitter_utils")
    source_bytes = source.encode("utf-8")
    tree = utils.parse_bytes(source_bytes)
    for node in utils.walk_descendants(tree.root_node, "comment"):
        text = utils.get_node_text(node, source_bytes)
        if common.has_safety_annotation([text]):
            line = node.start_point[0] + 1
            raise CaseError(
                f"{path.name}:{line}: comment contains a scanner suppression "
                "keyword, which would hide findings; reword it"
            )


def _function_at(functions: list[dict], line: int) -> str:
    for func in functions:
        if func["start_line"] <= line <= func["end_line"]:
            return func["name"]
    return "?"


def _entry_id(rel: str, function: str, finding_type: str, variable) -> str:
    return f"{rel}::{function}::{finding_type}::{variable or '-'}"


def score_case(
    scanner_name: str, path: Path, findings: list[dict], functions: list[dict]
) -> dict:
    """Compare one case file's findings with its markers."""
    rel = f"{scanner_name}/{path.name}"
    expected = parse_markers(path.read_text(encoding="utf-8"))

    unmatched = list(findings)
    true_positives, missed = [], []
    for exp in expected:
        for finding in unmatched:
            if (
                finding["line"] == exp["line"]
                and finding["type"] == exp["type"]
                and exp["variable"] in (None, finding_variable(finding))
            ):
                unmatched.remove(finding)
                true_positives.append(
                    (finding["function"], exp["type"], finding_variable(finding))
                )
                break
        else:
            missed.append(
                (_function_at(functions, exp["line"]), exp["type"], exp["variable"])
            )

    return {
        "scanner": scanner_name,
        "case": rel,
        "true_positives": [_entry_id(rel, *t) for t in true_positives],
        "false_positives": [
            _entry_id(rel, f["function"], f["type"], finding_variable(f))
            for f in unmatched
        ],
        "missed": [_entry_id(rel, *m) for m in missed],
    }


def score_scanner_dir(scanner_dir: Path) -> list[dict]:
    """Run one scanner over its case directory and score every case file.

    A scanner given a file scans every C file next to it, so the scanner is
    run once on the directory and the findings are grouped by file name.
    """
    scanner_name = scanner_dir.name
    scanner = import_script(f"scan_{scanner_name}")
    utils = import_script("tree_sitter_utils")
    case_files = sorted(scanner_dir.glob("*.c"))

    functions = {}
    for path in case_files:
        source = path.read_text(encoding="utf-8")
        lint_case(path, source)
        source_bytes = source.encode("utf-8")
        functions[path.name] = utils.extract_functions(
            utils.parse_bytes(source_bytes), source_bytes
        )

    result = scanner.analyze(str(scanner_dir))
    health = result.get("parse_health", {})
    if (
        "error" in result
        or result.get("analysis_status") != "complete"
        or health.get("files_with_errors")
    ):
        raise CaseError(
            f"{scanner_name}: scan of the case directory is not clean "
            f"(status={result.get('analysis_status')!r}, "
            f"reasons={result.get('status_reasons')}, "
            f"parse errors in {health.get('files_with_errors')} file(s))"
        )

    by_file: dict[str, list[dict]] = {path.name: [] for path in case_files}
    for finding in result["findings"]:
        name = Path(finding["file"]).name
        if name not in by_file:
            raise CaseError(f"{scanner_name}: finding in unknown file {name!r}")
        by_file[name].append(finding)

    return [
        score_case(scanner_name, path, by_file[path.name], functions[path.name])
        for path in case_files
    ]


def run_all(cases_dir: Path = CASES_DIR) -> list[dict]:
    results = []
    for scanner_dir in sorted(p for p in cases_dir.iterdir() if p.is_dir()):
        results.extend(score_scanner_dir(scanner_dir))
    return results


def _entries(results: list[dict], key: str) -> Counter:
    counter: Counter = Counter()
    for r in results:
        counter.update(r[key])
    return counter


def load_baseline(path: Path = BASELINE_PATH) -> dict:
    if not path.exists():
        return {"false_positives": [], "missed": []}
    return json.loads(path.read_text(encoding="utf-8"))


def compare_to_baseline(results: list[dict], baseline: dict) -> dict:
    """Return entries that are new (regressions) or gone (improvements)."""
    report = {}
    for key in ("false_positives", "missed"):
        current = _entries(results, key)
        known = Counter(baseline.get(key, []))
        report[f"new_{key}"] = sorted((current - known).elements())
        report[f"fixed_{key}"] = sorted((known - current).elements())
    return report


def write_baseline(results: list[dict], path: Path = BASELINE_PATH) -> None:
    data = {
        "false_positives": sorted(_entries(results, "false_positives").elements()),
        "missed": sorted(_entries(results, "missed").elements()),
    }
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def summarize(results: list[dict]) -> list[tuple[str, str, int, int, int]]:
    """Per (scanner, finding type) counts of true positives, FPs and misses."""
    rows: dict[tuple[str, str], list[int]] = {}
    for r in results:
        for index, key in enumerate(("true_positives", "false_positives", "missed")):
            for entry in r[key]:
                finding_type = entry.split("::")[2]
                rows.setdefault((r["scanner"], finding_type), [0, 0, 0])[index] += 1
    return [(s, t, *counts) for (s, t), counts in sorted(rows.items())]


def format_report(results: list[dict], comparison: dict) -> str:
    lines = [f"{'scanner':<13}{'finding type':<28}{'TP':>4}{'FP':>5}{'missed':>8}"]
    totals = [0, 0, 0]
    for scanner, finding_type, tp, fp, missed in summarize(results):
        lines.append(f"{scanner:<13}{finding_type:<28}{tp:>4}{fp:>5}{missed:>8}")
        totals = [totals[0] + tp, totals[1] + fp, totals[2] + missed]
    lines.append(f"{'total':<41}{totals[0]:>4}{totals[1]:>5}{totals[2]:>8}")
    lines.append("")
    labels = {
        "new_false_positives": "NEW false positives (not in baseline)",
        "new_missed": "NEW missed bugs (not in baseline)",
        "fixed_false_positives": "Baseline false positives that no longer occur",
        "fixed_missed": "Baseline misses that are now found",
    }
    for key, label in labels.items():
        if comparison[key]:
            lines.append(f"{label}:")
            lines.extend(f"  {entry}" for entry in comparison[key])
    if any(comparison.values()):
        if comparison["fixed_false_positives"] or comparison["fixed_missed"]:
            lines.append(
                "Improvements must be recorded: run with --update-baseline "
                "and commit baseline.json."
            )
    else:
        lines.append("Matches baseline.")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--update-baseline",
        action="store_true",
        help="record the current false positives and misses in baseline.json",
    )
    args = parser.parse_args(argv)

    try:
        results = run_all()
    except CaseError as e:
        print(f"benchmark error: {e}", file=sys.stderr)
        return 2

    if args.update_baseline:
        write_baseline(results)
        print(f"Wrote {BASELINE_PATH}")

    comparison = compare_to_baseline(results, load_baseline())
    print(format_report(results, comparison))
    return 1 if any(comparison.values()) else 0


if __name__ == "__main__":
    sys.exit(main())
