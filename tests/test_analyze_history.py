"""Tests for analyze_history.py — git history analysis."""

import os
import subprocess
import unittest
from helpers import import_script, TempExtension, MINIMAL_EXTENSION

history = import_script("analyze_history")

GIT_ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@test.com",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@test.com",
}


def _make_commit(root, message, files=None):
    """Create a commit in the test repo."""
    if files:
        for name, content in files.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
    subprocess.run(["git", "add", "."], cwd=str(root), capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", message, "--allow-empty"],
        cwd=str(root), capture_output=True, env=GIT_ENV,
    )


class TestAnalyzeHistory(unittest.TestCase):
    """Test git history analysis."""

    def test_not_git_repo(self):
        """Non-git directory returns error."""
        with TempExtension({"myext.c": MINIMAL_EXTENSION}) as root:
            result = history.analyze([str(root)])
            self.assertIn("error", result)

    def test_basic_history_analysis(self):
        """Basic git history analysis works."""
        with TempExtension({"myext.c": MINIMAL_EXTENSION}, init_git=True) as root:
            v2 = MINIMAL_EXTENSION.replace('"hello"', '"world"')
            _make_commit(root, "fix: correct greeting string",
                         {"myext.c": v2})
            _make_commit(root, "add: new feature",
                         {"myext.c": v2 + "\n/* new */\n"})

            result = history.analyze([str(root), "--last", "10"])
            self.assertNotIn("error", result)
            self.assertGreaterEqual(result["summary"]["total_commits"], 2)
            self.assertIn("file_churn", result)
            self.assertIn("recent_fixes", result)

    def test_commit_classification(self):
        """Commits are classified correctly."""
        self.assertEqual(history.classify_commit("fix: null pointer crash"), "fix")
        self.assertEqual(history.classify_commit("add: new module"), "feature")
        self.assertEqual(history.classify_commit("refactor: simplify init"), "refactor")
        self.assertEqual(history.classify_commit("update docs"), "docs")
        self.assertEqual(history.classify_commit("bump version"), "chore")
        self.assertEqual(history.classify_commit("some random change"), "unknown")

    def test_c_function_boundaries(self):
        """Tree-sitter-based C function boundary detection works."""
        with TempExtension({"myext.c": MINIMAL_EXTENSION}) as root:
            boundaries = history.get_function_boundaries(root / "myext.c")
            names = [b["name"] for b in boundaries]
            self.assertIn("myext_hello", names)
            self.assertIn("PyInit_myext", names)

    def test_empty_repo(self):
        """Empty repo with no extra commits handled gracefully."""
        with TempExtension({"myext.c": MINIMAL_EXTENSION}, init_git=True) as root:
            result = history.analyze([str(root), "--last", "10"])
            self.assertNotIn("error", result)
            self.assertGreaterEqual(result["summary"]["total_commits"], 1)

    def test_output_structure(self):
        """Output has expected top-level fields."""
        with TempExtension({"myext.c": MINIMAL_EXTENSION}, init_git=True) as root:
            result = history.analyze([str(root), "--last", "5"])
            self.assertIn("project_root", result)
            self.assertIn("scan_root", result)
            self.assertIn("time_range", result)
            self.assertIn("summary", result)
            self.assertIn("file_churn", result)
            self.assertTrue(
                "function_churn" in result or "function_churn_note" in result)

    def test_parse_git_log_well_formed(self):
        """parse_git_log handles well-formed multi-commit log."""
        lines = [
            "COMMIT:abc123|2025-03-01T00:00:00+00:00|Alice|fix: null check\n",
            "5\t2\tsrc/myext.c\n",
            "COMMIT:def456|2025-03-02T00:00:00+00:00|Bob|add: feature\n",
            "10\t0\tsrc/myext.c\n",
            "3\t1\tsrc/util.c\n",
        ]
        commits, file_stats = history.parse_git_log(lines, max_commits=100)
        self.assertEqual(len(commits), 2)
        self.assertEqual(commits[0]["hash"], "abc123")
        self.assertEqual(commits[0]["type"], "fix")
        self.assertEqual(commits[1]["hash"], "def456")
        self.assertEqual(len(commits[1]["files"]), 2)
        files = {fs["file"] for fs in file_stats}
        self.assertIn("src/myext.c", files)

    def test_parse_git_log_empty(self):
        """parse_git_log handles empty input."""
        commits, file_stats = history.parse_git_log([], max_commits=100)
        self.assertEqual(commits, [])
        self.assertEqual(file_stats, [])

    def test_workers_arg_parsed(self):
        """--workers N is parsed into args['workers']."""
        args = history.parse_args(["--workers", "16", "some/path"])
        self.assertEqual(args["workers"], 16)
        self.assertEqual(args["path"], "some/path")

    def test_workers_default(self):
        """Default workers count is 8."""
        args = history.parse_args([])
        self.assertEqual(args["workers"], 8)

    def test_workers_invalid_value(self):
        """Non-integer --workers triggers SystemExit."""
        with self.assertRaises(SystemExit):
            history.parse_args(["--workers", "abc"])

    def test_analyze_with_workers_smoke(self):
        """analyze runs with --workers and returns without hanging."""
        with TempExtension({"myext.c": MINIMAL_EXTENSION}, init_git=True) as root:
            _make_commit(root, "fix: thing", {"myext.c": MINIMAL_EXTENSION + "\n"})
            result = history.analyze(
                [str(root), "--last", "5", "--workers", "2"]
            )
            self.assertNotIn("error", result)
            self.assertIn("summary", result)

    def test_parse_git_log_binary_file(self):
        """parse_git_log handles binary file lines (added/removed are '-')."""
        lines = [
            "COMMIT:abc123|2025-03-01T00:00:00+00:00|Alice|add: binary\n",
            "-\t-\tdata/image.png\n",
            "5\t0\tsrc/main.c\n",
        ]
        commits, file_stats = history.parse_git_log(lines, max_commits=100)
        self.assertEqual(len(commits), 1)
        self.assertEqual(len(commits[0]["files"]), 2)
        binary_stat = [s for s in commits[0]["stats"]
                       if s["file"] == "data/image.png"][0]
        self.assertEqual(binary_stat["added"], 0)
        self.assertEqual(binary_stat["removed"], 0)


