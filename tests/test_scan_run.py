"""Tests for the shared parse health and analysis status reporting."""

import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from helpers import TempExtension, import_script

scan_common = import_script("scan_common")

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
                self.assertEqual(
                    result["parse_health"],
                    {"files_checked": 1, "files_with_errors": []},
                )
                self.assertEqual(result["files_analyzed"], 1)
                self.assertEqual(result["functions_analyzed"], 1)

    def test_parse_errors_are_reported_with_zero_findings(self) -> None:
        for name, result in self._run_all({"bad.c": MALFORMED}).items():
            with self.subTest(scanner=name):
                self.assertEqual(result["analysis_status"], "partial")
                [problem] = result["parse_health"]["files_with_errors"]
                self.assertEqual(problem["file"], "bad.c")
                self.assertGreater(problem["error_nodes"] + problem["missing_nodes"], 0)

    def test_zero_findings_alone_does_not_mean_complete(self) -> None:
        results = self._run_all({"bad.c": MALFORMED})
        result = results["scan_format_strings"]
        self.assertEqual(result["findings"], [])
        self.assertEqual(result["analysis_status"], "partial")

    def test_file_without_functions_is_listed_with_reason(self) -> None:
        files = {"a.c": VALID, "only_globals.h": NO_FUNCTIONS}
        for name, result in self._run_all(files).items():
            with self.subTest(scanner=name):
                self.assertEqual(result["analysis_status"], "partial")
                [skipped] = result["skipped_files"]
                self.assertEqual(skipped["file"], "only_globals.h")
                self.assertIn("no functions found", skipped["reason"])

    def test_only_files_without_functions(self) -> None:
        for name, result in self._run_all({"only.h": NO_FUNCTIONS}).items():
            with self.subTest(scanner=name):
                # The version scanner still checks guards in such files.
                expected = "partial" if name == "scan_version_compat" else "failed"
                self.assertEqual(result["analysis_status"], expected)
                self.assertEqual(len(result["skipped_files"]), 1)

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


if __name__ == "__main__":
    unittest.main()
