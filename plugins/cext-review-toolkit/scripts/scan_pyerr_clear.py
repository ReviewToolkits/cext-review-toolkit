#!/usr/bin/env python3
"""Audit PyErr_Clear() calls for exception swallowing in C extension code.

Finds PyErr_Clear() calls that are not preceded by PyErr_ExceptionMatches()
or similar type-checking calls. Unguarded clears silently swallow MemoryError,
KeyboardInterrupt, and SystemExit — a common and dangerous anti-pattern.

Usage:
    python scan_pyerr_clear.py [path] [--max-files N]
"""

import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from tree_sitter_utils import (
    get_node_text, walk_descendants,
)
from scan_common import (
    error_result,
    ScanRun,
    NO_FUNCTIONS_REASON,
    parse_common_args,
)


# APIs that check the exception type before clearing.
_EXCEPTION_CHECK_APIS = {
    "PyErr_ExceptionMatches",
    "PyErr_GivenExceptionMatches",
}

# APIs that fetch/inspect the current exception (weaker guard).
_EXCEPTION_FETCH_APIS = {
    "PyErr_Fetch",
    "PyErr_GetRaisedException",
    "PyErr_GetHandledException",
}

# Known hot-path function name patterns (heuristic).
_HOT_PATH_PATTERNS = re.compile(
    r'(?:get|set|next|iter|contains|subscript|length|item|repr|str|hash|call)',
    re.IGNORECASE,
)


def _find_pyerr_clear_calls(func: dict, source_bytes: bytes) -> list[dict]:
    """Find all PyErr_Clear() calls in a function body."""
    calls = []
    body_node = func["body_node"]
    for node in walk_descendants(body_node, type_filter="call_expression"):
        fn_node = node.child_by_field_name("function")
        if fn_node and get_node_text(fn_node, source_bytes) == "PyErr_Clear":
            calls.append({
                "node": node,
                "line": node.start_point[0] + 1,
            })
    return calls


def _has_exception_check_before(clear_node, func: dict,
                                 source_bytes: bytes) -> bool:
    """Check if there's a PyErr_ExceptionMatches() guarding a PyErr_Clear().

    Walks up from the clear call to find an enclosing if/else that checks
    the exception type. Also checks for PyErr_Fetch/GetRaisedException
    in the same scope (weaker guard but still intentional).
    """
    body_text = func["body"]
    clear_offset = clear_node.start_byte - func["body_node"].start_byte

    # Check the preceding context (up to 500 chars before the clear).
    start = max(0, clear_offset - 500)
    preceding = body_text[start:clear_offset]

    # Strong guard: ExceptionMatches check before clear.
    for api in _EXCEPTION_CHECK_APIS:
        if api in preceding:
            return True

    # Medium guard: exception fetch before clear (intentional handling).
    for api in _EXCEPTION_FETCH_APIS:
        if api in preceding:
            return True

    # Walk up the AST to check enclosing if conditions.
    node = clear_node.parent
    while node and node != func["body_node"]:
        if node.type in ("if_statement", "else_clause"):
            # Check the condition of the if statement.
            if node.type == "if_statement":
                cond = node.child_by_field_name("condition")
                if cond:
                    cond_text = get_node_text(cond, source_bytes)
                    for api in _EXCEPTION_CHECK_APIS:
                        if api in cond_text:
                            return True
            # Check if this else belongs to an if with ExceptionMatches.
            if node.type == "else_clause":
                parent_if = node.parent
                if parent_if and parent_if.type == "if_statement":
                    cond = parent_if.child_by_field_name("condition")
                    if cond:
                        cond_text = get_node_text(cond, source_bytes)
                        for api in _EXCEPTION_CHECK_APIS:
                            if api in cond_text:
                                return True
        node = node.parent

    return False


def _is_in_hot_path(func_name: str) -> bool:
    """Heuristic: check if function name suggests a hot path."""
    return bool(_HOT_PATH_PATTERNS.search(func_name))


def _check_pyerr_clear(func: dict, source_bytes: bytes) -> list[dict]:
    """Check a function for unguarded PyErr_Clear() calls."""
    findings = []
    clear_calls = _find_pyerr_clear_calls(func, source_bytes)

    for call in clear_calls:
        if _has_exception_check_before(call["node"], func, source_bytes):
            continue

        is_hot = _is_in_hot_path(func["name"])
        finding_type = ("broad_pyerr_clear_in_hot_path"
                        if is_hot else "unguarded_pyerr_clear")
        confidence = "high" if is_hot else "medium"

        findings.append({
            "type": finding_type,
            "file": "",
            "function": func["name"],
            "line": call["line"],
            "confidence": confidence,
            "detail": (
                f"PyErr_Clear() in '{func['name']}' without "
                f"PyErr_ExceptionMatches() guard — silently swallows "
                f"MemoryError, KeyboardInterrupt, SystemExit"
            ),
        })

    return findings


def analyze(target: str, *, max_files: int = 0) -> dict:
    """Scan C files for unguarded PyErr_Clear() calls."""
    scan = ScanRun(target, max_files=max_files)

    findings: list[dict] = []
    total_clears = 0

    for source in scan.source_files():
        source_bytes = source.source_bytes
        functions, rel = source.functions, source.rel
        if not functions:
            scan.skip(source.path, NO_FUNCTIONS_REASON)
            continue

        scan.mark_analyzed(source)

        for func in functions:
            clear_calls = _find_pyerr_clear_calls(func, source_bytes)
            total_clears += len(clear_calls)

            for f in _check_pyerr_clear(func, source_bytes):
                f["file"] = rel
                findings.append(f)

    return scan.result(findings, counts={"total_pyerr_clear_calls": total_clears})


def main() -> None:
    try:
        target, max_files = parse_common_args(sys.argv[1:])
        result = analyze(target, max_files=max_files)
        json.dump(result, sys.stdout, indent=2)
        sys.stdout.write("\n")
    except Exception as e:
        json.dump(error_result(e), sys.stdout, indent=2)
        sys.stdout.write("\n")
        sys.exit(1)


if __name__ == "__main__":
    main()
