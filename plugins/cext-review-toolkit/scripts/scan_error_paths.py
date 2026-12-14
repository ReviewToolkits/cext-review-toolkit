#!/usr/bin/env python3
"""Find error handling bugs in C extension code.

Detects missing NULL checks, return-without-exception, exception clobbering,
and unchecked PyArg_Parse calls.

Usage:
    python scan_error_paths.py [path] [--max-files N]
"""

import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from tree_sitter_utils import (
    find_calls_in_scope,
    find_return_statements,
    get_node_text,
    walk_descendants,
)
from scan_common import (
    error_result,
    ScanRun,
    load_api_tables,
    find_assigned_variable,
    is_suppressed_by_comment,
    PYARG_PARSE_APIS,
    parse_common_args,
)
from scan_type_slots import find_iternext_functions


_PYERR_SET_APIS = {
    "PyErr_SetString",
    "PyErr_Format",
    "PyErr_SetObject",
    "PyErr_NoMemory",
    "PyErr_BadArgument",
    "PyErr_SetNone",
    "PyErr_BadInternalCall",
    "PyErr_SetFromErrno",
    "PyErr_SetFromErrnoWithFilename",
    "PyErr_SetFromWindowsErr",
}

# APIs that can return NULL without setting an exception, so a NULL check on
# their result does not show that an exception is pending. Each one is
# documented that way in the CPython C-API reference.
_FAILS_WITHOUT_EXCEPTION = {
    "PyIter_Next",  # NULL at exhaustion
    "PyDict_GetItem",  # NULL for a missing key
    "PyDict_GetItemString",
    "PyDict_GetItemWithError",  # NULL, no exception, when the key is absent
    "PySys_GetObject",  # NULL when the name is not found
    "PyImport_GetModule",  # NULL when the module is not imported yet
}

# Functions that only adjust a reference count and return their argument, so
# a NULL result never comes from a failure.
_CANNOT_FAIL_APIS = {"Py_NewRef", "Py_XNewRef"}

# int-returning APIs where 0 is a normal result (key missing, iterator
# exhausted, key inserted) and only a negative return is an error. A `!` test
# on their result is not an error test.
_NEGATIVE_ONLY_ERROR_APIS = {
    "PyDict_GetItemRef",
    "PyDict_GetItemStringRef",
    "PyDict_Pop",
    "PyDict_PopString",
    "PyDict_SetDefaultRef",
    "PyIter_NextItem",
}

# Calls that are only made when an exception is known to be pending.
_EXCEPTION_PROBE_APIS = {"PyErr_Occurred", "PyErr_ExceptionMatches"}

_NULL_ERROR_TEST = re.compile(r"==\s*NULL|NULL\s*==|!\s*\w")
_NEGATIVE_ERROR_TEST = re.compile(r"<\s*0\b|==\s*-\s*1\b|(?:^|[\s(!&|])-1\s*==")

_CLEANUP_APIS = {
    "Py_DECREF",
    "Py_XDECREF",
    "Py_CLEAR",
    "Py_SETREF",
    "PyMem_Free",
    "PyObject_Free",
    "free",
}

# APIs that return -1 on error and 0/1 otherwise ("tri-state" ints). Their
# result MUST be checked with `< 0` before being used as a boolean, because
# C's logical operators treat -1 as true -- so `x && PyObject_IsTrue(y)` or
# `if (PyObject_IsTrue(y))` silently misreads the error case and can return a
# result with a pending exception set (SystemError) or corrupt state.
_TRISTATE_INT_APIS = {
    "PyObject_IsTrue",
    "PyObject_Not",
    "PyObject_RichCompareBool",
    "PyObject_IsInstance",
    "PyObject_IsSubclass",
    "PySequence_Contains",
    "PyDict_Contains",
    "PySet_Contains",
    "PyMapping_HasKeyWithError",
    "PyMapping_HasKeyStringWithError",
    "PyObject_HasAttrWithError",
    "PyObject_HasAttrStringWithError",
}

_COMPARISON_OPERATORS = {"<", ">", "<=", ">=", "==", "!="}


