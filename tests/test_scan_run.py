"""Tests for the shared parse health and analysis status reporting."""

import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from helpers import TempExtension, import_script

scan_common = import_script("scan_common")
tree_sitter_utils = import_script("tree_sitter_utils")

CORE_SCANNERS = (
    "scan_error_paths",
    "scan_format_strings",
    "scan_gil_usage",
    "scan_module_state",
    "scan_null_checks",
    "scan_pyerr_clear",
    "scan_refcounts",
    "scan_resource_lifecycle",
    "scan_type_slots",
    "scan_version_compat",
)

VALID = """\
#include <Python.h>

static int
answer(void)
{
    return 42;
}
"""

MALFORMED = """\
#include <Python.h>

static int
answer(void)
{
    return 42;
}

static int
broken(void)
{
    int x = (1 + ;
    return x
}
"""

NO_FUNCTIONS = """\
#define LIMIT 10
static PyObject *cache;
"""

# No function definitions, and a parse error where one was probably missed.
NO_FUNCTIONS_BROKEN = """\
#include <Python.h>

static int table[] = {
    1, 2, (3 + ;
};
int broken = ;
"""

# The standard C++ linkage guard: tree-sitter inserts a MISSING #endif.
GUARDED_HEADER = """\
#include <Python.h>

#ifdef __cplusplus
extern "C" {
#endif

static int
first(void)
{
    return 1;
}

static int
second(void)
{
    return 2;
}

#ifdef __cplusplus
}
#endif
"""

THREE_FUNCTIONS = """\
static int
one(void)
{
    return 1;
}

static int
two(void)
{
    return 2;
}

static int
three(void)
{
    return 3;
}
"""


class TestAnalysisStatus(unittest.TestCase):
    """Every core C scanner reports the same status fields."""

    def _run_all(self, files: dict[str, str], **kwargs: int) -> dict[str, dict]:
        with TempExtension(files) as root:
            return {
                name: import_script(name).analyze(str(root), **kwargs)
                for name in CORE_SCANNERS
            }

    def test_valid_input_is_complete(self) -> None:
        for name, result in self._run_all({"a.c": VALID}).items():
            with self.subTest(scanner=name):
                self.assertEqual(result["analysis_status"], "complete")
                self.assertEqual(result["status_reasons"], [])
                self.assertEqual(result["skipped_files"], [])
                health = result["parse_health"]
                self.assertEqual(health["files_checked"], 1)
                self.assertEqual(health["files_with_errors"], [])
                self.assertEqual(health["files_without_functions"], [])
                self.assertEqual(health["suspected_merged_functions"], [])
                self.assertEqual(result["files_analyzed"], 1)
                self.assertEqual(result["functions_analyzed"], 1)

    def test_parse_errors_are_reported_but_do_not_make_run_partial(self) -> None:
        # Macros and #ifdef blocks cause parse errors in most real projects,
        # so errors are a warning in parse_health, not a reason for "partial".
        for name, result in self._run_all({"bad.c": MALFORMED}).items():
            with self.subTest(scanner=name):
                self.assertEqual(result["analysis_status"], "complete")
                [problem] = result["parse_health"]["files_with_errors"]
                self.assertEqual(problem["file"], "bad.c")
                self.assertGreater(problem["error_nodes"] + problem["missing_nodes"], 0)

    def test_missing_preprocessor_token_is_not_a_parse_problem(self) -> None:
        for name, result in self._run_all({"guard.h": GUARDED_HEADER}).items():
            with self.subTest(scanner=name):
                self.assertEqual(result["analysis_status"], "complete")
                self.assertEqual(result["parse_health"]["files_with_errors"], [])
                self.assertEqual(result["functions_analyzed"], 2)

    def test_zero_findings_alone_does_not_mean_complete(self) -> None:
        results = self._run_all({"bad.c": NO_FUNCTIONS_BROKEN, "a.c": VALID})
        result = results["scan_format_strings"]
        self.assertEqual(result["findings"], [])
        self.assertEqual(result["analysis_status"], "partial")

    def test_source_file_without_functions_and_with_errors_is_skipped(self) -> None:
        files = {"a.c": VALID, "bad.c": NO_FUNCTIONS_BROKEN}
        for name, result in self._run_all(files).items():
            with self.subTest(scanner=name):
                self.assertEqual(result["analysis_status"], "partial")
                [skipped] = result["skipped_files"]
                self.assertEqual(skipped["file"], "bad.c")
                self.assertIn("no functions found", skipped["reason"])
                self.assertIn("parse errors", skipped["reason"])

    def test_header_without_functions_is_not_a_problem(self) -> None:
        files = {"a.c": VALID, "only_globals.h": NO_FUNCTIONS}
        for name, result in self._run_all(files).items():
            with self.subTest(scanner=name):
                self.assertEqual(result["analysis_status"], "complete")
                self.assertEqual(result["skipped_files"], [])
                self.assertEqual(
                    result["parse_health"]["files_without_functions"],
                    ["only_globals.h"],
                )

    def test_error_free_source_file_without_functions_is_not_a_problem(self) -> None:
        files = {"a.c": VALID, "constants.c": NO_FUNCTIONS}
        for name, result in self._run_all(files).items():
            with self.subTest(scanner=name):
                self.assertEqual(result["analysis_status"], "complete")
                self.assertEqual(
                    result["parse_health"]["files_without_functions"], ["constants.c"]
                )

    def test_only_files_without_functions_is_failed(self) -> None:
        for name, result in self._run_all({"only.h": NO_FUNCTIONS}).items():
            with self.subTest(scanner=name):
                # The version scanner still checks guards in such files.
                expected = "complete" if name == "scan_version_compat" else "failed"
                self.assertEqual(result["analysis_status"], expected)
                if expected == "failed":
                    self.assertEqual(
                        result["status_reasons"], ["no functions found in any file"]
                    )

    def test_no_source_files_is_failed(self) -> None:
        for name, result in self._run_all({"README.md": "nothing"}).items():
            with self.subTest(scanner=name):
                self.assertEqual(result["analysis_status"], "failed")
                self.assertEqual(
                    result["status_reasons"], ["no supported source files found"]
                )

    def test_missing_target_does_not_scan_parent_directory(self) -> None:
        with TempExtension({"a.c": VALID}) as root:
            for name in CORE_SCANNERS:
                with self.subTest(scanner=name):
                    result = import_script(name).analyze(str(root / "typo"))
                    self.assertEqual(result["analysis_status"], "failed")
                    self.assertEqual(result["files_analyzed"], 0)
                    self.assertEqual(
                        result["skipped_files"][0]["reason"], "target does not exist"
                    )

    def test_unreadable_file_is_reported(self) -> None:
        real_read = Path.read_bytes

        def fake_read(path: Path) -> bytes:
            if path.name == "locked.c":
                raise PermissionError("permission denied")
            return real_read(path)

        with mock.patch.object(Path, "read_bytes", fake_read):
            results = self._run_all({"a.c": VALID, "locked.c": VALID})
        for name, result in results.items():
            with self.subTest(scanner=name):
                self.assertEqual(result["analysis_status"], "partial")
                [skipped] = result["skipped_files"]
                self.assertEqual(skipped["file"], "locked.c")
                self.assertIn("could not read file", skipped["reason"])

    def test_max_files_truncation_is_reported(self) -> None:
        files = {"a.c": VALID, "b.c": VALID}
        for name, result in self._run_all(files, max_files=1).items():
            with self.subTest(scanner=name):
                self.assertEqual(result["files_analyzed"], 1)
                self.assertEqual(result["analysis_status"], "partial")
                self.assertIn("max_files=1", result["status_reasons"][0])

    def test_max_files_equal_to_file_count_is_complete(self) -> None:
        files = {"a.c": VALID, "b.c": VALID}
        for name, result in self._run_all(files, max_files=2).items():
            with self.subTest(scanner=name):
                self.assertEqual(result["analysis_status"], "complete")


