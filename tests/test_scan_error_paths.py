"""Tests for scan_error_paths.py — error handling analysis."""

import unittest
from helpers import import_script, TempExtension, MINIMAL_EXTENSION, EXTENSION_WITH_BUGS

error_paths = import_script("scan_error_paths")


MISSING_NULL_CHECK_CODE = """\
#include <Python.h>

static PyObject *
no_check(PyObject *self, PyObject *args)
{
    PyObject *obj = PyObject_GetAttrString(self, "missing");
    PyObject *result = PyObject_Str(obj);
    return result;
}
"""

UNCHECKED_PARSE = """\
#include <Python.h>

static PyObject *
bad_parse(PyObject *self, PyObject *args)
{
    int x;
    PyArg_ParseTuple(args, "i", &x);
    return PyLong_FromLong(x);
}
"""

CLEAN_ERROR_HANDLING = """\
#include <Python.h>

static PyObject *
clean_func(PyObject *self, PyObject *args)
{
    int x;
    if (!PyArg_ParseTuple(args, "i", &x))
        return NULL;
    PyObject *result = PyLong_FromLong(x);
    if (result == NULL)
        return NULL;
    return result;
}
"""

RETURN_WITHOUT_EXCEPTION = """\
#include <Python.h>

static PyObject *
no_exception(PyObject *self, PyObject *args)
{
    int x = 42;
    if (x > 100)
        return NULL;
    Py_RETURN_NONE;
}
"""

EXCEPTION_CLOBBERING = """\
#include <Python.h>

static PyObject *
clobber(PyObject *self, PyObject *args)
{
    PyObject *a = PyList_New(0);
    if (a == NULL) {
        PyObject *fallback = PyDict_New();
        return fallback;
    }
    return a;
}
"""

NON_ERRORING_IN_ERROR_BLOCK = """\
#include <Python.h>

/* PyUnicode_CompareWithASCIIString is documented as 'does not raise
 * exceptions'. Calling it inside an error-handling block cannot clobber
 * the pending exception, so this should NOT produce an
 * exception_clobbering finding. */
static PyObject *
not_clobbering(PyObject *self, PyObject *value)
{
    PyObject *a = PyList_New(0);
    if (a == NULL) {
        if (PyUnicode_CompareWithASCIIString(value, "fallback") == 0) {
            PyErr_SetString(PyExc_TypeError, "fallback rejected");
        }
        return NULL;
    }
    return a;
}
"""

NO_EXCEPTION_MACROS_IN_ERROR_BLOCK = """\
#include <Python.h>

/* Refcount macros, type-check macros, and exception inspection APIs
 * cannot raise exceptions and therefore cannot clobber a pending one.
 * None of these calls in the error block should produce
 * exception_clobbering findings. */
static PyObject *
not_clobbering_macros(PyObject *self, PyObject *value)
{
    PyObject *a = PyList_New(0);
    if (a == NULL) {
        /* Refcount macros — never raise. */
        Py_INCREF(value);
        /* Exception inspection — read-only, never raises. */
        if (PyErr_ExceptionMatches(PyExc_MemoryError)) {
            /* Type-check macros — read tp_flags, never raise. */
            if (PyCFunction_Check(value)) {
                return NULL;
            }
            /* Type access macros — read ob_type, never raise. */
            if (Py_TYPE(value) == &PyLong_Type) {
                return NULL;
            }
        }
        return NULL;
    }
    return a;
}
"""

EXCEPTION_STATE_AND_GC_IN_ERROR_BLOCK = """\
#include <Python.h>

/* PyErr_Fetch / PyErr_Restore / PyErr_Get/SetRaisedException manage the
 * pending-exception state itself — they cannot set a *new* exception
 * because by definition that's what they operate on. PyObject_GC_Track
 * and PyObject_GC_UnTrack are GC bookkeeping operations that only flip
 * a flag on the GC header; they cannot raise. None of the calls in the
 * error block below should produce exception_clobbering findings.
 *
 * Regression for the 2026-04-14 sweep: msgspec had 16 false positives
 * from PyObject_GC_Track (8), PyErr_Fetch (4), PyErr_Restore (4) before
 * the allowlist was extended. */
static PyObject *
state_and_gc(PyObject *self, PyObject *obj)
{
    PyObject *a = PyList_New(0);
    if (a == NULL) {
        /* Save and restore the pending exception. */
        PyObject *exc_type, *exc_value, *exc_tb;
        PyErr_Fetch(&exc_type, &exc_value, &exc_tb);
        /* GC tracking — pure bookkeeping, cannot raise. */
        PyObject_GC_UnTrack(obj);
        PyErr_Restore(exc_type, exc_value, exc_tb);
        return NULL;
    }
    PyObject_GC_Track(a);
    return a;
}
"""


# PyObject_IsTrue() returns -1 on error; used as an && operand, C reads -1 as
# true (coveragepy tracer.c:987 / PR #2219 issue #2 shape).
TRISTATE_LOGICAL_AND = """\
#include <Python.h>

static PyObject *
in_logical_and(PyObject *self, PyObject *flag)
{
    int result = (self != NULL) && PyObject_IsTrue(flag);
    if (result) {
        Py_RETURN_TRUE;
    }
    Py_RETURN_FALSE;
}
"""

# Result stored in an int and used as a bool with no `< 0` check (zstandard F36
# shape).
TRISTATE_ASSIGNED_UNCHECKED = """\
#include <Python.h>

static PyObject *
stored_without_check(PyObject *self, PyObject *obj)
{
    int truth = PyObject_IsTrue(obj);
    if (truth) {
        Py_RETURN_TRUE;
    }
    Py_RETURN_FALSE;
}
"""

# Used directly as an if-condition (truthiness); -1 read as true.
TRISTATE_IF_CONDITION = """\
#include <Python.h>

static PyObject *
in_if_condition(PyObject *self, PyObject *obj)
{
    if (PyObject_IsInstance(obj, (PyObject *)&PyList_Type)) {
        Py_RETURN_TRUE;
    }
    Py_RETURN_FALSE;
}
"""

