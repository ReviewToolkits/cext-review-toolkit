"""Tests for the generated, versioned ownership rules."""

import json
import shutil
import tempfile
import unittest
from pathlib import Path

from helpers import import_script

gen = import_script("generate_ownership_rules")
rules_mod = import_script("ownership_rules")

_DATA_DIR = (
    Path(__file__).resolve().parent.parent / "plugins" / "cext-review-toolkit" / "data"
)

_SAMPLE = """\
# comment

PyThing_New:PyObject*::+1:
PyThing_New:int:size::
PyThing_New:PyObject*:owner:0:keep: a colon in the comment

PyThing_Count:Py_ssize_t:::
PyThing_Count:PyObject*:thing:0:
"""


class TestParseRefcounts(unittest.TestCase):
    def test_blocks_become_return_and_params(self):
        apis = gen.parse_refcounts(_SAMPLE)
        self.assertEqual(set(apis), {"PyThing_New", "PyThing_Count"})
        new = apis["PyThing_New"]
        self.assertEqual(new["return"], {"type": "PyObject*", "refcount": "+1"})
        self.assertEqual([p["name"] for p in new["params"]], ["size", "owner"])
        self.assertEqual(new["params"][1]["comment"], "keep: a colon in the comment")

    def test_name_correction_moves_a_line_to_its_function(self):
        text = "PyA:int:::\nPyB:PyObject*:x:0:\n\nPyB:int:::\n"
        with self.assertRaises(gen.GenerationError):
            gen.parse_refcounts(text)
        apis = gen.parse_refcounts(text, {2: ("PyB", "PyA")})
        self.assertEqual([p["name"] for p in apis["PyA"]["params"]], ["x"])
        self.assertEqual(apis["PyB"]["params"], [])

    def test_correction_that_no_longer_matches_is_an_error(self):
        text = "PyA:int:::\nPyA:PyObject*:x:0:\n"
        with self.assertRaisesRegex(gen.GenerationError, "expects 'PyB'"):
            gen.parse_refcounts(text, {2: ("PyB", "PyA")})
        with self.assertRaisesRegex(gen.GenerationError, "past the end"):
            gen.parse_refcounts(text, {9: ("PyA", "PyA")})

    def test_block_must_start_with_a_return_line(self):
        with self.assertRaisesRegex(gen.GenerationError, "not a return line"):
            gen.parse_refcounts("PyA:PyObject*:x:0:\n")

    def test_function_in_two_blocks_is_an_error(self):
        text = "PyA:int:::\n\nPyB:int:::\n\nPyA:int:::\n"
        with self.assertRaisesRegex(gen.GenerationError, "two separate blocks"):
            gen.parse_refcounts(text)


