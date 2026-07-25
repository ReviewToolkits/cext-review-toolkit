"""Tests for tree_sitter_utils.py — core Tree-sitter parsing utilities."""

import unittest
from helpers import import_script, TempExtension, MINIMAL_EXTENSION, EXTENSION_WITH_TYPE, EXTENSION_WITH_BUGS

ts = import_script("tree_sitter_utils")


class TestTreeSitterUtils(unittest.TestCase):
    """Test Tree-sitter parsing utilities."""

    def test_parse_file(self):
        """Parse a C file, verify tree is not None and has no errors."""
        with TempExtension({"myext.c": MINIMAL_EXTENSION}) as root:
            tree = ts.parse_file(root / "myext.c")
            self.assertIsNotNone(tree)
            self.assertIsNotNone(tree.root_node)
            self.assertFalse(tree.root_node.has_error)

    def test_parse_string(self):
        """Parse a C string."""
        tree = ts.parse_string('int main(void) { return 0; }')
        self.assertIsNotNone(tree)
        self.assertEqual(tree.root_node.type, "translation_unit")

    def test_extract_functions_simple(self):
        """Extract from a file with 2-3 functions."""
        tree = ts.parse_string(MINIMAL_EXTENSION)
        source_bytes = MINIMAL_EXTENSION.encode("utf-8")
        funcs = ts.extract_functions(tree, source_bytes)
        names = [f["name"] for f in funcs]
        self.assertIn("myext_hello", names)
        self.assertIn("PyInit_myext", names)
        self.assertGreaterEqual(len(funcs), 2)

    def test_extract_functions_with_static(self):
        """Functions with `static` qualifier are found."""
        tree = ts.parse_string(MINIMAL_EXTENSION)
        source_bytes = MINIMAL_EXTENSION.encode("utf-8")
        funcs = ts.extract_functions(tree, source_bytes)
        hello = [f for f in funcs if f["name"] == "myext_hello"][0]
        self.assertIn("static", hello["return_type"])

    def test_extract_functions_multiline_signature(self):
        """Return type on separate line from function name."""
        code = """\
static PyObject *
my_func(PyObject *self, PyObject *args)
{
    return Py_None;
}
"""
        tree = ts.parse_string(code)
        funcs = ts.extract_functions(tree, code.encode("utf-8"))
        self.assertEqual(len(funcs), 1)
        self.assertEqual(funcs[0]["name"], "my_func")
        self.assertIn("static", funcs[0]["return_type"])

    def test_extract_functions_inside_ifndef_include_guard(self):
        """Functions whose whole body sits inside an #ifndef include guard are found.

        Regression: header-only C extensions (e.g. multidict's _multilib/*.h) wrap
        their entire body in `#ifndef FOO_H / #define FOO_H ... #endif`, which parses
        as a single preproc_ifdef node. A root-children-only walk found 0 functions.
        """
        code = """\
#ifndef _MYEXT_HASHTABLE_H
#define _MYEXT_HASHTABLE_H

static inline int
ht_insert(ht_t *ht, PyObject *key)
{
    return 0;
}

static PyObject *
ht_lookup(ht_t *ht, PyObject *key)
{
    Py_RETURN_NONE;
}

#endif
"""
        tree = ts.parse_string(code)
        funcs = ts.extract_functions(tree, code.encode("utf-8"))
        names = [f["name"] for f in funcs]
        self.assertIn("ht_insert", names)
        self.assertIn("ht_lookup", names)
        self.assertEqual(len(funcs), 2)

    def test_extract_functions_nested_preproc_conditional(self):
        """A function nested in #if inside the #ifndef guard is still found."""
        code = """\
#ifndef _MYEXT_COMPAT_H
#define _MYEXT_COMPAT_H

#if PY_VERSION_HEX >= 0x030C0000
static PyObject *
compat_new(PyTypeObject *tp)
{
    return NULL;
}
#else
static PyObject *
compat_new_legacy(PyTypeObject *tp)
{
    return NULL;
}
#endif

#endif
"""
        tree = ts.parse_string(code)
        names = [f["name"] for f in ts.extract_functions(tree, code.encode("utf-8"))]
        # Both branches of the #if are surfaced (tree-sitter keeps both).
        self.assertIn("compat_new", names)
        self.assertIn("compat_new_legacy", names)

    def test_extract_functions_no_guard_unaffected(self):
        """Plain translation units without a guard are unchanged by the descent."""
        tree = ts.parse_string(MINIMAL_EXTENSION)
        funcs = ts.extract_functions(tree, MINIMAL_EXTENSION.encode("utf-8"))
        names = [f["name"] for f in funcs]
        self.assertIn("myext_hello", names)
        self.assertIn("PyInit_myext", names)

    def test_extract_functions_body_content(self):
        """Function body is extracted correctly."""
        tree = ts.parse_string(MINIMAL_EXTENSION)
        source_bytes = MINIMAL_EXTENSION.encode("utf-8")
        funcs = ts.extract_functions(tree, source_bytes)
        hello = [f for f in funcs if f["name"] == "myext_hello"][0]
        self.assertIn("PyUnicode_FromString", hello["body"])
        self.assertIsNotNone(hello["body_node"])

    def test_extract_functions_line_numbers(self):
        """Start/end lines are 1-indexed."""
        tree = ts.parse_string(MINIMAL_EXTENSION)
        source_bytes = MINIMAL_EXTENSION.encode("utf-8")
        funcs = ts.extract_functions(tree, source_bytes)
        for f in funcs:
            self.assertGreaterEqual(f["start_line"], 1)
            self.assertGreaterEqual(f["end_line"], f["start_line"])

    def test_extract_struct_initializers_method_def(self):
        """Find PyMethodDef arrays."""
        tree = ts.parse_string(MINIMAL_EXTENSION)
        source_bytes = MINIMAL_EXTENSION.encode("utf-8")
        inits = ts.extract_struct_initializers(tree, source_bytes, "PyMethodDef")
        self.assertGreaterEqual(len(inits), 1)
        found = inits[0]
        self.assertEqual(found["variable_name"], "myext_methods")
        self.assertTrue(found["is_array"])
        self.assertIn("hello", found["initializer_text"])

    def test_extract_struct_initializers_module_def(self):
        """Find PyModuleDef structs."""
        tree = ts.parse_string(MINIMAL_EXTENSION)
        source_bytes = MINIMAL_EXTENSION.encode("utf-8")
        inits = ts.extract_struct_initializers(tree, source_bytes, "PyModuleDef")
        self.assertGreaterEqual(len(inits), 1)
        self.assertEqual(inits[0]["variable_name"], "myext_module")

    def test_extract_static_declarations(self):
        """Find file-scope static variables."""
        tree = ts.parse_string(EXTENSION_WITH_BUGS)
        source_bytes = EXTENSION_WITH_BUGS.encode("utf-8")
        statics = ts.extract_static_declarations(tree, source_bytes)
        names = [s["name"] for s in statics]
        self.assertIn("global_cache", names)
        self.assertIn("initialized", names)

    def test_extract_static_pyobject(self):
        """Correctly identify static PyObject * declarations."""
        tree = ts.parse_string(EXTENSION_WITH_BUGS)
        source_bytes = EXTENSION_WITH_BUGS.encode("utf-8")
        statics = ts.extract_static_declarations(tree, source_bytes)
        cache = [s for s in statics if s["name"] == "global_cache"]
        self.assertEqual(len(cache), 1)
        self.assertTrue(cache[0]["is_pyobject"])
        self.assertTrue(cache[0]["is_pointer"])

    def test_extract_static_const(self):
        """Correctly mark const declarations."""
        code = 'static const char *version_string = "1.0";\n'
        tree = ts.parse_string(code)
        source_bytes = code.encode("utf-8")
        statics = ts.extract_static_declarations(tree, source_bytes)
        self.assertEqual(len(statics), 1)
        self.assertTrue(statics[0]["is_const"])
        self.assertEqual(statics[0]["name"], "version_string")

    def test_find_calls_in_scope(self):
        """Find all calls in a function body."""
        tree = ts.parse_string(MINIMAL_EXTENSION)
        source_bytes = MINIMAL_EXTENSION.encode("utf-8")
        funcs = ts.extract_functions(tree, source_bytes)
        hello = [f for f in funcs if f["name"] == "myext_hello"][0]
        calls = ts.find_calls_in_scope(hello["body_node"], source_bytes)
        call_names = [c["function_name"] for c in calls]
        self.assertIn("PyUnicode_FromString", call_names)

    def test_find_calls_filtered(self):
        """Find only specific API calls."""
        tree = ts.parse_string(EXTENSION_WITH_BUGS)
        source_bytes = EXTENSION_WITH_BUGS.encode("utf-8")
        funcs = ts.extract_functions(tree, source_bytes)
        leaky = [f for f in funcs if f["name"] == "leaky_function"][0]
        api_set = {"PyList_New", "PyLong_FromLong", "PyList_Append"}
        calls = ts.find_calls_in_scope(leaky["body_node"], source_bytes, api_names=api_set)
        call_names = [c["function_name"] for c in calls]
        self.assertIn("PyList_New", call_names)
        self.assertIn("PyLong_FromLong", call_names)
        self.assertIn("PyList_Append", call_names)
        self.assertNotIn("Py_DECREF", call_names)

    def test_find_assignments_in_scope(self):
        """Find variable assignments."""
        tree = ts.parse_string(EXTENSION_WITH_BUGS)
        source_bytes = EXTENSION_WITH_BUGS.encode("utf-8")
        funcs = ts.extract_functions(tree, source_bytes)
        leaky = [f for f in funcs if f["name"] == "leaky_function"][0]
        assigns = ts.find_assignments_in_scope(leaky["body_node"], source_bytes)
        vars_assigned = [a["variable"] for a in assigns]
        self.assertTrue("result" in vars_assigned or "item" in vars_assigned)

    def test_find_return_statements(self):
        """Find return statements with values."""
        tree = ts.parse_string(EXTENSION_WITH_BUGS)
        source_bytes = EXTENSION_WITH_BUGS.encode("utf-8")
        funcs = ts.extract_functions(tree, source_bytes)
        leaky = [f for f in funcs if f["name"] == "leaky_function"][0]
        returns = ts.find_return_statements(leaky["body_node"], source_bytes)
        self.assertGreaterEqual(len(returns), 2)
        values = [r["value_text"] for r in returns]
        self.assertIn("NULL", values)
        self.assertIn("result", values)

    def test_find_struct_members(self):
        """Find PyObject * members in a typedef struct."""
        tree = ts.parse_string(EXTENSION_WITH_TYPE)
        source_bytes = EXTENSION_WITH_TYPE.encode("utf-8")
        members = ts.find_struct_members(tree, source_bytes, "MyObj")
        names = [m["name"] for m in members]
        self.assertIn("name", names)
        self.assertIn("value", names)
        self.assertIn("count", names)
        name_member = [m for m in members if m["name"] == "name"][0]
        self.assertTrue(name_member["is_pyobject"])
        count_member = [m for m in members if m["name"] == "count"][0]
        self.assertFalse(count_member["is_pyobject"])

    def test_walk_descendants(self):
        """Walk nodes with type filter."""
        tree = ts.parse_string(MINIMAL_EXTENSION)
        source_bytes = MINIMAL_EXTENSION.encode("utf-8")
        strings = list(ts.walk_descendants(tree.root_node, "string_literal"))
        texts = [ts.get_node_text(s, source_bytes) for s in strings]
        self.assertTrue(any('"hello"' in t for t in texts))
        self.assertTrue(any('"myext"' in t for t in texts))

    def test_walk_descendants_no_filter(self):
        """Walk all descendants without filter."""
        tree = ts.parse_string("int x = 1;")
        all_nodes = list(ts.walk_descendants(tree.root_node))
        self.assertGreater(len(all_nodes), 1)

    def test_strip_comments(self):
        """Remove C comments."""
        code = 'int x = 1; /* block comment */\nint y = 2; // line comment\n'
        cleaned = ts.strip_comments(code)
        self.assertNotIn("block comment", cleaned)
        self.assertNotIn("line comment", cleaned)
        self.assertIn("int x", cleaned)
        self.assertIn("int y", cleaned)

    def test_get_node_text(self):
        """Extract text for a node."""
        code = "int main(void) { return 0; }"
        tree = ts.parse_string(code)
        source_bytes = code.encode("utf-8")
        text = ts.get_node_text(tree.root_node, source_bytes)
        self.assertEqual(text, code)


