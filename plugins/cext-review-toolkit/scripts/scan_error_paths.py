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
    get_declarator_name,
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

# Old-style APIs that return -1 on error, where -1 (or another negative number)
# can also be a real result. Only a PyErr_Occurred() test tells the two apart,
# so `< 0` or `== -1` on their result does not show that an exception is set.
_AMBIGUOUS_ERROR_VALUE_APIS = {
    "PyLong_AsLong",
    "PyLong_AsLongLong",
    "PyLong_AsLongAndOverflow",
    "PyLong_AsLongLongAndOverflow",
    "PyLong_AsSsize_t",
    "PyLong_AsSize_t",
    "PyLong_AsInt",
    "PyLong_AsUnsignedLong",
    "PyLong_AsUnsignedLongLong",
    "PyLong_AsUnsignedLongMask",
    "PyLong_AsUnsignedLongLongMask",
    "PyLong_AsDouble",
    "PyLong_AsVoidPtr",
    "PyFloat_AsDouble",
    "PyNumber_AsSsize_t",
    "PyComplex_RealAsDouble",
    "PyComplex_ImagAsDouble",
}

# Predicates, macros and accessors that never set an exception, whatever the
# value they return is tested against.
_NEVER_RAISES_NAME = re.compile(
    r"_?Py\w*_GET_\w+"
    r"|_?Py\w*_Check(?:Exact)?"
    r"|_?Py\w*_IsSubtype"
    r"|Py_(?:SIZE|TYPE|REFCNT|IS_TYPE|Is\w*)"
    r"|PyObject_(?:TypeCheck|HasAttr|HasAttrString)"
)

# int-returning mutators: 0 means success, so `!f(...)` is the good path.
_STATUS_VERB_SUFFIX = re.compile(
    r"PyModule_Add\w*|PySet_Add|PyType_Ready"
    r"|\w+_(?:Append|Insert|Sort|Reverse|Extend|Merge|Update|Resize"
    r"|SetItem(?:String)?|SetAttr(?:String)?|DelItem(?:String)?|DelAttr(?:String)?"
    r"|SetSlice|DelSlice)"
)

# More int-returning APIs for which `f(...) != 0` means failure: they return 0
# on success, and nonzero with an exception set on failure. The list is
# explicit on purpose, because a name does not say what a function returns
# (PySignal_SetWakeupFd returns the previous file descriptor, and a local
# Set* helper may return a pointer). Unknown names are not accepted.
_NONZERO_ERROR_APIS = frozenset(
    {
        "PyCapsule_SetContext",
        "PyCapsule_SetDestructor",
        "PyCapsule_SetName",
        "PyCapsule_SetPointer",
        "PyDict_MergeFromSeq2",
        "PyModule_SetDocString",
        "PySys_SetObject",
        "PyUnicodeDecodeError_SetEnd",
        "PyUnicodeDecodeError_SetReason",
        "PyUnicodeDecodeError_SetStart",
        "PyUnicodeEncodeError_SetEnd",
        "PyUnicodeEncodeError_SetReason",
        "PyUnicodeEncodeError_SetStart",
        "PyUnicodeTranslateError_SetEnd",
        "PyUnicodeTranslateError_SetReason",
        "PyUnicodeTranslateError_SetStart",
    }
)
_NONZERO_ERROR_PATTERN = re.compile(r"PyUnicodeWriter_(?:Write|Format)\w*")

# Calls that drop the pending exception, so an earlier proof no longer holds.
_EXCEPTION_CLEARING_APIS = {
    "PyErr_Clear",
    "PyErr_Fetch",
    "PyErr_GetRaisedException",
    "PyErr_Print",
    "PyErr_PrintEx",
    "PyErr_WriteUnraisable",
}

# Calls that put a held exception back, undoing an earlier Fetch or
# GetRaisedException (the usual cleanup pattern).
_EXCEPTION_RESTORING_APIS = {"PyErr_Restore", "PyErr_SetRaisedException"}

_LOOP_NODES = ("for_statement", "while_statement", "do_statement")

_COMPARISON_OPS = {"==", "!=", "<", ">", "<=", ">="}
_FLIPPED_OPS = {"<": ">", ">": "<", "<=": ">=", ">=": "<=", "==": "==", "!=": "!="}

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

        var = _initializer_target(call["node"], source_bytes)
        if var is None:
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