def _check_missing_null_check(func, source_bytes, api_tables):
    """Find new-ref API calls whose result is used without NULL check."""
    findings = []
    body = func["body_node"]
    new_ref_apis = set(api_tables["new_ref_apis"])
    body_text = get_node_text(body, source_bytes)

    all_calls = find_calls_in_scope(body, source_bytes)
    all_calls.sort(key=lambda c: c["start_byte"])

    for call in all_calls:
        if call["function_name"] not in new_ref_apis:
            continue

        var = find_assigned_variable(call["node"], source_bytes)
        if not var:
            continue

        # Check if the variable is NULL-checked before next significant use.
        # Look for if (var == NULL), if (!var), if (var) in the body text
        # after the assignment.
        after_text = body_text[call["node"].end_byte - body.start_byte :]
        has_null_check = bool(
            re.search(
                r"\b(?:if\s*\(\s*" + re.escape(var) + r"\s*==\s*NULL|"
                r"if\s*\(\s*!\s*" + re.escape(var) + r"\b|"
                r"if\s*\(\s*" + re.escape(var) + r"\s*(?:!=\s*NULL|==\s*NULL))",
                after_text,
            )
        )

        if not has_null_check:
            # Check if it's used as a direct return (return func()) -- that's fine.
            parent = call["node"].parent
            if parent and parent.type == "return_statement":
                continue
            # Also check if it's inside a conditional already.
            gparent = parent.parent if parent else None
            if gparent and gparent.type in ("if_statement", "conditional_expression"):
                continue

            findings.append(
                {
                    "type": "missing_null_check",
                    "file": "",
                    "function": func["name"],
                    "line": call["start_line"],
                    "confidence": "medium",
                    "detail": (
                        f"Return value of {call['function_name']}() "
                        f"assigned to '{var}' without NULL check"
                    ),
                    "api_call": call["function_name"],
                    "variable": var,
                }
            )

    return findings


def _is_negated(call_node, source_bytes: bytes) -> bool:
    """Check if a call is the operand of a logical `!`."""
    prefix = source_bytes[max(0, call_node.start_byte - 32) : call_node.start_byte]
    return bool(re.search(rb"!\s*\(*\s*$", prefix))


def _failure_test_proves_exception(
    name: str,
    null_test: bool,
    negative_test: bool,
    new_ref_apis: set[str],
    no_proof: set[str],
) -> bool:
    """Check if testing the failure of API `name` implies a pending exception.

    `null_test` is a NULL / `!x` test and `negative_test` is a `< 0` / `== -1`
    test. A PyArg_Parse* call fails with exception set and returns 0, so a `!`
    test proves it. Other Py* APIs set an exception on failure unless they are
    in `no_proof`: APIs that cannot raise, borrowed-reference getters and
    macros, and APIs that can fail silently.
    """
    if name in PYARG_PARSE_APIS:
        return null_test
    if name in no_proof:
        return False
    if not (name in new_ref_apis or re.fullmatch(r"_?Py\w*", name)):
        return False
    if negative_test:
        return True
    if name in _NEGATIVE_ONLY_ERROR_APIS:
        return False
    return null_test


def _condition_proves_exception(
    cond,
    all_calls: list[dict],
    new_ref_apis: set[str],
    no_proof: set[str],
    source_bytes: bytes,
    ret_byte: int,
) -> bool:
    """Check if an if-condition shows that an exception is set when it is true."""
    cond_text = get_node_text(cond, source_bytes)
    null_test = bool(_NULL_ERROR_TEST.search(cond_text))
    negative_test = bool(_NEGATIVE_ERROR_TEST.search(cond_text))

    # A call made directly in the condition: `if (!PyArg_ParseTuple(...))`,
    # `if (PyList_Append(...) < 0)`, `if (PyErr_Occurred())`.
    for call in find_calls_in_scope(cond, source_bytes):
        name = call["function_name"]
        if name in _EXCEPTION_PROBE_APIS:
            if not _is_negated(call["node"], source_bytes):
                return True
            continue
        if _failure_test_proves_exception(
            name, null_test, negative_test, new_ref_apis, no_proof
        ):
            return True

    if not (null_test or negative_test):
        return False

    # A variable in the condition, judged by the last call assigned to it
    # before the return.
    last_assigned: dict[str, str] = {}
    for ac in all_calls:
        if ac["start_byte"] >= ret_byte:
            break
        var = find_assigned_variable(ac["node"], source_bytes)
        if var:
            last_assigned[var] = ac["function_name"]
    return any(
        re.search(r"\b" + re.escape(var) + r"\b", cond_text)
        and _failure_test_proves_exception(
            name, null_test, negative_test, new_ref_apis, no_proof
        )
        for var, name in last_assigned.items()
    )