class TestStripCommentsLinePreserving(unittest.TestCase):
    """strip_comments() must never change the line count.

    Every consumer that derives a line number from the stripped text reports the
    wrong line otherwise. The original implementation collapsed a multi-line
    block comment to a single space, which drifted 14 lines on
    Objects/genericaliasobject.c and misplaced 111 of 113 scan_null_checks
    findings across CPython's Objects/.
    """

    def test_multiline_block_comment_preserves_line_count(self):
        code = "int a;\n/* one\n   two\n   three */\nint b;\n"
        cleaned = ts.strip_comments(code)
        self.assertEqual(cleaned.count("\n"), code.count("\n"))
        self.assertNotIn("two", cleaned)

    def test_line_number_of_following_token_is_unchanged(self):
        code = "int a;\n/* c1\n   c2\n   c3 */\nint target;\n"
        cleaned = ts.strip_comments(code)
        original_line = code[: code.index("int target")].count("\n") + 1
        stripped_line = cleaned[: cleaned.index("int target")].count("\n") + 1
        self.assertEqual(original_line, 5)
        self.assertEqual(stripped_line, original_line)

    def test_line_comment_preserves_line_count(self):
        code = "int a; // c\nint b; // d\n"
        self.assertEqual(ts.strip_comments(code).count("\n"), code.count("\n"))

    def test_many_shapes_all_preserve_line_count(self):
        for code in (
            "",
            "/**/",
            "/*\n*/",
            "/*\n\n\n*/\nint x;\n",
            "int x; /* a */ int y; /* b\nc */ int z;\n",
            "// only a line comment\n",
        ):
            with self.subTest(code=code):
                self.assertEqual(ts.strip_comments(code).count("\n"), code.count("\n"))