def _inside_call_arguments(node) -> bool:
    """Check if a call is nested in another call's argument list."""
    parent = node.parent
    while parent and parent.type not in (
        "expression_statement",
        "declaration",
        "compound_statement",
        "if_statement",
    ):
        if parent.type == "argument_list":
            return True
        parent = parent.parent
    return False


def _initializer_target(call_node, source_bytes: bytes) -> str | None:
    """Name of the member or element a call initializes, e.g. `state.set`.

    Covers `T v = { .set = f() }` and `PyObject *args[] = { NULL, f() }`, so a
    later `v.set == NULL` or `args[1] == NULL` is tied to `f`. Returns None for
    a call that is not directly an initializer value.
    """
    node = call_node
    parent = node.parent
    while parent is not None and parent.type == "cast_expression":
        node, parent = parent, parent.parent
    if parent is None:
        return None
    if parent.type == "initializer_pair":
        designators = "".join(
            get_node_text(c, source_bytes)
            for c in parent.children
            if c.type in ("field_designator", "subscript_designator")
        )
        suffix = designators
        listing = parent.parent
    elif parent.type == "initializer_list":
        elements = [c for c in parent.named_children if c.type != "comment"]
        if any(c.type == "initializer_pair" for c in elements):
            return None
        suffix = f"[{[c.id for c in elements].index(node.id)}]"
        listing = parent
    else:
        return None
    declarator = listing.parent if listing is not None else None
    if declarator is None or declarator.type != "init_declarator":
        return None
    decl = declarator.child_by_field_name("declarator")
    name = get_declarator_name(decl, source_bytes) if decl is not None else None
    return f"{name}{suffix}" if name else None


def _last_assigned_calls(all_calls, source_bytes: bytes, ret_byte: int):
    """Map each variable to the API of the last outermost call assigned to it.

    Calls nested in another call's arguments are skipped: in
    `list = PyList_New(Py_SIZE(seq))` the value of `list` comes from
    PyList_New, not from Py_SIZE.
    """
    last: dict[str, str] = {}
    for call in all_calls:
        if call["start_byte"] >= ret_byte:
            break
        if _inside_call_arguments(call["node"]):
            continue
        var = _initializer_target(call["node"], source_bytes)
        if var is None:
            var = find_assigned_variable(call["node"], source_bytes)
        if var:
            last[var.replace(" ", "")] = call["function_name"]
    return last


_BUILTIN_EXPECT_NAME = re.compile(r"__builtin_expect")
_BRANCH_HINT_NAME = re.compile(r"(?:\w+_)?(?:un)?likely", re.IGNORECASE)