def _is_guarded_by_exception_setting_api(
    ret_node,
    body,
    all_calls: list[dict],
    new_ref_apis: set[str],
    no_proof: set[str],
    source_bytes: bytes,
    ret_byte: int,
) -> bool:
    """Check if a return is inside an error check that implies an exception.

    Looks at the nearest enclosing if-statement. Its condition must test the
    failure of an API that sets an exception, either as a call in the
    condition or through a variable assigned from such a call.
    """
    parent = ret_node.parent
    while parent and parent != body:
        if parent.type == "if_statement":
            cond = parent.child_by_field_name("condition")
            if cond:
                return _condition_proves_exception(
                    cond,
                    all_calls,
                    new_ref_apis,
                    no_proof,
                    source_bytes,
                    ret_byte,
                )
            break
        parent = parent.parent
    return False


def _check_return_without_exception(func, source_bytes, api_tables):
    """Find error returns (NULL/-1) without a preceding PyErr_Set* call."""
    findings = []
    body = func["body_node"]
    new_ref_apis = set(api_tables["new_ref_apis"])
    no_proof = (
        _apis_that_cannot_clobber(api_tables)
        | set(api_tables["borrowed_ref_apis"])
        | _FAILS_WITHOUT_EXCEPTION
        | _CANNOT_FAIL_APIS
    )

    returns_pyobject = "PyObject" in func["return_type"]
    returns_int = func["return_type"].strip() in ("int", "static int")

    if not (returns_pyobject or returns_int):
        return findings

    returns = find_return_statements(body, source_bytes)
    pyerr_calls = find_calls_in_scope(body, source_bytes, api_names=_PYERR_SET_APIS)
    all_calls = find_calls_in_scope(body, source_bytes)

    error_value = "NULL" if returns_pyobject else "-1"

    for ret in returns:
        if ret["value_text"] != error_value:
            continue

        ret_byte = ret["node"].start_byte

        # Check if there's a PyErr_* call before this return.
        has_err_set = any(ec["start_byte"] < ret_byte for ec in pyerr_calls)
        if has_err_set:
            continue

        if _is_guarded_by_exception_setting_api(
            ret["node"], body, all_calls, new_ref_apis, no_proof, source_bytes, ret_byte
        ):
            continue

        findings.append(
            {
                "type": "return_without_exception",
                "file": "",
                "function": func["name"],
                "line": ret["start_line"],
                "confidence": "medium",
                "detail": (
                    f"Returns {error_value} at line {ret['start_line']} "
                    f"without a preceding PyErr_Set* call"
                ),
            }
        )

    return findings


def _check_exception_clobbering(func, source_bytes, api_tables):
    """Find places where a pending exception may be clobbered."""
    findings = []
    body = func["body_node"]

    # APIs that cannot raise exceptions cannot clobber a pending exception.
    # See data/api_tables.json 'no_exception_apis' (broader set including
    # refcount macros, type-check macros, exception inspection) and
    # 'non_erroring_int_apis' (int-returning non-erroring functions with
    # detailed metadata). Both are consulted here.
    cannot_clobber = _apis_that_cannot_clobber(api_tables)

    # Look for if-blocks that check for NULL (error detection),
    # then call non-cleanup Python APIs before returning.
    for if_node in walk_descendants(body, "if_statement"):
        cond = if_node.child_by_field_name("condition")
        if not cond:
            continue
        cond_text = get_node_text(cond, source_bytes)

        # Check if condition tests for error (== NULL, < 0).
        is_error_check = bool(re.search(r"==\s*NULL|<\s*0|!\s*\w", cond_text))
        if not is_error_check:
            continue

        # Get the consequence block.
        consequence = if_node.child_by_field_name("consequence")
        if not consequence:
            continue

        # Check for non-cleanup API calls in the error block.
        calls_in_block = find_calls_in_scope(consequence, source_bytes)
        for call in calls_in_block:
            fn = call["function_name"]
            if fn in _CLEANUP_APIS or fn in _PYERR_SET_APIS:
                continue
            if fn in cannot_clobber:
                # Documented non-raising APIs (refcount macros, type-check
                # macros, exception inspection, non-erroring int APIs) cannot
                # clobber the pending exception.
                continue
            if fn.startswith("Py") or fn.startswith("_Py"):
                # Non-cleanup, non-error-setting Python API in error path.
                findings.append(
                    {
                        "type": "exception_clobbering",
                        "file": "",
                        "function": func["name"],
                        "line": call["start_line"],
                        "confidence": "medium",
                        "detail": (
                            f"Call to {fn}() in error handling block "
                            f"(line {if_node.start_point[0] + 1}) could "
                            f"clobber the pending exception"
                        ),
                        "api_call": fn,
                        "error_check_line": if_node.start_point[0] + 1,
                    }
                )

    return findings


