"""Gate for the labelled scanner benchmark (see tests/benchmark/README.md)."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "benchmark"))

import run_benchmark as bench


class TestBenchmarkMarkers(unittest.TestCase):
    def test_parse_markers(self):
        src = (
            "int x;\n"
            "return NULL;  /* expect: potential_leak_on_error var=first */\n"
            "foo();  /* expect: missing_null_check */\n"
        )
        self.assertEqual(
            bench.parse_markers(src),
            [
                {"line": 2, "type": "potential_leak_on_error", "variable": "first"},
                {"line": 3, "type": "missing_null_check", "variable": None},
            ],
        )

    def test_unknown_marker_option_is_rejected(self):
        with self.assertRaises(bench.CaseError):
            bench.parse_markers("x;  /* expect: some_type colour=red */\n")

    def test_comment_with_suppression_keyword_is_rejected(self):
        source = "/* this is intentional */\nstatic int f(void) { return 0; }\n"
        with self.assertRaises(bench.CaseError):
            bench.lint_case(Path("case.c"), source)

    def test_marker_comment_is_not_a_suppression_keyword(self):
        source = "static int f(void) { return 0; }  /* expect: some_type */\n"
        bench.lint_case(Path("case.c"), source)


_RESULTS = [
    {
        "scanner": "s",
        "case": "s/a.c",
        "true_positives": [],
        "false_positives": ["s/a.c::f::t::v", "s/a.c::f::t::v"],
        "missed": ["s/a.c::g::t::-"],
    }
]


class TestBenchmarkComparison(unittest.TestCase):
    def test_matching_baseline_reports_nothing(self):
        baseline = {
            "false_positives": ["s/a.c::f::t::v", "s/a.c::f::t::v"],
            "missed": ["s/a.c::g::t::-"],
        }
        report = bench.compare_to_baseline(_RESULTS, baseline)
        self.assertFalse(any(report.values()))

    def test_extra_duplicate_counts_as_new(self):
        baseline = {"false_positives": ["s/a.c::f::t::v"], "missed": ["s/a.c::g::t::-"]}
        report = bench.compare_to_baseline(_RESULTS, baseline)
        self.assertEqual(report["new_false_positives"], ["s/a.c::f::t::v"])

    def test_resolved_entry_is_reported_as_fixed(self):
        baseline = {
            "false_positives": ["s/a.c::f::t::v", "s/a.c::f::t::v"],
            "missed": ["s/a.c::g::t::-", "s/a.c::h::t::-"],
        }
        report = bench.compare_to_baseline(_RESULTS, baseline)
        self.assertEqual(report["fixed_missed"], ["s/a.c::h::t::-"])


class TestBenchmarkGate(unittest.TestCase):
    def test_results_match_baseline(self):
        """Fails on a new false positive or miss, or an unrecorded improvement."""
        results = bench.run_all()
        report = bench.compare_to_baseline(results, bench.load_baseline())
        self.assertFalse(
            any(report.values()),
            "\n" + bench.format_report(results, report),
        )


if __name__ == "__main__":
    unittest.main()