# Correct: the -1 error case is checked before the result is used as a bool.
TRISTATE_SAFE_CHECKED = """\
#include <Python.h>

static PyObject *
checked(PyObject *self, PyObject *obj)
{
    int truth = PyObject_IsTrue(obj);
    if (truth < 0) {
        return NULL;
    }
    if (truth) {
        Py_RETURN_TRUE;
    }
    Py_RETURN_FALSE;
}
"""


class TestScanErrorPaths(unittest.TestCase):
    """Test error handling bug detection."""

    def test_missing_null_check(self):
        """Detect missing NULL check after API call."""
        with TempExtension({"nocheck.c": MISSING_NULL_CHECK_CODE}) as root:
            result = error_paths.analyze(str(root / "nocheck.c"))
            types = [f["type"] for f in result["findings"]]
            self.assertIn("missing_null_check", types)

    def test_unchecked_pyarg_parse(self):
        """Detect unchecked PyArg_ParseTuple."""
        with TempExtension({"parse.c": UNCHECKED_PARSE}) as root:
            result = error_paths.analyze(str(root / "parse.c"))
            types = [f["type"] for f in result["findings"]]
            self.assertIn("unchecked_pyarg_parse", types)

    def test_clean_error_handling_minimal_findings(self):
        """Clean error handling produces no major findings."""
        with TempExtension({"clean.c": CLEAN_ERROR_HANDLING}) as root:
            result = error_paths.analyze(str(root / "clean.c"))
            unchecked = [
                f for f in result["findings"] if f["type"] == "unchecked_pyarg_parse"
            ]
            self.assertEqual(len(unchecked), 0)

    def test_tristate_bool_confusion_logical_and(self):
        """PyObject_IsTrue as an && operand is flagged (high confidence)."""
        with TempExtension({"t.c": TRISTATE_LOGICAL_AND}) as root:
            result = error_paths.analyze(str(root / "t.c"))
            hits = [
                f for f in result["findings"] if f["type"] == "tristate_bool_confusion"
            ]
            self.assertEqual(len(hits), 1)
            self.assertEqual(hits[0]["confidence"], "high")
            self.assertEqual(hits[0]["api_call"], "PyObject_IsTrue")

    def test_tristate_bool_confusion_assigned_unchecked(self):
        """Result stored in an int and used as bool without `< 0` is flagged."""
        with TempExtension({"t.c": TRISTATE_ASSIGNED_UNCHECKED}) as root:
            result = error_paths.analyze(str(root / "t.c"))
            types = [f["type"] for f in result["findings"]]
            self.assertIn("tristate_bool_confusion", types)

    def test_tristate_bool_confusion_if_condition(self):
        """A tri-state API used directly as an if-condition is flagged."""
        with TempExtension({"t.c": TRISTATE_IF_CONDITION}) as root:
            result = error_paths.analyze(str(root / "t.c"))
            hits = [
                f for f in result["findings"] if f["type"] == "tristate_bool_confusion"
            ]
            self.assertEqual(len(hits), 1)
            self.assertEqual(hits[0]["api_call"], "PyObject_IsInstance")

    def test_tristate_bool_confusion_checked_is_clean(self):
        """A `< 0`-checked result produces no tristate finding (true negative)."""
        with TempExtension({"t.c": TRISTATE_SAFE_CHECKED}) as root:
            result = error_paths.analyze(str(root / "t.c"))
            hits = [
                f for f in result["findings"] if f["type"] == "tristate_bool_confusion"
            ]
            self.assertEqual(len(hits), 0)

    def test_extension_with_bugs(self):
        """EXTENSION_WITH_BUGS should trigger findings."""
        with TempExtension({"buggy.c": EXTENSION_WITH_BUGS}) as root:
            result = error_paths.analyze(str(root / "buggy.c"))
            self.assertGreaterEqual(result["functions_analyzed"], 3)
            self.assertGreaterEqual(len(result["findings"]), 1)

    def test_minimal_extension_runs(self):
        """Script runs without error on minimal extension."""
        with TempExtension({"myext.c": MINIMAL_EXTENSION}) as root:
            result = error_paths.analyze(str(root / "myext.c"))
            self.assertIn("findings", result)
            self.assertIn("summary", result)

    def test_output_has_file_field(self):
        """Each finding has a file field."""
        with TempExtension({"buggy.c": EXTENSION_WITH_BUGS}) as root:
            result = error_paths.analyze(str(root / "buggy.c"))
            for f in result["findings"]:
                self.assertIn("file", f)
                self.assertIn("line", f)
                self.assertIn("confidence", f)

    def test_return_without_exception(self):
        """Detect return NULL without setting an exception."""
        with TempExtension({"noexc.c": RETURN_WITHOUT_EXCEPTION}) as root:
            result = error_paths.analyze(str(root / "noexc.c"))
            types = [f["type"] for f in result["findings"]]
            self.assertIn("return_without_exception", types)

    def test_exception_clobbering(self):
        """Detect Python API call in error handling block."""
        with TempExtension({"clobber.c": EXCEPTION_CLOBBERING}) as root:
            result = error_paths.analyze(str(root / "clobber.c"))
            types = [f["type"] for f in result["findings"]]
            self.assertIn("exception_clobbering", types)

    def test_non_erroring_api_not_flagged_as_clobber(self):
        """Calls to documented non-erroring APIs inside an error block
        must not produce exception_clobbering findings.

        Regression test for wrapt v2 re-audit false positives #19 and #33
        (2026-04-12): PyUnicode_CompareWithASCIIString was flagged as a
        possible exception clobberer even though its CPython header
        explicitly states 'This function does not raise exceptions'.
        """
        with TempExtension({"ok.c": NON_ERRORING_IN_ERROR_BLOCK}) as root:
            result = error_paths.analyze(str(root / "ok.c"))
            clobber_findings = [
                f
                for f in result["findings"]
                if f["type"] == "exception_clobbering"
                and f.get("api_call") == "PyUnicode_CompareWithASCIIString"
            ]
            self.assertEqual(
                clobber_findings,
                [],
                "PyUnicode_CompareWithASCIIString should not be flagged as "
                "exception_clobbering; it does not raise exceptions "
                "(Include/unicodeobject.h:957).",
            )

    def test_no_exception_macros_not_flagged_as_clobber(self):
        """Refcount macros, type-check macros, and exception-inspection
        APIs called inside an error block must not produce
        exception_clobbering findings. They cannot set an exception and
        therefore cannot clobber a pending one.

        Regression for the 21 false positives observed on wrapt
        (Py_INCREF x10, PyErr_ExceptionMatches x9, Py_TYPE x1,
        PyCFunction_Check x1) during the 2026-04-12 re-audit.
        """
        with TempExtension({"ok.c": NO_EXCEPTION_MACROS_IN_ERROR_BLOCK}) as root:
            result = error_paths.analyze(str(root / "ok.c"))
            false_positive_apis = {
                "Py_INCREF",
                "PyErr_ExceptionMatches",
                "PyCFunction_Check",
                "Py_TYPE",
            }
            leaked = [
                f
                for f in result["findings"]
                if f["type"] == "exception_clobbering"
                and f.get("api_call") in false_positive_apis
            ]
            self.assertEqual(
                leaked,
                [],
                f"The following no-exception APIs leaked through the filter: "
                f"{[f.get('api_call') for f in leaked]}. "
                f"They should be listed in "
                f"data/api_tables.json 'no_exception_apis'.",
            )

    def test_exception_state_and_gc_apis_not_flagged_as_clobber(self):
        """PyErr_Fetch/Restore/Get/SetRaisedException manage the pending
        exception itself and cannot set a new one. PyObject_GC_Track and
        PyObject_GC_UnTrack are GC bookkeeping and cannot raise. None of
        these should produce exception_clobbering findings.

        Regression for the 16 false positives observed on msgspec's
        _core.c during the 2026-04-14 sweep (PyObject_GC_Track x8,
        PyErr_Fetch x4, PyErr_Restore x4), which dropped msgspec's
        exception_clobbering count from 88 to 72.
        """
        with TempExtension({"ok.c": EXCEPTION_STATE_AND_GC_IN_ERROR_BLOCK}) as root:
            result = error_paths.analyze(str(root / "ok.c"))
            false_positive_apis = {
                "PyErr_Fetch",
                "PyErr_Restore",
                "PyObject_GC_Track",
                "PyObject_GC_UnTrack",
            }
            leaked = [
                f
                for f in result["findings"]
                if f["type"] == "exception_clobbering"
                and f.get("api_call") in false_positive_apis
            ]
            self.assertEqual(
                leaked,
                [],
                f"The following exception-state/GC-track APIs leaked through "
                f"the filter: {[f.get('api_call') for f in leaked]}. "
                f"They should be listed in "
                f"data/api_tables.json 'no_exception_apis' under "
                f"'exception_state_management' or 'gc_tracking'.",
            )