class TestScrubMacros(unittest.TestCase):
    """scrub_macros() neutralizes parse-breaking CPython macros.

    The hard requirement is that it preserves byte length AND line count, so
    every offset in the resulting tree still indexes the ORIGINAL source.
    """

    def test_scrub_preserves_byte_length_and_line_count(self):
        code = (
            "#include <Python.h>\n"
            "typedef struct {\n"
            "    PyObject_HEAD\n"
            "    PyObject *data;\n"
            "} Obj;\n"
            "static void f(Obj *self) {\n"
            "    Py_BEGIN_CRITICAL_SECTION(self);\n"
            "    self->data = NULL;\n"
            "    Py_END_CRITICAL_SECTION();\n"
            "}\n"
        ).encode("utf-8")
        scrubbed = ts.scrub_macros(code)
        self.assertEqual(len(scrubbed), len(code))
        self.assertEqual(scrubbed.count(b"\n"), code.count(b"\n"))

    def test_scrub_is_identity_for_source_without_the_macros(self):
        code = b"int main(void) { return 0; }\n"
        self.assertEqual(ts.scrub_macros(code), code)

    def test_argless_macro_does_not_swallow_following_paren(self):
        """Py_BEGIN_ALLOW_THREADS takes no arguments.

        CPython writes a "(void)" cast on the NEXT line in signalmodule.c,
        socketmodule.c and _sqlite/connection.c. A naive paren-matcher skips the
        newline, swallows the cast, and destroys a line with it.
        """
        code = b"Py_BEGIN_ALLOW_THREADS\n    (void)close(fd);\nPy_END_ALLOW_THREADS\n"
        scrubbed = ts.scrub_macros(code)
        self.assertEqual(len(scrubbed), len(code))
        self.assertEqual(scrubbed.count(b"\n"), code.count(b"\n"))
        self.assertIn(b"(void)close(fd);", scrubbed)

    def test_macro_own_define_line_is_left_alone(self):
        code = b"#define Py_BEGIN_ALLOW_THREADS { \\\n    int _save;\n"
        self.assertEqual(ts.scrub_macros(code), code)

    def test_trashcan_macros_are_not_treated_as_a_brace_pair(self):
        """Py_TRASHCAN_BEGIN/END expand to nothing on CPython main.

        Include/cpython/object.h:446-447. Substituting braces for them would
        inject a spurious pair.
        """
        self.assertNotIn("Py_TRASHCAN_BEGIN", ts._BRACE_OPEN_MACROS)
        self.assertNotIn("Py_TRASHCAN_END", ts._BRACE_CLOSE_MACROS)

    def test_declaration_stand_ins_fit_and_hide_the_object_header(self):
        """Stand-ins must fit, and must not look like traversable PyObject fields."""
        for name, replacement in ts._DECLARATION_MACROS.items():
            with self.subTest(macro=name):
                self.assertLessEqual(len(replacement), len(name))
                self.assertNotIn("PyObject", replacement)
                self.assertNotIn("*", replacement)