class TestGeneratedFile(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rules = rules_mod.load_ownership_rules()

    def _variant(self, name, version):
        for variant in self.rules["apis"][name]["variants"]:
            if version in variant["versions"]:
                return variant
        self.fail(f"{name} has no rule for {version}")

    def test_committed_file_is_up_to_date(self):
        expected = gen.render(gen.build_rules())
        actual = (_DATA_DIR / "ownership_rules.json").read_text(encoding="utf-8")
        self.assertEqual(
            actual,
            expected,
            "run scripts/generate_ownership_rules.py and commit the result",
        )

    def test_sources_record_where_the_data_came_from(self):
        self.assertEqual(
            [s["version"] for s in self.rules["sources"]],
            ["3.13", "3.14", "3.15", "main"],
        )
        for source in self.rules["sources"]:
            self.assertEqual(len(source["commit"]), 40)
            self.assertEqual(len(source["sha256"]), 64)

    def test_return_ownership(self):
        new = self._variant("PyList_New", "3.14")
        self.assertEqual(new["return"]["ownership"], "new")
        self.assertEqual(new["failure"]["value"], "NULL")
        self.assertEqual(
            self._variant("PyList_GetItem", "3.14")["return"]["ownership"], "borrowed"
        )

    def test_always_null_and_void_returns(self):
        fmt = self._variant("PyErr_Format", "3.14")
        self.assertEqual(fmt["return"]["ownership"], "always_null")
        # Listed as a new reference in the hand-written table; it never is.
        self.assertNotIn(
            "PyErr_Format", rules_mod.flat_list(self.rules, "new_ref_apis")
        )
        macro = self._variant("PyList_SET_ITEM", "3.14")
        self.assertEqual(macro["return"]["type"], "void")
        self.assertEqual(macro["failure"]["value"], "none")
        # Listed as returning a borrowed reference in the hand-written table.
        self.assertNotIn(
            "PyList_SET_ITEM", rules_mod.flat_list(self.rules, "borrowed_ref_apis")
        )

    def test_reference_transfer_rules(self):
        def transfers(name):
            return {
                p["name"]: p["transfer"]
                for p in self._variant(name, "3.14")["params"]
                if "transfer" in p
            }

        self.assertEqual(transfers("PyList_SetItem"), {"item": "steals"})
        self.assertEqual(transfers("PyTuple_SET_ITEM"), {"o": "steals"})
        self.assertEqual(
            transfers("PyModule_AddObject"), {"value": "steals_on_success"}
        )
        # refcounts.dat has +1 for this argument; it does not mean "steals".
        value = next(
            p
            for p in self._variant("PyModule_AddObject", "3.14")["params"]
            if p["name"] == "value"
        )
        self.assertEqual(value["refcount"], "+1")

    def test_steals_that_refcounts_dat_gets_wrong(self):
        stolen = rules_mod.flat_list(self.rules, "steal_ref_apis")
        for name in (
            "PyErr_SetRaisedException",
            "PyErr_Restore",
            "PyException_SetCause",
            "PyException_SetContext",
            "PyStructSequence_SetItem",
            "PyStructSequence_SET_ITEM",
            "PyBytes_ConcatAndDel",
            "PyUnicode_AppendAndDel",
            "PyCell_SET",
        ):
            self.assertIn(name, stolen)
            self.assertTrue({"3.14", "3.15", "main"} <= set(stolen[name]), name)

    def test_override_can_name_several_parameters(self):
        restore = self._variant("PyErr_Restore", "3.14")
        self.assertEqual(
            {p["name"]: p.get("transfer") for p in restore["params"]},
            {"type": "steals", "value": "steals", "traceback": "steals"},
        )
        # refcounts.dat only says "decrefs" for them; that is kept as it is.
        self.assertEqual({p["effect"] for p in restore["params"]}, {"decrefs"})

    def test_every_override_cites_a_source(self):
        overrides = json.loads(
            (_DATA_DIR / "ownership_overrides.json").read_text(encoding="utf-8")
        )
        for rule in overrides["rules"]:
            self.assertTrue(rule["source"].startswith("https://"), rule["api"])
            self.assertTrue(rule["note"], rule["api"])

    def test_typed_object_pointers_are_objects(self):
        code = self._variant("PyCode_New", "3.14")
        self.assertEqual(code["return"]["type"], "PyCodeObject*")
        self.assertEqual(code["return"]["ownership"], "new")
        self.assertIn("PyCode_New", rules_mod.flat_list(self.rules, "new_ref_apis"))
        new_var = self._variant("_PyObject_NewVar", "3.14")
        self.assertEqual(new_var["return"]["ownership"], "new")
        effects = {
            p["type"]: p["effect"]
            for name in ("PyType_GetModule", "PyFrame_GetCode", "PyObject_InitVar")
            for p in self._variant(name, "3.14")["params"]
        }
        for type_ in ("PyTypeObject*", "PyFrameObject*", "PyVarObject*"):
            self.assertNotEqual(effects[type_], "not_object", type_)

    def test_type_spelling_with_a_space_is_still_an_object(self):
        exc = self._variant("PyErr_SetRaisedException", "3.14")
        self.assertEqual(exc["params"][0]["type"], "PyObject *")
        self.assertEqual(exc["params"][0]["effect"], "borrows")

    def test_non_object_pointers_stay_non_objects(self):
        pair = self._variant("PyBytes_Concat", "3.14")["params"][0]
        self.assertEqual(pair["type"], "PyObject**")
        self.assertEqual(pair["effect"], "not_object")

    def test_failure_without_exception(self):
        silent = rules_mod.flat_list(self.rules, "fails_without_exception_apis")
        self.assertEqual(
            sorted(silent),
            [
                "PyDict_GetItem",
                "PyDict_GetItemString",
                "PyDict_GetItemWithError",
                "PyImport_GetModule",
                "PyIter_Next",
                "PySys_GetObject",
            ],
        )

    def test_mislabelled_upstream_lines_are_corrected(self):
        for version in ("3.15", "main"):
            exec_ = self._variant("PyModule_Exec", version)
            self.assertEqual([p["name"] for p in exec_["params"]], ["module"])
            self.assertEqual(
                [
                    p["name"]
                    for p in self._variant("PyModule_ExecDef", version)["params"]
                ],
                ["module", "def"],
            )
            self.assertEqual(
                [
                    p["name"]
                    for p in self._variant("PyModule_GetStateSize", version)["params"]
                ],
                ["module", "result"],
            )
            self.assertEqual(
                [
                    p["name"]
                    for p in self._variant("PyModule_GetToken", version)["params"]
                ],
                ["module", "result"],
            )

    def test_rules_are_stored_once_with_their_versions(self):
        weakref = self.rules["apis"]["PyWeakref_GetObject"]["variants"]
        self.assertEqual(len(weakref), 1)
        self.assertEqual(weakref[0]["versions"], ["3.13", "3.14"])


class TestFlatLists(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rules = rules_mod.load_ownership_rules()

    def test_union_is_tagged_with_versions(self):
        borrowed = rules_mod.flat_list(self.rules, "borrowed_ref_apis")
        self.assertEqual(borrowed["PyWeakref_GetObject"], ["3.13", "3.14"])
        self.assertEqual(borrowed["PyList_GetItem"], ["3.13", "3.14", "3.15", "main"])

    def test_one_version(self):
        in_315 = rules_mod.flat_list(self.rules, "borrowed_ref_apis", ["3.15"])
        in_314 = rules_mod.flat_list(self.rules, "borrowed_ref_apis", ["3.14"])
        self.assertIn("PyWeakref_GetObject", in_314)
        self.assertNotIn("PyWeakref_GetObject", in_315)
        self.assertEqual(in_315["PyList_GetItem"], ["3.15"])

    def test_unknown_version(self):
        with self.assertRaisesRegex(ValueError, "3.12"):
            rules_mod.flat_list(self.rules, "new_ref_apis", ["3.12"])
        with self.assertRaises(ValueError):
            rules_mod.flat_list(self.rules, "new_ref_apis", ["3.14", "3.9"])

    def test_unknown_kind(self):
        with self.assertRaises(ValueError):
            rules_mod.flat_list(self.rules, "nonsense")


class TestCompareWithHandWrittenTables(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rules = rules_mod.load_ownership_rules()
        cls.tables = json.loads(
            (_DATA_DIR / "api_tables.json").read_text(encoding="utf-8")
        )
        cls.report = gen.compare_with_api_tables(cls.rules, cls.tables)

    def test_wrong_entries_are_reported(self):
        self.assertIn("PyErr_Format", self.report["new_ref_apis"]["wrong"])
        self.assertIn("PyList_SET_ITEM", self.report["borrowed_ref_apis"]["wrong"])
        self.assertIn("PyTuple_SET_ITEM", self.report["borrowed_ref_apis"]["wrong"])

    def test_stolen_references_agree_with_the_hand_written_list(self):
        self.assertEqual(self.report["steal_ref_apis"]["wrong"], {})
        self.assertEqual(
            self.report["steal_ref_apis"]["missing_from_hand_list"][:1],
            ["PyBytes_ConcatAndDel"],
        )

    def test_typed_pointer_returns_are_no_longer_reported_as_wrong(self):
        self.assertNotIn("PyCode_New", self.report["new_ref_apis"]["wrong"])

    def test_missing_entries_are_reported(self):
        self.assertIn(
            "PyObject_GetIter", self.report["new_ref_apis"]["missing_from_hand_list"]
        )

    def test_names_outside_the_vendored_data_are_reported(self):
        self.assertIn(
            "PyObject_Vectorcall", self.report["new_ref_apis"]["not_in_vendored_data"]
        )


class TestGeneratorSafetyChecks(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.sources = self.tmp / "refcounts"
        shutil.copytree(_DATA_DIR / "sources" / "refcounts", self.sources)
        self.overrides = self.tmp / "ownership_overrides.json"
        shutil.copy(_DATA_DIR / "ownership_overrides.json", self.overrides)

    def test_changed_source_file_is_rejected(self):
        with open(self.sources / "3.14.dat", "a", encoding="utf-8") as f:
            f.write("\nPyExtra_New:PyObject*::+1:\n")
        with self.assertRaisesRegex(gen.GenerationError, "sha256"):
            gen.build_rules(self.sources, self.overrides)

    def test_override_for_unknown_api_is_rejected(self):
        data = json.loads(self.overrides.read_text(encoding="utf-8"))
        data["rules"].append(
            {
                "api": "PyNot_There",
                "failure": {"without_exception": True},
                "source": "x",
                "note": "x",
            }
        )
        self.overrides.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaisesRegex(gen.GenerationError, "not in any vendored file"):
            gen.build_rules(self.sources, self.overrides)

    def test_override_for_unknown_parameter_is_rejected(self):
        data = json.loads(self.overrides.read_text(encoding="utf-8"))
        data["rules"][-1]["param"] = "nonexistent"
        self.overrides.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaisesRegex(gen.GenerationError, "no parameter"):
            gen.build_rules(self.sources, self.overrides)

    def test_override_without_a_source_is_rejected(self):
        data = json.loads(self.overrides.read_text(encoding="utf-8"))
        del data["rules"][0]["source"]
        self.overrides.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaisesRegex(gen.GenerationError, "missing 'source'"):
            gen.build_rules(self.sources, self.overrides)

    def test_generation_is_repeatable(self):
        first = gen.render(gen.build_rules(self.sources, self.overrides))
        second = gen.render(gen.build_rules(self.sources, self.overrides))
        self.assertEqual(first, second)


if __name__ == "__main__":
    unittest.main()