def _return_without_exception_functions(code: str) -> set[str]:
    """Names of functions with a return_without_exception finding."""
    source = "#include <Python.h>\n\n" + code
    with TempExtension({"t.c": source}) as root:
        result = error_paths.analyze(str(root / "t.c"))
    return {
        f["function"]
        for f in result["findings"]
        if f["type"] == "return_without_exception"
    }


class TestReturnWithoutExceptionGuards(unittest.TestCase):
    """An error check on an API that sets an exception is not a bug."""

    def assertFlagged(self, code, name):
        self.assertIn(name, _return_without_exception_functions(code))

    def assertNotFlagged(self, code, name):
        self.assertNotIn(name, _return_without_exception_functions(code))

    def test_failed_pyarg_parse_in_condition(self):
        code = """\
static PyObject *
f(PyObject *self, PyObject *args)
{
    int x;
    if (!PyArg_ParseTuple(args, "i", &x))
        return NULL;
    return PyLong_FromLong(x);
}
"""
        self.assertNotFlagged(code, "f")

    def test_negative_status_call_in_condition(self):
        code = """\
static PyObject *
f(PyObject *self, PyObject *list)
{
    if (PyList_Append(list, Py_None) < 0)
        return NULL;
    Py_RETURN_NONE;
}

static PyObject *
g(PyObject *self, PyObject *list)
{
    if (-1 == PyList_Append(list, Py_None))
        return NULL;
    Py_RETURN_NONE;
}

static int
h(PyObject *module)
{
    if (PyModule_AddIntConstant(module, "X", 1) < 0)
        return -1;
    return 0;
}
"""
        found = _return_without_exception_functions(code)
        self.assertEqual(found & {"f", "g", "h"}, set())

    def test_variable_from_api_outside_the_new_reference_table(self):
        code = """\
static PyObject *
f(PyObject *self, PyObject *iterable)
{
    PyObject *it = PyObject_GetIter(iterable);
    if (it == NULL)
        return NULL;
    return it;
}

static PyObject *
g(PyObject *self, PyObject *args)
{
    PyObject *a, *b;
    if (!PyArg_ParseTuple(args, "OO", &a, &b))
        return NULL;
    int equal = PyObject_RichCompareBool(a, b, Py_EQ);
    if (equal < 0)
        return NULL;
    return PyBool_FromLong(equal);
}
"""
        found = _return_without_exception_functions(code)
        self.assertEqual(found & {"f", "g"}, set())

    def test_pending_exception_probe(self):
        code = """\
static PyObject *
positive(PyObject *self, PyObject *args)
{
    long n = PyLong_AsLong(args);
    if (n == -1 && PyErr_Occurred())
        return NULL;
    return PyLong_FromLong(n);
}

static PyObject *
negated(PyObject *self, PyObject *args)
{
    long n = PyLong_AsLong(args);
    if (!PyErr_Occurred())
        return NULL;
    return PyLong_FromLong(n);
}
"""
        found = _return_without_exception_functions(code)
        self.assertNotIn("positive", found)
        self.assertIn("negated", found)

    def test_switch_cases_are_entered_independently_and_fall_through(self):
        code = """\
static PyObject *
clear_in_other_case(PyObject *o, int choice)
{
    PyObject *item = PyObject_GetItem(o, o);

    if (item == NULL) {
        switch (choice) {
            case 1:
                PyErr_Clear();
                break;

            case 2:
                return NULL;
        }
    }

    return item;
}

static PyObject *
clear_by_fallthrough(PyObject *o, int choice)
{
    PyObject *item = PyObject_GetItem(o, o);

    if (item == NULL) {
        switch (choice) {
            case 1:
                PyErr_Clear();
                /* Fall through. */

            case 2:
                return NULL;
        }
    }

    return item;
}

static PyObject *
clear_in_target_case(PyObject *o, int choice)
{
    PyObject *item = PyObject_GetItem(o, o);

    if (item == NULL) {
        switch (choice) {
            case 1:
                return o;

            case 2:
                PyErr_Clear();
                return NULL;
        }
    }

    return item;
}
"""
        found = _return_without_exception_functions(code)

        self.assertNotIn("clear_in_other_case", found)
        self.assertIn("clear_by_fallthrough", found)
        self.assertIn("clear_in_target_case", found)

    def test_continue_inside_switch_skips_later_clear(self):
        code = """\
static PyObject *
continue_skips_clear(PyObject *o, int choice, int ready)
{
    PyObject *item = PyObject_GetItem(o, o);

    if (item == NULL) {
        while (o) {
            switch (choice) {
                case 1:
                    continue;
                    PyErr_Clear();

                    if (ready) {
                        return NULL;
                    }
            }
        }
    }

    return item;
}
"""
        self.assertNotIn(
            "continue_skips_clear",
            _return_without_exception_functions(code),
        )

    def test_switch_with_default_continue_cannot_reach_following_clear(self):
        code = """\
static PyObject *
unreachable_clear(PyObject *o, int choice, int ready)
{
    PyObject *item = PyObject_GetItem(o, o);

    if (item == NULL) {
        while (o) {
            switch (choice) {
                case 1:
                    continue;
                default:
                    continue;
            }

            PyErr_Clear();

            if (ready) {
                return NULL;
            }
        }
    }

    return item;
}
"""
        self.assertNotIn(
            "unreachable_clear",
            _return_without_exception_functions(code),
        )

    def test_loop_continue_preserves_state_for_possible_loop_exit(self):
        code = """\
static PyObject *
clear_before_continue(PyObject *o, int ready)
{
    PyObject *item = PyObject_GetItem(o, o);

    if (item == NULL) {
        while (o) {
            PyErr_Clear();
            continue;
        }

        if (ready) {
            return NULL;
        }
    }

    return item;
}
"""
        self.assertIn(
            "clear_before_continue",
            _return_without_exception_functions(code),
        )

    def test_loop_break_and_continue_preserve_distinct_states(self):
        code = """\
static PyObject *
break_or_continue(PyObject *o, int ready)
{
    PyObject *item = PyObject_GetItem(o, o);

    if (item == NULL) {
        while (o) {
            if (ready) {
                PyErr_Clear();
                break;
            }

            continue;
        }

        if (ready) {
            return NULL;
        }
    }

    return item;
}
"""
        self.assertIn(
            "break_or_continue",
            _return_without_exception_functions(code),
        )

    def test_break_inside_switch_does_not_exit_enclosing_loop(self):
        code = """\
static PyObject *
switch_break_keeps_loop_running(PyObject *o, int choice, int ready)
{
    PyObject *item = PyObject_GetItem(o, o);

    if (item == NULL) {
        while (o) {
            switch (choice) {
                case 1:
                    PyErr_Clear();
                    break;
                default:
                    break;
            }

            if (ready) {
                return NULL;
            }
        }
    }

    return item;
}
"""
        self.assertIn(
            "switch_break_keeps_loop_running",
            _return_without_exception_functions(code),
        )

    def test_break_inside_loop_does_not_exit_enclosing_switch(self):
        code = """\
static PyObject *
loop_break_keeps_switch_running(PyObject *o, int choice, int ready)
{
    PyObject *item = PyObject_GetItem(o, o);

    if (item == NULL) {
        switch (choice) {
            case 1:
                while (o) {
                    PyErr_Clear();
                    break;
                }

                if (ready) {
                    return NULL;
                }
                break;

            default:
                break;
        }
    }

    return item;
}
"""
        self.assertIn(
            "loop_break_keeps_switch_running",
            _return_without_exception_functions(code),
        )

    def test_continue_targets_nearest_enclosing_loop(self):
        code = """\
static PyObject *
inner_continue_keeps_outer_path(PyObject *o, int should_return)
{
    PyObject *item = PyObject_GetItem(o, o);

    if (item == NULL) {
        for (int outer = 0; outer < 1; outer++) {
            int inner = 1;

            do {
                continue;
                PyErr_Clear();
            } while (--inner > 0);

            PyErr_Clear();

            if (should_return) {
                return NULL;
            }
        }
    }

    return item;
}
"""
        self.assertIn(
            "inner_continue_keeps_outer_path",
            _return_without_exception_functions(code),
        )

    def test_continue_inside_switch_targets_nearest_loop(self):
        code = """\
static PyObject *
switch_continue_targets_inner_loop(
    PyObject *o, int choice, int ready, int should_return)
{
    PyObject *item = PyObject_GetItem(o, o);

    if (item == NULL) {
        for (int outer = 0; outer < 1; outer++) {
            do {
                switch (choice) {
                    case 1:
                        continue;
                    default:
                        continue;
                }

                PyErr_Clear();
            } while (ready-- > 0);

            PyErr_Clear();

            if (should_return) {
                return NULL;
            }
        }
    }

    return item;
}
"""
        self.assertIn(
            "switch_continue_targets_inner_loop",
            _return_without_exception_functions(code),
        )

    def test_clear_after_target_return_inside_loop_is_ignored(self):
        code = """\
static PyObject *
return_before_unreachable_clear(PyObject *o, int choice)
{
    PyObject *item = PyObject_GetItem(o, o);

    if (item == NULL) {
        switch (choice) {
            case 1:
                while (1) {
                    return NULL;
                    PyErr_Clear();
                }
        }
    }

    return item;
}
"""
        self.assertNotIn(
            "return_before_unreachable_clear",
            _return_without_exception_functions(code),
        )

    def test_apis_that_fail_without_an_exception_are_not_guards(self):
        code = """\
static PyObject *
iter_next(PyObject *self, PyObject *it)
{
    PyObject *item = PyIter_Next(it);
    if (item == NULL)
        return NULL;
    return item;
}

static PyObject *
dict_get(PyObject *d, PyObject *k)
{
    PyObject *v = PyDict_GetItem(d, k);
    if (v == NULL)
        return NULL;
    return v;
}

static PyObject *
item_ref_zero(PyObject *d, PyObject *k)
{
    PyObject *v;
    if (!PyDict_GetItemRef(d, k, &v))
        return NULL;
    return v;
}

static PyObject *
item_ref_negative(PyObject *d, PyObject *k)
{
    PyObject *v;
    if (PyDict_GetItemRef(d, k, &v) < 0)
        return NULL;
    return v;
}
"""
        found = _return_without_exception_functions(code)
        self.assertIn("iter_next", found)
        self.assertIn("dict_get", found)
        self.assertIn("item_ref_zero", found)
        self.assertNotIn("item_ref_negative", found)

    def test_last_assignment_decides(self):
        code = """\
static PyObject *
f(PyObject *d, PyObject *k)
{
    PyObject *item = PyObject_GetItem(d, k);
    Py_XDECREF(item);
    item = PyDict_GetItem(d, k);
    if (item == NULL)
        return NULL;
    return item;
}
"""
        self.assertFlagged(code, "f")

    def test_borrowed_getters_and_macros_are_not_guards(self):
        code = """\
static PyObject *
f(PyObject *self, PyObject *args)
{
    PyObject *item = PyList_GET_ITEM(args, 0);
    if (item == NULL)
        return NULL;
    return item;
}
"""
        self.assertFlagged(code, "f")

    def test_nested_call_does_not_replace_the_assigned_call(self):
        code = """\
static PyObject *
f(PyObject *seq)
{
    PyObject *list = PyList_New(Py_SIZE(seq));
    if (list == NULL)
        return NULL;
    return list;
}

static PyObject *
g(PyObject *obj, PyObject *proto)
{
    PyObject *t = PyTuple_Pack(2, Py_TYPE(obj), proto);
    if (!t)
        return NULL;
    return t;
}
"""
        found = _return_without_exception_functions(code)
        self.assertEqual(found & {"f", "g"}, set())

    def test_value_checks_are_not_error_checks(self):
        code = """\
static PyObject *
by_variable(PyObject *arg)
{
    long n = PyLong_AsLong(arg);
    if (n < 0)
        return NULL;
    return PyLong_FromLong(n);
}

static PyObject *
minus_one(PyObject *arg)
{
    if (PyLong_AsLong(arg) == -1)
        return NULL;
    Py_RETURN_NONE;
}

static PyObject *
other_operand(PyObject *o, long n)
{
    if (PyObject_IsTrue(o) && n < 0)
        return NULL;
    Py_RETURN_NONE;
}

static PyObject *
size_macro(PyObject *o)
{
    if (Py_SIZE(o) < 0)
        return NULL;
    Py_RETURN_NONE;
}

static PyObject *
type_check(PyObject *o)
{
    if (!PyList_Check(o))
        return NULL;
    Py_RETURN_NONE;
}

static PyObject *
success_path(PyObject *o)
{
    if (!PyList_Append(o, o))
        return NULL;
    Py_RETURN_NONE;
}
"""
        found = _return_without_exception_functions(code)
        self.assertEqual(
            found,
            {
                "by_variable",
                "minus_one",
                "other_operand",
                "size_macro",
                "type_check",
                "success_path",
            },
        )

    def test_error_values_that_are_unambiguous(self):
        code = """\
static PyObject *
size(PyObject *o)
{
    Py_ssize_t n = PyObject_Size(o);
    if (n < 0)
        return NULL;
    return PyLong_FromSsize_t(n);
}

static PyObject *
with_probe(PyObject *o)
{
    long n = PyLong_AsLong(o);
    if (n == -1 && PyErr_Occurred())
        return NULL;
    return PyLong_FromLong(n);
}

static PyObject *
probe_not_null(PyObject *o)
{
    if (PyErr_Occurred() != NULL)
        return NULL;
    Py_RETURN_NONE;
}

static PyObject *
append_not_zero(PyObject *o, PyObject *list)
{
    if (PyList_Append(list, o) != 0)
        return NULL;
    Py_RETURN_NONE;
}
"""
        found = _return_without_exception_functions(code)
        self.assertEqual(found, set())

    def test_probe_equal_to_null_is_not_proof(self):
        code = """\
static PyObject *
f(PyObject *o)
{
    if (PyErr_Occurred() == NULL)
        return NULL;
    Py_RETURN_NONE;
}
"""
        self.assertFlagged(code, "f")

    def test_field_assigned_from_api(self):
        code = """\
typedef struct { PyObject *name; } State;

static PyObject *
f(State *state)
{
    state->name = PyUnicode_FromString("x");
    if (state->name == NULL)
        return NULL;
    Py_RETURN_NONE;
}
"""
        self.assertNotFlagged(code, "f")

    def test_branch_decides_what_the_condition_proves(self):
        code = """\
static PyObject *
in_then(PyObject *o)
{
    PyObject *item = PyObject_GetItem(o, o);
    if (item == NULL) {
        return NULL;
    }
    return item;
}

static PyObject *
in_else(PyObject *o)
{
    PyObject *item = PyObject_GetItem(o, o);
    if (item != NULL) {
        return item;
    }
    else {
        return NULL;
    }
}

static PyObject *
in_wrong_else(PyObject *o)
{
    PyObject *item = PyObject_GetItem(o, o);
    if (item == NULL) {
        Py_RETURN_NONE;
    }
    else {
        return NULL;
    }
}
"""
        found = _return_without_exception_functions(code)
        self.assertEqual(found, {"in_wrong_else"})

    def test_or_needs_every_part_to_prove(self):
        code = """\
static PyObject *
both(PyObject *o, PyObject *list)
{
    PyObject *x = PyObject_GetItem(o, o);
    if (x == NULL || PyList_Append(list, x) < 0)
        return NULL;
    Py_RETURN_NONE;
}

static PyObject *
one(PyObject *o, long n)
{
    PyObject *x = PyObject_GetItem(o, o);
    if (x == NULL || n > 3)
        return NULL;
    Py_RETURN_NONE;
}
"""
        found = _return_without_exception_functions(code)
        self.assertEqual(found, {"one"})

    def test_branch_hint_macros_around_the_test(self):
        code = """\
#define UNLIKELY(x) __builtin_expect(!!(x), 0)

static PyObject *
null_macro(PyObject *o)
{
    PyObject *t = PyTuple_Pack(1, o);
    if (UNLIKELY(t == NULL))
        return NULL;
    return t;
}

static PyObject *
null_builtin(PyObject *o)
{
    PyObject *t = PyTuple_Pack(1, o);
    if (__builtin_expect(t == NULL, 0))
        return NULL;
    return t;
}

static PyObject *
call_macro(PyObject *l)
{
    if (UNLIKELY(PyList_Append(l, Py_None) < 0))
        return NULL;
    Py_RETURN_NONE;
}

static PyObject *
parse_macro(PyObject *args)
{
    int x;
    if (NPY_UNLIKELY(!PyArg_ParseTuple(args, "i", &x)))
        return NULL;
    Py_RETURN_NONE;
}

static PyObject *
hint_on_unknown(PyObject *o, long n)
{
    if (UNLIKELY(n > 3))
        return NULL;
    Py_RETURN_NONE;
}
"""
        found = _return_without_exception_functions(code)
        self.assertEqual(found, {"hint_on_unknown"})

    def test_unknown_local_helper_is_still_flagged(self):
        code = """\
static int
helper(PyObject *o)
{
    return 0;
}

static PyObject *
f(PyObject *self, PyObject *args)
{
    if (helper(args) < 0)
        return NULL;
    Py_RETURN_NONE;
}
"""
        self.assertFlagged(code, "f")

    def test_tp_iternext_static_type(self):
        code = """\
static PyObject *
iter_next(PyObject *self)
{
    return NULL;
}

static PyObject *
other(PyObject *self)
{
    return NULL;
}

static PyTypeObject IterType = {
    PyVarObject_HEAD_INIT(NULL, 0)
    .tp_name = "t.Iter",
    .tp_iternext = (iternextfunc)iter_next,
};
"""
        found = _return_without_exception_functions(code)
        self.assertNotIn("iter_next", found)
        self.assertIn("other", found)

    def test_tp_iternext_type_spec_slot(self):
        code = """\
static PyObject *
iter_next(PyObject *self)
{
    return NULL;
}

static PyObject *
other(PyObject *self)
{
    return NULL;
}

static PyType_Slot iter_slots[] = {
    {Py_tp_iternext, iter_next},
    {0, NULL},
};

static PyType_Spec iter_spec = {
    .name = "t.Iter",
    .flags = Py_TPFLAGS_DEFAULT,
    .slots = iter_slots,
};
"""
        found = _return_without_exception_functions(code)
        self.assertNotIn("iter_next", found)
        self.assertIn("other", found)