class TestExtractFunctionsMacroRecovery(unittest.TestCase):
    """The three CPython constructs that desynchronize tree-sitter-c."""

    def test_pragma_macros_do_not_merge_functions(self):
        """_Py_COMP_DIAG_* expand to _Pragma() and silently nest what follows.

        This is the worst failure mode because it produces NO top-level ERROR
        node: at Objects/object.c:1271 it merged 87 functions into a single
        2,254-line record, so findings were attributed to the wrong function.
        """
        code = (
            "static int first(void) {\n"
            "    _Py_COMP_DIAG_PUSH\n"
            "    _Py_COMP_DIAG_IGNORE_DEPR_DECLS\n"
            "    int x = 1;\n"
            "    _Py_COMP_DIAG_POP\n"
            "    return x;\n"
            "}\n"
            "\n"
            "static int second(void) {\n"
            "    return 2;\n"
            "}\n"
            "\n"
            "static int third(void) {\n"
            "    return 3;\n"
            "}\n"
        )
        source_bytes = code.encode("utf-8")
        funcs = ts.extract_functions(ts.parse_bytes(source_bytes), source_bytes)
        names = [f["name"] for f in funcs]
        self.assertEqual(names, ["first", "second", "third"])
        # No record may swallow the ones after it.
        for func in funcs:
            self.assertLess(func["end_line"] - func["start_line"] + 1, 8)

    def test_pyobject_head_struct_parses_as_a_struct(self):
        """PyObject_HEAD supplies its own ';', leaving a bare identifier."""
        code = (
            "typedef struct {\n"
            "    PyObject_HEAD\n"
            "    PyObject *data;\n"
            "} MyObj;\n"
            "\n"
            "static void my_dealloc(MyObj *self) {\n"
            "    Py_XDECREF(self->data);\n"
            "}\n"
        )
        source_bytes = code.encode("utf-8")
        tree = ts.parse_bytes(source_bytes)
        self.assertFalse(tree.root_node.has_error)
        funcs = ts.extract_functions(tree, source_bytes)
        self.assertEqual([f["name"] for f in funcs], ["my_dealloc"])
        # The object header must NOT surface as a traversable member.
        members = ts.find_struct_members(tree, source_bytes, "MyObj")
        self.assertEqual([m["name"] for m in members if m["is_pyobject"]], ["data"])

    def test_brace_macro_function_is_extracted(self):
        """Py_BEGIN/END_CRITICAL_SECTION carry an unbalanced '{' / '}'."""
        code = (
            "static int locked(PyObject *self) {\n"
            "    Py_BEGIN_CRITICAL_SECTION(self);\n"
            "    int r = compute(self);\n"
            "    Py_END_CRITICAL_SECTION();\n"
            "    return r;\n"
            "}\n"
            "\n"
            "static int after(void) {\n"
            "    return 0;\n"
            "}\n"
        )
        source_bytes = code.encode("utf-8")
        funcs = ts.extract_functions(ts.parse_bytes(source_bytes), source_bytes)
        self.assertEqual([f["name"] for f in funcs], ["locked", "after"])

    def test_brace_close_after_goto_label(self):
        """'exit: Py_END_CRITICAL_SECTION();' needs ';}' -- 'label: }' is not a statement.

        Worth 62 functions in Objects/listobject.c alone.
        """
        code = (
            "static int labelled(PyObject *self) {\n"
            "    int r = 0;\n"
            "    Py_BEGIN_CRITICAL_SECTION(self);\n"
            "    if (!self) goto exit;\n"
            "    r = 1;\n"
            "exit:\n"
            "    Py_END_CRITICAL_SECTION();\n"
            "    return r;\n"
            "}\n"
            "\n"
            "static int following(void) {\n"
            "    return 0;\n"
            "}\n"
        )
        source_bytes = code.encode("utf-8")
        funcs = ts.extract_functions(ts.parse_bytes(source_bytes), source_bytes)
        self.assertEqual([f["name"] for f in funcs], ["labelled", "following"])

    def test_offsets_and_lines_still_index_the_original_source(self):
        """The whole point of length-preserving substitution."""
        code = (
            "typedef struct {\n"
            "    PyObject_HEAD\n"
            "} Obj;\n"
            "\n"
            "static int target(PyObject *self) {\n"
            "    Py_BEGIN_CRITICAL_SECTION(self);\n"
            "    Py_END_CRITICAL_SECTION();\n"
            "    return 0;\n"
            "}\n"
        )
        source_bytes = code.encode("utf-8")
        funcs = ts.extract_functions(ts.parse_bytes(source_bytes), source_bytes)
        target = next(f for f in funcs if f["name"] == "target")
        self.assertEqual(target["start_line"], 5)
        # Slicing the ORIGINAL bytes must yield the real function text,
        # macro names included.
        text = source_bytes[target["start_byte"]: target["end_byte"]].decode()
        self.assertTrue(text.startswith("static int target(PyObject *self) {"))
        self.assertIn("Py_BEGIN_CRITICAL_SECTION(self);", text)
        # And the body handed to scanners keeps the macro text they grep for.
        self.assertIn("Py_END_CRITICAL_SECTION();", target["body"])

    def test_scrub_can_be_disabled(self):
        code = b"static int f(void) { return 0; }\n"
        self.assertIsNotNone(ts.parse_bytes(code, scrub=False))