class _ExceptionProof:
    """Decide whether an if-condition implies a pending exception.

    The condition is read as a boolean expression and each test is applied to
    the operand it is written on, so `n < 0` is judged by the API that
    assigned `n` and not by some other call elsewhere in the condition.
    """

    def __init__(self, new_ref_apis, no_proof, last_assigned, source_bytes):
        self.new_ref_apis = new_ref_apis
        self.no_proof = no_proof
        self.last_assigned = last_assigned
        self.source = source_bytes

    def _text(self, node) -> str:
        return get_node_text(node, self.source).replace(" ", "")

    def _strip(self, node):
        """Look through parentheses and branch-hint macros around a test."""
        while True:
            if node.type == "parenthesized_expression" and node.named_child_count == 1:
                node = node.named_children[0]
                continue
            inner = self._hint_argument(node)
            if inner is None:
                return node
            node = inner

    def _hint_argument(self, node):
        """The tested expression of `UNLIKELY(x)` / `__builtin_expect(x, 0)`."""
        if node.type != "call_expression":
            return None
        func = node.child_by_field_name("function")
        args = node.child_by_field_name("arguments")
        if func is None or args is None or func.type != "identifier":
            return None
        name = get_node_text(func, self.source)
        if _BUILTIN_EXPECT_NAME.fullmatch(name):
            wanted = 2
        elif _BRANCH_HINT_NAME.fullmatch(name):
            wanted = 1
        else:
            return None
        if args.named_child_count != wanted:
            return None
        return args.named_children[0]

    def _operand_api(self, node) -> str | None:
        """API behind an operand: a call, or a variable assigned from one."""
        while True:
            node = self._strip(node)
            if node.type == "cast_expression":
                node = node.child_by_field_name("value")
            elif node.type == "assignment_expression":
                node = node.child_by_field_name("right")
            else:
                break
            if node is None:
                return None
        if node.type == "call_expression":
            func = node.child_by_field_name("function")
            if func is not None and func.type == "identifier":
                return get_node_text(func, self.source)
            return None
        if node.type in ("identifier", "field_expression", "subscript_expression"):
            return self.last_assigned.get(self._text(node))
        return None

    def _is_py_api(self, api: str) -> bool:
        if api in self.no_proof or _NEVER_RAISES_NAME.fullmatch(api):
            return False
        return api in self.new_ref_apis or bool(re.fullmatch(r"_?Py\w*", api))

    def _null_means_exception(self, api: str) -> bool:
        """A NULL result, or a zero result for `!`, comes with an exception."""
        if api in PYARG_PARSE_APIS:
            return True
        if api in _NEGATIVE_ONLY_ERROR_APIS or api in _TRISTATE_INT_APIS:
            return False
        if api in _AMBIGUOUS_ERROR_VALUE_APIS:
            return False
        if _nonzero_means_error(api):
            # Zero is success for these, so a zero result proves nothing.
            return False
        return self._is_py_api(api)

    def _negative_means_exception(self, api: str) -> bool:
        """A negative result (`< 0`, `== -1`) comes with an exception."""
        if api in PYARG_PARSE_APIS or api in _AMBIGUOUS_ERROR_VALUE_APIS:
            return False
        return self._is_py_api(api)

    def implies(self, node, truth: bool) -> bool:
        """Does `node` evaluating to `truth` imply that an exception is set?"""
        node = self._strip(node)
        if node.type == "unary_expression":
            op = node.child_by_field_name("operator")
            arg = node.child_by_field_name("argument")
            if op is not None and get_node_text(op, self.source) == "!" and arg:
                return self.implies(arg, not truth)
            return False
        if node.type == "binary_expression":
            return self._binary(node, truth)
        api = self._operand_api(node)
        if api is None:
            return False
        if api in _EXCEPTION_PROBE_APIS:
            return truth
        if truth:
            return False
        # `!x` on a call or on a variable assigned from one.
        return self._null_means_exception(api)

    def _binary(self, node, truth: bool) -> bool:
        op_node = node.child_by_field_name("operator")
        left = node.child_by_field_name("left")
        right = node.child_by_field_name("right")
        if op_node is None or left is None or right is None:
            return False
        op = get_node_text(op_node, self.source)
        if op == "&&":
            parts = [self.implies(left, truth), self.implies(right, truth)]
            return any(parts) if truth else all(parts)
        if op == "||":
            parts = [self.implies(left, truth), self.implies(right, truth)]
            return all(parts) if truth else any(parts)
        if op in _COMPARISON_OPS:
            return self._comparison(left, op, right, truth)
        return False

    def _comparison(self, left, op: str, right, truth: bool) -> bool:
        constants = ("NULL", "0", "-1")
        left_text, right_text = self._text(left), self._text(right)
        if left_text in constants and right_text not in constants:
            left, right = right, left
            left_text, right_text = right_text, left_text
            op = _FLIPPED_OPS[op]
        if right_text not in constants:
            return False
        api = self._operand_api(left)
        if api is None:
            return False

        if op in ("==", "!="):
            equal = (op == "==") == truth
            if api in _EXCEPTION_PROBE_APIS:
                # PyErr_Occurred() != NULL means an exception is set.
                return right_text in ("NULL", "0") and not equal
            if not equal:
                # `PyList_Append(...) != 0`: a mutator that returns 0 on
                # success has failed.
                return right_text == "0" and _nonzero_means_error(api)
            if right_text in ("NULL", "0"):
                return self._null_means_exception(api)
            return self._negative_means_exception(api)

        # Ordering tests: only `< 0` and `<= -1` (or their negations) are
        # error tests.
        if (op, right_text) in (("<", "0"), ("<=", "-1")):
            holds = truth
        elif (op, right_text) in ((">=", "0"), (">", "-1")):
            holds = not truth
        else:
            return False
        return holds and self._negative_means_exception(api)