def _latin1_repo(testcase):
    """A one-commit git repo whose diff payload is not valid UTF-8."""
    import shutil
    import tempfile
    from pathlib import Path

    tmpdir = tempfile.mkdtemp(prefix="cext_latin1_")
    testcase.addCleanup(shutil.rmtree, tmpdir, True)
    root = Path(tmpdir)
    # git never transcodes diff payload, so latin-1 bytes in file *content* are
    # what actually reach the decoder.
    (root / "mod.c").write_bytes(
        b"/* Alejandro L\xf3pez-Ortiz */\nstatic void f(void) {}\n"
    )
    for args in (
        ["init", "-q"],
        ["config", "user.name", "Test"],
        ["config", "user.email", "test@test.com"],
        ["config", "commit.gpgsign", "false"],
        ["add", "-A"],
        ["commit", "-q", "-m", "gh-1: Fix segfault in listsort"],
    ):
        subprocess.run(
            ["git", *args], cwd=tmpdir, check=True,
            capture_output=True, text=True, errors="replace",
        )
    return root


class TestNonUtf8History(unittest.TestCase):
    """A non-UTF-8 byte anywhere in a diff must not abort the analysis.

    Both git subprocess sites pass errors="replace". Without it, one pre-UTF-8
    commit raises UnicodeDecodeError and takes down the whole run — observed on
    CPython, where a single 2015 commit killed a 9,203-commit analysis.
    """

    def test_strict_decoding_would_have_failed(self):
        # Guard the guard: if this stops raising, the fixture no longer
        # exercises the bug and the tests below prove nothing.
        root = _latin1_repo(self)
        with self.assertRaises(UnicodeDecodeError):
            subprocess.run(
                ["git", "show", "--format=", "--patch", "HEAD"],
                cwd=str(root), capture_output=True, text=True, check=False,
            )

    def test_run_git_survives_non_utf8_diff(self):
        root = _latin1_repo(self)
        result = history._run_git(
            ["show", "--format=", "--patch", "HEAD"], root,
        )
        self.assertEqual(result.returncode, 0)
        self.assertIn("Alejandro", result.stdout)

    def test_run_git_streaming_survives_non_utf8_diff(self):
        root = _latin1_repo(self)
        proc = history._run_git_streaming(["log", "--patch"], root)
        try:
            text = "".join(proc.stdout)
        finally:
            proc.wait(timeout=10)
            for stream in (proc.stdout, proc.stderr):
                if stream is not None:
                    stream.close()
        self.assertIn("Alejandro", text)


class TestUnknownArguments(unittest.TestCase):
    """An unrecognized flag must not be silently dropped."""

    def test_unknown_flag_is_collected(self):
        args = history.parse_args(["src/", "--months", "420"])
        self.assertIn("--months", args["unknown_args"])
        self.assertEqual(args["days"], 90)

    def test_known_flags_leave_unknown_args_empty(self):
        args = history.parse_args(["src/", "--days", "365"])
        self.assertEqual(args["unknown_args"], [])


if __name__ == "__main__":
    unittest.main()