class TestScrubbedMacroCallsAreStillFindable(unittest.TestCase):
    """Scrubbing must not blind AST-based lock detection.

    scan_lock_discipline.py finds critical sections with find_calls_in_scope(),
    not by text search. Replacing Py_BEGIN_CRITICAL_SECTION(self) with '{' makes
    it vanish from the tree, and the scanner reported ZERO findings on exactly
    the unbalanced code it exists to catch. find_calls_in_scope() re-surfaces
    these when a caller names them.
    """

    CODE = (
        "static PyObject *\n"
        "foo_method(PyObject *self)\n"
        "{\n"
        "    Py_BEGIN_CRITICAL_SECTION(self);\n"
        "    if (bad(self)) {\n"
        "        return NULL;\n"
        "    }\n"
        "    Py_END_CRITICAL_SECTION();\n"
        "    return self;\n"
        "}\n"
    )

    def _body(self):
        source_bytes = self.CODE.encode("utf-8")
        funcs = ts.extract_functions(ts.parse_bytes(source_bytes), source_bytes)
        return funcs[0]["body_node"], source_bytes

    def test_named_macros_are_returned_with_args_and_lines(self):
        body, source_bytes = self._body()
        calls = ts.find_calls_in_scope(
            body,
            source_bytes,
            {"Py_BEGIN_CRITICAL_SECTION", "Py_END_CRITICAL_SECTION"},
        )
        by_name = {c["function_name"]: c for c in calls}
        self.assertIn("Py_BEGIN_CRITICAL_SECTION", by_name)
        self.assertIn("Py_END_CRITICAL_SECTION", by_name)
        self.assertEqual(by_name["Py_BEGIN_CRITICAL_SECTION"]["arguments_text"], "self")
        self.assertEqual(by_name["Py_END_CRITICAL_SECTION"]["arguments_text"], "")
        self.assertEqual(by_name["Py_BEGIN_CRITICAL_SECTION"]["start_line"], 4)
        self.assertEqual(by_name["Py_END_CRITICAL_SECTION"]["start_line"], 8)

    def test_results_are_in_byte_order(self):
        body, source_bytes = self._body()
        calls = ts.find_calls_in_scope(
            body,
            source_bytes,
            {"Py_BEGIN_CRITICAL_SECTION", "Py_END_CRITICAL_SECTION", "bad"},
        )
        offsets = [c["start_byte"] for c in calls]
        self.assertEqual(offsets, sorted(offsets))

    def test_synthesized_entries_carry_a_real_node(self):
        """Callers use call["node"].parent / .end_byte -- it must never be None."""
        body, source_bytes = self._body()
        calls = ts.find_calls_in_scope(body, source_bytes, {"Py_BEGIN_CRITICAL_SECTION"})
        self.assertEqual(len(calls), 1)
        self.assertIsNotNone(calls[0]["node"])
        self.assertIsNotNone(calls[0]["node"].parent)

    def test_broad_walk_is_unchanged(self):
        """api_names=None must not gain macro pseudo-calls."""
        body, source_bytes = self._body()
        names = {c["function_name"] for c in ts.find_calls_in_scope(body, source_bytes)}
        self.assertNotIn("Py_BEGIN_CRITICAL_SECTION", names)
        self.assertIn("bad", names)