def _nonzero_means_error(api: str) -> bool:
    """Check if `api(...) != 0` is a failure test for this API."""
    return (
        bool(_STATUS_VERB_SUFFIX.fullmatch(api))
        or api in _NONZERO_ERROR_APIS
        or bool(_NONZERO_ERROR_PATTERN.fullmatch(api))
    )


_SEQUENCE_NODES = (
    "compound_statement",
    "else_clause",
    "labeled_statement",
    "case_statement",
)


def _apply_calls(node, source_bytes: bytes, states: frozenset) -> frozenset:
    """Update the possible exception states for the calls inside ``node``.

    A state is True when the exception may have been cleared. Calls are taken
    in source order: a clearing call leaves it cleared, a restoring call puts
    it back.
    """
    if not states:
        return states
    calls = find_calls_in_scope(
        node,
        source_bytes,
        api_names=_EXCEPTION_CLEARING_APIS | _EXCEPTION_RESTORING_APIS,
    )
    for call in sorted(calls, key=lambda c: c["start_byte"]):
        states = frozenset({call["function_name"] in _EXCEPTION_CLEARING_APIS})
    return states



class _Flow:
    """Where break and continue send the exception states."""

    def __init__(self, enclosing=None, is_loop=False):
        self.breaks = frozenset()
        self.continues = frozenset()
        self.loop = self if is_loop else (enclosing.loop if enclosing else None)


def _flow_for_node(node):
    """Find the nearest breakable construct enclosing ``node``.

    A break belongs to the nearest loop or switch. A continue belongs to
    the nearest enclosing loop, even when a switch is nested inside it.
    """
    ancestor = node.parent
    nearest_loop = None
    nearest_breakable = None

    while ancestor is not None:
        if ancestor.type in _LOOP_NODES and nearest_loop is None:
            nearest_loop = ancestor

        if (
            nearest_breakable is None
            and (
                ancestor.type in _LOOP_NODES
                or ancestor.type == "switch_statement"
            )
        ):
            nearest_breakable = ancestor

        ancestor = ancestor.parent

    loop_flow = _Flow(is_loop=True) if nearest_loop is not None else None

    if nearest_breakable is not None and nearest_breakable.type == "switch_statement":
        return _Flow(loop_flow)

    return loop_flow


def _states_after(
    node, source_bytes: bytes, states: frozenset, target, flow=None
) -> frozenset:
    """Possible exception states (True = may be cleared) after running ``node``.

    Branches of an if are alternatives, so their results are joined and not
    run one after the other. A loop body may run any number of times. A branch
    that ends in a return, break or continue does not continue, so it adds no
    state to what follows it (a return adds none at all, except ``target``, the
    return being checked, which may sit inside a loop on the way).
    """
    if not states:
        return states

    kind = node.type

    if kind == "if_statement":
        cond = node.child_by_field_name("condition")
        if cond is not None:
            states = _apply_calls(cond, source_bytes, states)

        taken = node.child_by_field_name("consequence")
        other = node.child_by_field_name("alternative")

        result = states
        if taken is not None:
            result = _states_after(taken, source_bytes, states, target, flow)

        if other is not None:
            result |= _states_after(other, source_bytes, states, target, flow)
        else:
            result |= states

        return result

    if kind in _LOOP_NODES:
        loop = _Flow(flow, is_loop=True)

        once = _in_order(node, source_bytes, states, target, loop)
        again = states | once | loop.continues
        twice = _in_order(node, source_bytes, again, target, loop)

        # The loop may not run, may end after a pass, or may be left by a break.
        return states | once | twice | loop.continues | loop.breaks

    if kind == "switch_statement":
        cond = node.child_by_field_name("condition")
        if cond is not None:
            states = _apply_calls(cond, source_bytes, states)

        body = node.child_by_field_name("body")
        if body is None:
            return states

        fall, left = _run_switch_body(
            body, source_bytes, states, target, flow
        )

        has_default = any(
            case.type == "case_statement"
            and any(child.type == "default" for child in case.children)
            for case in body.named_children
        )

        # Without a default, no case may match. With a default,
        # execution must enter a case, so only fallthrough and
        # switch-break states can reach the code after the switch.
        unmatched = frozenset() if has_default else states

        return unmatched | fall | left

    if kind in _SEQUENCE_NODES:
        return _in_order(node, source_bytes, states, target, flow)

    states = _apply_calls(node, source_bytes, states)

    if kind == "return_statement" and node.id != target.id:
        return frozenset()

    if kind == "break_statement" and flow is not None:
        flow.breaks |= states
        return frozenset()

    if kind == "continue_statement" and flow is not None and flow.loop is not None:
        flow.loop.continues |= states
        return frozenset()

    return states


