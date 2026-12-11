"""Tests for how a missing tree-sitter-cython is handled.

They block the import of the parser, so they run the same way whether or not
tree-sitter-cython is installed.
"""

import contextlib
import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

import helpers
from helpers import import_optional_script, import_script

SCRIPTS = (
    Path(helpers.__file__).resolve().parent.parent
    / "plugins"
    / "cext-review-toolkit"
    / "scripts"
)
CYTHON_SCANNERS = (
    "scan_cython_buffer_protocol",
    "scan_cython_cdef_int_except",
    "scan_cython_cinit_candidates",
    "scan_cython_nogil_pyobject",
    "scan_cython_pycapsule",
)
# Run a script as ``__main__`` with the parser made unimportable.
BLOCKED_LAUNCHER = (
    "import runpy, sys; "
    "sys.modules['tree_sitter_cython'] = None; "
    "script = sys.argv[1]; sys.argv = [script]; "
    "runpy.run_path(script, run_name='__main__')"
)


@contextlib.contextmanager
def parser_missing():
    """Make tree_sitter_cython unimportable.

    A module that already imported it stays in sys.modules after an earlier
    test, so forget cython_ast_utils too. The original modules are restored
    on exit.
    """
    with mock.patch.dict(sys.modules, {"tree_sitter_cython": None}):
        sys.modules.pop("cython_ast_utils", None)
        yield


class TestMissingParser(unittest.TestCase):
    def test_utils_raise_import_error_not_exit(self) -> None:
        with parser_missing():
            with self.assertRaises(ImportError) as caught:
                import_script("cython_ast_utils")
        self.assertIn("tree-sitter-cython", str(caught.exception))

    def test_scanners_raise_import_error_when_imported(self) -> None:
        for name in CYTHON_SCANNERS:
            with self.subTest(scanner=name):
                with parser_missing():
                    with self.assertRaises(ImportError):
                        import_script(name)

    def test_optional_import_skips_the_module(self) -> None:
        with parser_missing():
            with self.assertRaises(unittest.SkipTest):
                import_optional_script("cython_ast_utils", "tree-sitter-cython")

    def test_optional_import_does_not_hide_other_import_errors(self) -> None:
        with mock.patch.object(
            helpers, "import_script", side_effect=ImportError("no module named foo")
        ):
            with self.assertRaises(ImportError):
                import_optional_script("cython_ast_utils", "tree-sitter-cython")

    def test_command_line_prints_json_error_and_exits_1(self) -> None:
        for name in CYTHON_SCANNERS:
            with self.subTest(scanner=name):
                done = subprocess.run(
                    [
                        sys.executable,
                        "-c",
                        BLOCKED_LAUNCHER,
                        str(SCRIPTS / f"{name}.py"),
                    ],
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(done.returncode, 1)
                payload = json.loads(done.stdout)
                self.assertEqual(payload["type"], "ImportError")
                self.assertIn("tree-sitter-cython", payload["error"])


if __name__ == "__main__":
    unittest.main()