class TestParseHealth(unittest.TestCase):
    """parse_health() makes a zero result auditable."""

    def test_clean_file_reports_full_health(self):
        code = (
            "static int one(void) {\n"
            "    return 1;\n"
            "}\n"
            "\n"
            "static int two(void) {\n"
            "    return 2;\n"
            "}\n"
        )
        source_bytes = code.encode("utf-8")
        health = ts.parse_health(ts.parse_bytes(source_bytes), source_bytes)
        self.assertEqual(health["error_nodes"], 0)
        self.assertEqual(health["functions"], 2)
        self.assertEqual(health["lines_total"], 8)
        self.assertEqual(health["lines_attributed"], 6)
        self.assertGreater(health["coverage"], 0.7)
        self.assertEqual(health["max_function_span"], 3)
        self.assertIn(health["max_function_name"], ("one", "two"))

    def test_health_reports_required_keys(self):
        source_bytes = b"int main(void) { return 0; }\n"
        health = ts.parse_health(ts.parse_bytes(source_bytes), source_bytes)
        for key in (
            "error_nodes",
            "functions",
            "lines_total",
            "lines_attributed",
            "coverage",
            "max_function_span",
        ):
            self.assertIn(key, health)

    def test_unparseable_file_surfaces_low_coverage(self):
        """A zero-finding scan on this file is explained, not silently wrong."""
        source_bytes = b"@@@ not c at all @@@\n" * 20
        health = ts.parse_health(ts.parse_bytes(source_bytes), source_bytes)
        self.assertEqual(health["functions"], 0)
        self.assertEqual(health["coverage"], 0.0)
        self.assertGreater(health["error_nodes"], 0)