class TestReturnWithoutExceptionOuterGuards(unittest.TestCase):
    """Outer ifs, `!= 0` tests and initializer targets (#79)."""

    def flagged(self, code):
        return _return_without_exception_functions(code)

    def test_outer_if_proves_exception(self):
        code = """\
static PyObject *
f(PyObject *o)
{
    PyObject *x = PyObject_GetItem(o, o);
    if (x == NULL) {
        for (int i = 0; i < 3; i++) {
            if (i == 2) {
                return NULL;
            }
        }
    }
    return x;
}
"""
        self.assertNotIn("f", self.flagged(code))

    def test_outer_if_after_clear_is_reported(self):
        code = """\
static PyObject *
f(PyObject *o)
{
    PyObject *x = PyObject_GetItem(o, o);
    if (x == NULL) {
        PyErr_Clear();
        if (o == Py_None) {
            return NULL;
        }
    }
    return x;
}

static PyObject *
g(PyObject *o)
{
    PyObject *x = PyObject_GetItem(o, o);
    if (x == NULL) {
        while (o) {
            PyErr_Clear();
            if (o == Py_None) {
                return NULL;
            }
        }
    }
    return x;
}
"""
        found = self.flagged(code)
        self.assertIn("f", found)
        self.assertIn("g", found)

    def test_outer_if_after_fetch_and_restore_is_accepted(self):
        code = """\
static PyObject *
f(PyObject *o)
{
    PyObject *t, *v, *tb;
    PyObject *x = PyObject_GetItem(o, o);
    if (x == NULL) {
        PyErr_Fetch(&t, &v, &tb);
        Py_XDECREF(o);
        PyErr_Restore(t, v, tb);
        if (o == Py_None) {
            return NULL;
        }
    }
    return x;
}

static PyObject *
g(PyObject *o)
{
    PyObject *x = PyObject_GetItem(o, o);
    if (x == NULL) {
        PyObject *e = PyErr_GetRaisedException();
        Py_XDECREF(o);
        PyErr_SetRaisedException(e);
        if (o == Py_None) {
            return NULL;
        }
    }
    return x;
}

static PyObject *
h(PyObject *o)
{
    PyObject *t, *v, *tb;
    PyObject *x = PyObject_GetItem(o, o);
    if (x == NULL) {
        PyErr_Restore(t, v, tb);
        PyErr_Fetch(&t, &v, &tb);
        if (o == Py_None) {
            return NULL;
        }
    }
    return x;
}
"""
        found = self.flagged(code)
        self.assertNotIn("f", found)
        self.assertNotIn("g", found)
        self.assertIn("h", found)

    def test_clear_in_the_nearest_branch_is_a_deliberate_swallow(self):
        # `PyErr_Clear(); return NULL/0` right inside the error check is how
        # code reports "no result" without an exception (for example
        # CPython's syslog_get_argv, _abc._in_weak_set, multidict's
        # get_mod_state_by_def_checked). The nearest guard is trusted, as it
        # was before #79; only enclosing ifs are checked for a clear.
        code = """\
static PyObject *
f(PyObject *o)
{
    PyObject *item = PyObject_GetItem(o, o);
    if (item == NULL) {
        PyErr_Clear();
        return NULL;
    }
    return item;
}
"""
        self.assertNotIn("f", self.flagged(code))

    def test_initializer_then_reassigned(self):
        code = """\
static PyObject *
unknown_later(void)
{
    PyObject *a[] = { NULL, PyLong_FromLong(1) };
    a[1] = helper();
    if (a[1] == NULL) {
        return NULL;
    }
    return a[1];
}

static PyObject *
known_later(void)
{
    PyObject *a[] = { NULL, helper() };
    a[1] = PyLong_FromLong(1);
    if (a[1] == NULL) {
        return NULL;
    }
    return a[1];
}

static PyObject *
wrong_element(void)
{
    PyObject *a[] = { NULL, PyLong_FromLong(1) };
    if (a[0] == NULL) {
        return NULL;
    }
    return a[0];
}

static PyObject *
cast_value(void)
{
    struct S { PyObject *set; } s = { .set = (PyObject *)PyFrozenSet_New(NULL) };
    if (s.set == NULL) {
        return NULL;
    }
    return s.set;
}
"""
        found = self.flagged(code)
        self.assertIn("unknown_later", found)
        self.assertNotIn("known_later", found)
        self.assertIn("wrong_element", found)
        self.assertNotIn("cast_value", found)

    def test_zero_result_of_a_status_api_is_success(self):
        code = """\
static PyObject *
cap_eq(PyObject *cap)
{
    if (PyCapsule_SetName(cap, "example") == 0) {
        return NULL;
    }
    Py_RETURN_NONE;
}

static PyObject *
doc_eq(PyObject *m)
{
    if (PyModule_SetDocString(m, "doc") == 0) {
        return NULL;
    }
    Py_RETURN_NONE;
}

static PyObject *
writer_eq(PyObject *w)
{
    if (PyUnicodeWriter_WriteStr(w, w) == 0) {
        return NULL;
    }
    Py_RETURN_NONE;
}

static PyObject *
doc_else(PyObject *m)
{
    if (PyModule_SetDocString(m, "doc") != 0) {
        Py_RETURN_NONE;
    }
    else {
        return NULL;
    }
}

static PyObject *
doc_not(PyObject *m)
{
    if (!PyModule_SetDocString(m, "doc")) {
        return NULL;
    }
    Py_RETURN_NONE;
}

static PyObject *
doc_failure(PyObject *m)
{
    if (PyModule_SetDocString(m, "doc") != 0) {
        return NULL;
    }
    Py_RETURN_NONE;
}

static PyObject *
doc_failure_else(PyObject *m)
{
    if (PyModule_SetDocString(m, "doc") == 0) {
        Py_RETURN_NONE;
    }
    else {
        return NULL;
    }
}
"""
        found = self.flagged(code)
        for name in ("cap_eq", "doc_eq", "writer_eq", "doc_else", "doc_not"):
            self.assertIn(name, found)
        self.assertNotIn("doc_failure", found)
        self.assertNotIn("doc_failure_else", found)

    def test_unicode_error_setters_are_status_apis(self):
        code = """\
static PyObject *
f(PyObject *exc)
{
    if (PyUnicodeEncodeError_SetStart(exc, 0) != 0)
        return NULL;
    if (PyUnicodeTranslateError_SetReason(exc, "r") != 0)
        return NULL;
    Py_RETURN_NONE;
}
"""
        self.assertNotIn("f", self.flagged(code))

    def test_clear_in_one_branch_and_restore_in_the_other(self):
        code = """\
static PyObject *
clear_or_restore(PyObject *o, int condition, int ready)
{
    PyObject *type, *value, *tb;
    PyObject *item = PyObject_GetItem(o, o);
    if (item == NULL) {
        PyErr_Fetch(&type, &value, &tb);
        if (condition) {
            PyErr_Clear();
        }
        else {
            PyErr_Restore(type, value, tb);
        }
        if (ready) {
            return NULL;
        }
    }
    return item;
}

static PyObject *
restore_or_clear(PyObject *o, int condition, int ready)
{
    PyObject *type, *value, *tb;
    PyObject *item = PyObject_GetItem(o, o);
    if (item == NULL) {
        PyErr_Fetch(&type, &value, &tb);
        if (condition) {
            PyErr_Restore(type, value, tb);
        }
        else {
            PyErr_Clear();
        }
        if (ready) {
            return NULL;
        }
    }
    return item;
}

static PyObject *
restore_in_both(PyObject *o, int condition, int ready)
{
    PyObject *type, *value, *tb;
    PyObject *item = PyObject_GetItem(o, o);
    if (item == NULL) {
        PyErr_Fetch(&type, &value, &tb);
        if (condition) {
            PyErr_Restore(type, value, tb);
        }
        else {
            PyErr_Restore(type, value, tb);
        }
        if (ready) {
            return NULL;
        }
    }
    return item;
}
"""
        found = self.flagged(code)
        self.assertIn("clear_or_restore", found)
        self.assertIn("restore_or_clear", found)
        self.assertNotIn("restore_in_both", found)

    def test_clear_in_a_branch_that_returns_does_not_reach_later_code(self):
        code = """\
static PyObject *
f(PyObject *o, int ready)
{
    PyObject *item = PyObject_GetItem(o, o);
    if (item == NULL) {
        if (PyErr_ExceptionMatches(PyExc_KeyError)) {
            PyErr_Clear();
            return o;
        }
        if (ready) {
            return NULL;
        }
    }
    return item;
}

static PyObject *
in_loop(PyObject *o)
{
    PyObject *item = PyObject_GetItem(o, o);
    if (item == NULL) {
        if (o != Py_None) {
            while (o) {
                PyErr_Clear();
                return NULL;
            }
        }
    }
    return item;
}
"""
        found = self.flagged(code)
        self.assertNotIn("f", found)
        self.assertIn("in_loop", found)

    def test_sre_compile_template_shape(self):
        # Modules/_sre/sre.c compile_template: the else returns inside an
        # outer `result == NULL && PyErr_ExceptionMatches(...)` check, and the
        # other branches clear the exception instead.
        code = """\
static PyObject *
compile_template(PyObject *func, PyObject *pattern, PyObject *template)
{
    PyObject *args[] = {pattern, template};
    PyObject *result = PyObject_Vectorcall(func, args, 2, NULL);

    if (result == NULL && PyErr_ExceptionMatches(PyExc_TypeError)) {
        if (PyUnicode_Check(template) && !PyUnicode_CheckExact(template)) {
            PyErr_Clear();
            template = _PyUnicode_Copy(template);
        }
        else if (PyObject_CheckBuffer(template) && !PyBytes_CheckExact(template)) {
            PyErr_Clear();
            template = PyBytes_FromObject(template);
        }
        else {
            return NULL;
        }
        if (template == NULL) {
            return NULL;
        }
        args[1] = template;
        result = PyObject_Vectorcall(func, args, 2, NULL);
        Py_DECREF(template);
    }
    return result;
}
"""
        found = self.flagged(code)
        # The else return is fine; `return NULL` after `template == NULL` is
        # also a returned failure of _PyUnicode_Copy / PyBytes_FromObject.
        self.assertNotIn("compile_template", found)

    def test_outer_else_branch_does_not_prove(self):
        code = """\
static PyObject *
f(PyObject *o)
{
    PyObject *x = PyObject_GetItem(o, o);
    if (x == NULL) {
        Py_RETURN_NONE;
    } else {
        if (o == Py_None) {
            return NULL;
        }
    }
    return x;
}
"""
        self.assertIn("f", self.flagged(code))

    def test_not_equal_zero_on_status_apis(self):
        code = """\
static PyObject *
f(PyObject *d, PyObject *k, PyObject *v)
{
    if (PyDict_SetItem(d, k, v) != 0)
        return NULL;
    if (PyObject_SetAttr(d, k, v) != 0)
        return NULL;
    if (PyUnicodeWriter_WriteChar(NULL, 'x') != 0)
        return NULL;
    Py_RETURN_NONE;
}
"""
        self.assertNotIn("f", self.flagged(code))

    def test_not_equal_zero_needs_a_known_status_api(self):
        code = """\
static PyObject *
unknown_pointer(void)
{
    if (Custom_SetWidget() != 0)
        return NULL;
    Py_RETURN_NONE;
}

static PyObject *
returns_old_value(int fd)
{
    if (PySignal_SetWakeupFd(fd) != 0)
        return NULL;
    Py_RETURN_NONE;
}

static PyObject *
known_statuses(PyObject *m, PyObject *o, PyObject *cap)
{
    if (PyModule_SetDocString(m, "doc") != 0)
        return NULL;
    if (PySys_SetObject("x", o) != 0)
        return NULL;
    if (PyCapsule_SetName(cap, "n") != 0)
        return NULL;
    Py_RETURN_NONE;
}
"""
        found = self.flagged(code)
        self.assertIn("unknown_pointer", found)
        self.assertIn("returns_old_value", found)
        self.assertNotIn("known_statuses", found)

    def test_clear_later_in_a_loop_body_is_assumed_to_run_first(self):
        # A loop can run again, so a clear later in its body may already have
        # run when the return is reached. The scanner does not track loop
        # values, so it takes the cautious reading and reports the return.
        code = """\
static PyObject *
f(PyObject *o, int ready)
{
    PyObject *item = PyObject_GetItem(o, o);
    if (item == NULL) {
        while (o) {
            if (ready) {
                return NULL;
            }
            PyErr_Clear();
        }
    }
    return item;
}
"""
        self.assertIn("f", self.flagged(code))

    def test_loop_counter_that_returns_before_the_clear_is_a_known_limit(self):
        # Safe in fact: only the first pass returns, and it does so before the
        # clear. Seeing that needs value tracking (path-aware work in #73), so
        # the return is reported for now.
        code = """\
static PyObject *
f(PyObject *o)
{
    PyObject *item = PyObject_GetItem(o, o);
    if (item == NULL) {
        for (int i = 0; i < 2; i++) {
            if (i == 0) {
                return NULL;
            }
            PyErr_Clear();
        }
    }
    return item;
}
"""
        self.assertIn("f", self.flagged(code))

    def test_clear_after_the_return_does_not_matter(self):
        code = """\
static PyObject *
f(PyObject *o, int ready)
{
    PyObject *item = PyObject_GetItem(o, o);
    if (item == NULL) {
        if (ready) {
            return NULL;
        }
        PyErr_Clear();
        Py_RETURN_NONE;
    }
    return item;
}
"""
        self.assertNotIn("f", self.flagged(code))

    def test_not_equal_zero_on_unknown_function_is_reported(self):
        code = """\
static PyObject *
f(PyObject *d)
{
    if (helper(d) != 0)
        return NULL;
    Py_RETURN_NONE;
}
"""
        self.assertIn("f", self.flagged(code))

    def test_designated_initializer_member(self):
        code = """\
struct state { PyObject *set; PyObject *other; };

static PyObject *
f(void)
{
    struct state state = { .set = PyFrozenSet_New(NULL), .other = NULL };
    if (state.set == NULL) {
        return NULL;
    }
    return state.set;
}

static PyObject *
g(void)
{
    struct state state = { .set = NULL, .other = helper() };
    if (state.other == NULL) {
        return NULL;
    }
    return state.other;
}
"""
        found = self.flagged(code)
        self.assertNotIn("f", found)
        self.assertIn("g", found)

    def test_array_initializer_element(self):
        code = """\
static PyObject *
f(PyObject *x)
{
    PyObject *args[] = { NULL, PyLong_FromLong(3) };
    if (args[1] == NULL) {
        return NULL;
    }
    return args[1];
}

static PyObject *
g(PyObject *x)
{
    PyObject *args[] = { helper(), PyLong_FromLong(3) };
    if (args[0] == NULL) {
        return NULL;
    }
    return args[0];
}
"""
        found = self.flagged(code)
        self.assertNotIn("f", found)
        self.assertIn("g", found)


if __name__ == "__main__":
    unittest.main()