def _apis_that_cannot_clobber(api_tables: dict) -> set[str]:
    """Extract the full set of APIs that cannot clobber a pending exception.

    Merges two sources from api_tables:
    - 'no_exception_apis': category-grouped lists (refcount_macros,
      type_access_macros, type_check_macros, exception_inspection).
    - 'non_erroring_int_apis': detailed-metadata dict of int-returning APIs
      documented not to raise.

    Returns a set for O(1) membership checks. Entries whose key starts with
    '_' (like '_comment' / '_notes') are skipped.
    """
    names: set[str] = set()

    # Broader no-exception list: category groups of API names.
    for category, entries in api_tables.get("no_exception_apis", {}).items():
        if category.startswith("_"):
            continue
        if isinstance(entries, list):
            names.update(entries)
        elif isinstance(entries, dict):
            names.update(k for k in entries if not k.startswith("_"))

    # Narrower int-returning list: dict of name → metadata.
    names.update(
        k for k in api_tables.get("non_erroring_int_apis", {}) if not k.startswith("_")
    )

    return names


# Backward-compatibility alias for the original narrow helper. Kept because
# external callers or tests may import it by name.
def _non_erroring_int_apis(api_tables: dict) -> set[str]:
    """Return only the int-returning non-erroring APIs (narrow subset).

    Prefer `_apis_that_cannot_clobber` for the broader filter used by
    `_check_exception_clobbering`. This narrower view exists for callers
    that specifically need the int-returning subset.
    """
    entries = api_tables.get("non_erroring_int_apis", {})
    return {name for name in entries if not name.startswith("_")}


def _outer_through_parens(node):
    """Walk up past parenthesized_expression wrappers.

    Returns (outer, parent): `outer` is the call node or its outermost
    parenthesized wrapper; `parent` is that node's parent (or None).
    """
    cur = node
    while cur.parent is not None and cur.parent.type == "parenthesized_expression":
        cur = cur.parent
    return cur, cur.parent


def _operator_text(node, source_bytes) -> str:
    """Return the operator token text of a binary/unary expression, or ''."""
    op = node.child_by_field_name("operator")
    return get_node_text(op, source_bytes) if op is not None else ""


def _var_error_checked_after(var: str, after_text: str) -> bool:
    """True if `var` is compared against the -1 error sentinel in `after_text`."""
    return bool(
        re.search(
            r"\b" + re.escape(var) + r"\s*(?:<\s*0|==\s*-\s*1|!=\s*-\s*1|>=\s*0|>\s*0)"
            r"|(?:<\s*0|==\s*-\s*1|>=\s*0)\s*[^;]*\b" + re.escape(var) + r"\b",
            after_text,
        )
    )