class TestFunctionGeneratingMacros(unittest.TestCase):
    """A macro invocation that expands to a whole function definition.

    CPython's SLOT0/SLOT1/SLOT1BIN are the instance. The generated function
    being invisible is expected -- tree-sitter has no preprocessor -- but the
    unparseable invocation also corrupts the parse of the REAL functions that
    follow it. Measured on CPython Objects/typeobject.c: 35 invocations, 47 ERROR
    nodes, and slot_tp_hash / slot_tp_call / _Py_slot_tp_getattro / slot_tp_repr
    / slot_tp_str / call_attribute invisible -- functions that dispatch into user
    Python, i.e. exactly the population the crash-class rules police. After the
    stub substitution: 458 functions, 5 ERROR nodes.
    """

    SOURCE = (
        b"#define SLOT0(FUNCNAME, DUNDER) \\\n"
        b"static PyObject * \\\n"
        b"FUNCNAME(PyObject *self) \\\n"
        b"{ \\\n"
        b"    return call_it(&_Py_ID(DUNDER)); \\\n"
        b"}\n"
        b"\n"
        b"SLOT0(slot_nb_negative, __neg__)\n"
        b"SLOT0(slot_nb_positive, __pos__)\n"
        b"\n"
        b"static PyObject *\n"
        b"real_function_after_macros(PyObject *self)\n"
        b"{\n"
        b"    PyErr_Clear();\n"
        b"    return NULL;\n"
        b"}\n"
    )

    def _functions(self, src: bytes) -> dict:
        tree = ts.parse_bytes(src)
        return {f["name"]: f["start_line"] for f in ts.extract_functions(tree, src)}

    def _assert_layout_preserved(self, original: bytes, scrubbed: bytes) -> None:
        self.assertEqual(len(scrubbed), len(original), "byte length changed")
        self.assertEqual(
            scrubbed.count(b"\n"), original.count(b"\n"), "newline count changed"
        )

    def test_the_real_function_after_the_macros_is_recovered(self):
        """The headline fix: an invocation must not eat its neighbours."""
        self.assertIn("real_function_after_macros", self._functions(self.SOURCE))

    def test_generated_function_names_are_visible_at_the_right_line(self):
        found = self._functions(self.SOURCE)
        self.assertEqual(found.get("slot_nb_negative"), 8)
        self.assertEqual(found.get("slot_nb_positive"), 9)

    def test_generated_names_are_not_garbled(self):
        """The stub must keep the identifier at its ORIGINAL byte offset.

        Callers pass unscrubbed source to get_node_text, so a stub that shifts
        the name (a plain "int NAME(){}" prefix) makes every consumer read the
        wrong bytes.
        """
        for name in self._functions(self.SOURCE):
            self.assertRegex(name, r"^[A-Za-z_]\w*$", f"garbled name: {name!r}")

    def test_the_macro_definition_line_is_left_alone(self):
        self.assertIn(b"#define SLOT0(FUNCNAME, DUNDER)", ts.scrub_macros(self.SOURCE))

    def test_layout_is_preserved(self):
        self._assert_layout_preserved(self.SOURCE, ts.scrub_macros(self.SOURCE))

    def test_a_non_file_scope_use_is_not_substituted(self):
        src = b"static int f(void) { return SLOT0(a, b); }\n"
        self.assertNotIn(b"int a(){}", ts.scrub_macros(src))

    def test_a_non_identifier_first_argument_is_skipped(self):
        src = b"SLOT0(3 + 4, __neg__)\n"
        scrubbed = ts.scrub_macros(src)
        self._assert_layout_preserved(src, scrubbed)
        self.assertNotIn(b"int", scrubbed)

    def test_a_stub_that_does_not_fit_is_skipped_not_truncated(self):
        src = b"SLOT0(x)\n"
        self._assert_layout_preserved(src, ts.scrub_macros(src))

    def test_split_macro_args_splits_on_top_level_commas_only(self):
        self.assertEqual(
            ts._split_macro_args(b"a, f(b, c), d"), [b"a", b"f(b, c)", b"d"]
        )
        self.assertEqual(ts._split_macro_args(b"only"), [b"only"])
        self.assertEqual(ts._split_macro_args(b"x[1, 2], y"), [b"x[1, 2]", b"y"])


if __name__ == "__main__":
    unittest.main()