def _in_order(
    node, source_bytes: bytes, states: frozenset, target, flow=None
) -> frozenset:
    for child in node.named_children:
        states = _states_after(child, source_bytes, states, target, flow)
    return states


def _run_switch_body(
    body, source_bytes: bytes, entry: frozenset, target, flow=None, stop=None
):
    """Walk the cases of a switch body.

    A case label can be reached by jumping to it from the switch (``entry``)
    or by falling through from the case above it. A break ends the path inside
    the switch and hands its states to the code after it.

    Returns ``(fall, left)``: the states falling out of the last case and the
    states of every break. With ``stop`` (a case on the way to the return being
    checked), returns the states entering that case.
    """
    inner = _Flow(flow)
    fall = frozenset()

    for case in body.named_children:
        if case.type == "case_statement":
            states = entry | fall
        else:
            states = fall

        if stop is not None and case.id == stop.id:
            return states, None

        fall = _in_order(case, source_bytes, states, target, inner)

    return fall, inner.breaks



def _clears_exception_between(chain, source_bytes: bytes) -> bool:
    """Check if code on the way from a proving branch to a return may clear it.

    ``chain`` runs from the node just inside the proving branch down to the
    return. Only code that runs before the return counts: statements earlier in
    each block on the way, the conditions of the ifs and switches on the way,
    and the whole of any loop on the way.

    The other branch of an if is an alternative to the one taken. Other switch
    cases do not count, except a case above that falls through into this one.
    If one path through earlier code clears the exception and another restores
    it, the clear still counts.
    """
    target = chain[-1]
    states = frozenset({False})

    for i, node in enumerate(chain):
        child = chain[i + 1] if i + 1 < len(chain) else None
        parent = node.parent

        if node.type == "compound_statement" and child is not None:
            flow = _flow_for_node(node)

            if parent is not None and parent.type == "switch_statement":
                states, _ = _run_switch_body(
                    node,
                    source_bytes,
                    states,
                    target,
                    flow,
                    stop=child,
                )
            else:
                for sibling in node.named_children:
                    if sibling.id == child.id:
                        break

                    states = _states_after(
                        sibling, source_bytes, states, target, flow
                    )

        elif node.type == "case_statement" and child is not None:
            flow = _flow_for_node(node)

            for sibling in node.named_children:
                if sibling.id == child.id:
                    break

                states = _states_after(
                    sibling, source_bytes, states, target, flow
                )

        elif node.type in ("if_statement", "switch_statement"):
            cond = node.child_by_field_name("condition")
            if cond is not None:
                states = _apply_calls(cond, source_bytes, states)

        elif node.type in _LOOP_NODES:
            states = _states_after(node, source_bytes, states, target)

        if not states:
            return False

    return True in states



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

    Looks at the enclosing if-statements, innermost first. The condition of one,
    read for the branch the return is in, must test the failure of an API that
    sets an exception, either as a call in the condition or through a variable
    assigned from such a call. For an if further out, the exception must also
    not be cleared (PyErr_Clear and the like) on the way to the return.
    """
    proof = _ExceptionProof(
        new_ref_apis,
        no_proof,
        _last_assigned_calls(all_calls, source_bytes, ret_byte),
        source_bytes,
    )
    chain = [ret_node]
    node = ret_node
    parent = ret_node.parent
    nearest = True
    while parent and parent != body:
        if parent.type == "if_statement":
            cond = parent.child_by_field_name("condition")
            alternative = parent.child_by_field_name("alternative")
            in_else = alternative is not None and node.id == alternative.id
            if cond is not None and proof.implies(cond, not in_else):
                has_switch = any(
                    ancestor.type == "switch_statement"
                    for ancestor in chain
                )

                if not nearest or has_switch:
                    cleared = _clears_exception_between(
                        list(reversed(chain)), source_bytes
                    )
                else:
                    cleared = False

                if not cleared:
                    return True
            nearest = False
        chain.append(parent)
        node = parent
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