def _check_tristate_bool_confusion(func, source_bytes, api_tables):
    """Find tri-state int APIs (-1 on error) used as booleans without a < 0 check.

    APIs like PyObject_IsTrue return -1 on error and 0/1 otherwise. Using the
    result directly in a boolean context (&&/||, a ! negation, an if/while/
    ternary condition) -- or storing it without a `< 0` check -- silently
    misreads the error (C treats -1 as true) and can return a result with a
    pending exception (SystemError) or corrupt state.

    Safe uses (no finding): the result is compared (`< 0`, `== -1`, `>= 0`, ...),
    returned to the caller (error propagated), or assigned to a variable that is
    later error-checked.
    """
    findings = []
    body = func["body_node"]
    body_text = get_node_text(body, source_bytes)
    calls = find_calls_in_scope(body, source_bytes, api_names=_TRISTATE_INT_APIS)

    for call in calls:
        node = call["node"]
        fn = call["function_name"]
        _outer, parent = _outer_through_parens(node)
        if parent is None:
            continue

        # SAFE: compared against a sentinel, or returned (propagated to caller).
        if parent.type == "binary_expression":
            if _operator_text(parent, source_bytes) in _COMPARISON_OPERATORS:
                continue
        if parent.type == "return_statement":
            continue

        # Inline boolean use without a comparison: classify the context first, so
        # `x = a && Call()` reads as a logical-&& use rather than an assignment.
        # &&/||/! are unambiguously wrong (high); a bare condition truthiness is
        # slightly less certain (the value may be known non-erroring in context).
        context = None
        confidence = "medium"
        if parent.type == "binary_expression":
            op = _operator_text(parent, source_bytes)
            if op in ("&&", "||"):
                context, confidence = f"a logical '{op}' expression", "high"
        elif parent.type == "unary_expression":
            if _operator_text(parent, source_bytes) == "!":
                context, confidence = "a '!' negation", "high"
        elif parent.type in ("if_statement", "while_statement", "do_statement"):
            # `parent` is the enclosing statement; the call is its condition.
            context = f"an '{parent.type.split('_')[0]}' condition"
        elif parent.type == "conditional_expression":
            cond = parent.child_by_field_name("condition")
            if cond is not None and cond.start_byte <= node.start_byte <= cond.end_byte:
                context = "a ternary condition"

        if context:
            findings.append(
                {
                    "type": "tristate_bool_confusion",
                    "file": "",
                    "function": func["name"],
                    "line": call["start_line"],
                    "confidence": confidence,
                    "detail": (
                        f"{fn}() returns -1 on error, used directly in {context} "
                        f"without a '< 0' check (C treats -1 as true)"
                    ),
                    "api_call": fn,
                }
            )
            continue

        # Otherwise: assigned to a variable that is never error-checked.
        var = find_assigned_variable(node, source_bytes)
        if var:
            after = body_text[node.end_byte - body.start_byte :]
            if _var_error_checked_after(var, after):
                continue
            findings.append(
                {
                    "type": "tristate_bool_confusion",
                    "file": "",
                    "function": func["name"],
                    "line": call["start_line"],
                    "confidence": "medium",
                    "detail": (
                        f"{fn}() returns -1 on error, but its result is assigned "
                        f"to '{var}' and used without a '< 0' check (C treats -1 "
                        f"as true)"
                    ),
                    "api_call": fn,
                    "variable": var,
                }
            )

    return findings


def _check_unchecked_pyarg_parse(func, source_bytes, api_tables):
    """Find unchecked PyArg_ParseTuple calls."""
    findings = []
    body = func["body_node"]

    parse_calls = find_calls_in_scope(body, source_bytes, api_names=PYARG_PARSE_APIS)
    for call in parse_calls:
        # Check if the call's return value is tested.
        # Common patterns: if (!PyArg_Parse...) or result = PyArg_Parse...
        # If the call is inside an if-condition or negation, it's checked.
        checked = False
        node = call["node"].parent
        while node and node != body:
            if node.type in (
                "if_statement",
                "parenthesized_expression",
                "unary_expression",
                "binary_expression",
            ):
                checked = True
                break
            if node.type in ("expression_statement",):
                # Bare call -- not checked.
                break
            node = node.parent

        if not checked:
            findings.append(
                {
                    "type": "unchecked_pyarg_parse",
                    "file": "",
                    "function": func["name"],
                    "line": call["start_line"],
                    "confidence": "high",
                    "detail": (f"{call['function_name']}() return value not checked"),
                    "api_call": call["function_name"],
                }
            )

    return findings


def analyze(target: str, *, max_files: int = 0) -> dict:
    """Scan C files for error handling bugs."""
    scan = ScanRun(target, max_files=max_files)

    api_tables = load_api_tables()
    findings = []

    for source in scan.source_files():
        source_bytes, tree = source.source_bytes, source.tree
        functions, rel = source.functions, source.rel
        if not functions:
            continue

        scan.mark_analyzed(source)

        # A tp_iternext function returns NULL without an exception to end the
        # iteration, so a bare `return NULL` there is not an error.
        iternext_funcs = find_iternext_functions(tree, source_bytes, functions)

        for func in functions:
            for checker in (
                _check_missing_null_check,
                _check_return_without_exception,
                _check_exception_clobbering,
                _check_unchecked_pyarg_parse,
                _check_tristate_bool_confusion,
            ):
                if (
                    checker is _check_return_without_exception
                    and func["name"] in iternext_funcs
                ):
                    continue
                for f in checker(func, source_bytes, api_tables):
                    f["file"] = rel
                    if is_suppressed_by_comment(source_bytes, tree, f.get("line", 0)):
                        f["suppressed"] = True
                    findings.append(f)

    return scan.result(findings)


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