class TestScanRun(unittest.TestCase):
    """Behaviour of the shared helper itself."""

    def test_cpp_files_are_reported_without_cpp_parser(self) -> None:
        files = {"a.c": VALID, "b.cpp": VALID}
        with (
            TempExtension(files) as root,
            mock.patch.object(scan_common, "is_cpp_available", return_value=False),
        ):
            run = scan_common.ScanRun(str(root))
            for source in run.source_files():
                run.mark_analyzed(source)
            result = run.result([])
        self.assertEqual(result["analysis_status"], "partial")
        [skipped] = result["skipped_files"]
        self.assertEqual(skipped["file"], "b.cpp")
        self.assertIn("tree-sitter-cpp", skipped["reason"])

    def test_parse_exception_skips_only_that_file(self) -> None:
        real_parse = scan_common.parse_bytes_for_file

        def fake_parse(source_bytes: bytes, path: Path) -> object:
            if path.name == "boom.c":
                raise RuntimeError("parser failed")
            return real_parse(source_bytes, path)

        with (
            TempExtension({"a.c": VALID, "boom.c": VALID}) as root,
            mock.patch.object(scan_common, "parse_bytes_for_file", fake_parse),
        ):
            run = scan_common.ScanRun(str(root))
            for source in run.source_files():
                run.mark_analyzed(source)
            result = run.result([])
        self.assertEqual(result["files_analyzed"], 1)
        self.assertEqual(result["analysis_status"], "partial")
        self.assertIn("could not parse file", result["skipped_files"][0]["reason"])

    def test_suspected_merged_function_makes_run_partial(self) -> None:
        # Make the parser report one function that swallows all three.
        real_extract = scan_common.extract_functions

        def merged(tree: object, source_bytes: bytes) -> list[dict]:
            functions = real_extract(tree, source_bytes)
            return [
                {
                    **functions[0],
                    "end_line": functions[-1]["end_line"],
                }
            ]

        with (
            TempExtension({"a.c": THREE_FUNCTIONS}) as root,
            mock.patch.object(scan_common, "extract_functions", merged),
        ):
            run = scan_common.ScanRun(str(root))
            for source in run.source_files():
                run.mark_analyzed(source)
            result = run.result([])
        self.assertEqual(result["analysis_status"], "partial")
        self.assertIn("merged function", result["status_reasons"][0])
        [entry] = result["parse_health"]["suspected_merged_functions"]
        self.assertEqual(entry["file"], "a.c")
        self.assertEqual(entry["functions"][0]["inner_closing_braces"], 2)

    def test_cpp_files_count_towards_max_files(self) -> None:
        files = {"a.c": VALID, "b.cpp": VALID, "c.cpp": VALID}
        with (
            TempExtension(files) as root,
            mock.patch.object(scan_common, "is_cpp_available", return_value=False),
        ):
            run = scan_common.ScanRun(str(root), max_files=2)
            for source in run.source_files():
                run.mark_analyzed(source)
            result = run.result([])
        # c.cpp is left out by max_files, so only b.cpp is listed as skipped.
        self.assertEqual([s["file"] for s in result["skipped_files"]], ["b.cpp"])
        self.assertIn("max_files=2", " ".join(result["status_reasons"]))

    def test_unhandled_error_reports_failed_status(self) -> None:
        payload = scan_common.error_result(ValueError("bad"))
        self.assertEqual(payload["analysis_status"], "failed")
        self.assertEqual(payload["type"], "ValueError")

    def test_command_line_output_includes_status(self) -> None:
        scripts = Path(scan_common.__file__).parent
        with TempExtension({"a.c": VALID}) as root:
            for name in CORE_SCANNERS:
                with self.subTest(scanner=name):
                    done = subprocess.run(
                        [sys.executable, str(scripts / f"{name}.py"), str(root)],
                        capture_output=True,
                        text=True,
                        check=True,
                    )
                    self.assertEqual(
                        json.loads(done.stdout)["analysis_status"], "complete"
                    )


class TestFindMergedFunctions(unittest.TestCase):
    """The column-0 closing brace rule."""

    @staticmethod
    def _function(start: int, end: int) -> dict:
        return {"name": "f", "start_line": start, "end_line": end}

    def test_normal_function_is_not_flagged(self) -> None:
        source = THREE_FUNCTIONS.encode()
        self.assertEqual(
            tree_sitter_utils.find_merged_functions([self._function(1, 5)], source), []
        )

    def test_two_inner_closing_braces_are_flagged(self) -> None:
        source = THREE_FUNCTIONS.encode()
        [found] = tree_sitter_utils.find_merged_functions(
            [self._function(1, 17)], source
        )
        self.assertEqual(found["inner_closing_braces"], 2)

    def test_merge_of_exactly_two_functions_is_flagged(self) -> None:
        source = THREE_FUNCTIONS.encode()
        [found] = tree_sitter_utils.find_merged_functions(
            [self._function(1, 11)], source
        )
        self.assertEqual(found["inner_closing_braces"], 1)

    def test_labelled_block_at_column_0_is_not_flagged(self) -> None:
        source = (
            b"static int\nf(void)\n{\n"
            b"    if (x) {\n        goto degraded;\n    }\n"
            b"degraded: {\n    y();\n}\n"
            b"    return 0;\n}\n"
        )
        self.assertEqual(
            tree_sitter_utils.find_merged_functions([self._function(1, 11)], source),
            [],
        )

    def test_multi_line_macro_ending_in_bare_brace_is_not_flagged(self) -> None:
        source = (
            b"static Py_hash_t\nslice_hash(PySliceObject *v)\n{\n"
            b"#define PART(com) { \\\n"
            b"    lane = hash(v->com); \\\n"
            b"    acc *= 3; \\\n"
            b"}\n"
            b"    PART(start);\n    return acc;\n}\n"
        )
        self.assertEqual(
            tree_sitter_utils.find_merged_functions([self._function(1, 10)], source),
            [],
        )

    def test_k_and_r_brace_style_is_handled(self) -> None:
        source = b"int f(void) {\n    return 1;\n}\nint g(void) {\n    return 2;\n}\n"
        self.assertEqual(
            tree_sitter_utils.find_merged_functions([self._function(1, 3)], source), []
        )
        [found] = tree_sitter_utils.find_merged_functions(
            [self._function(1, 6)], source
        )
        self.assertEqual(found["inner_closing_braces"], 1)

    def test_macro_closing_lines_are_ignored(self) -> None:
        source = (
            b"static int\nf(void)\n{\n"
            b"#define A do { x(); \\\n} while (0)\n"
            b"#define B do { y(); \\\n} while (0)\n"
            b"#define C do { z(); \\\n} while (0)\n"
            b"    return 0;\n}\n"
        )
        self.assertEqual(
            tree_sitter_utils.find_merged_functions([self._function(1, 11)], source),
            [],
        )

    def test_long_function_without_inner_braces_is_not_flagged(self) -> None:
        body = b"    x();\n" * 2000
        source = b"static void\nf(void)\n{\n" + body + b"}\n"
        self.assertEqual(
            tree_sitter_utils.find_merged_functions([self._function(1, 2004)], source),
            [],
        )


if __name__ == "__main__":
    unittest.main()
