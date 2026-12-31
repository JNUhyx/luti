"""Run from the repository root with python -m unittest scripts.test_table_contract."""
import copy
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from scripts.audit_dataset import _flat_table_sample, _interrupted_text, _table_error, audit_items, extract_text
from scripts.weixue_builder import _to_mcp_record, table_to_pt, text_to_pt


class TableContract(unittest.TestCase):
    def setUp(self):
        self.table = table_to_pt([
            ["", "小測 1", "小測 2", "小測 3"],
            ["分數", "50", "65", "90"],
            ["權", "1", "$a$", "6"],
        ], "quiz")
        self.item = {"id": "quiz", "_meta": {"qnum": 1}, "type": "short_answer",
                     "content": [self.table],
                     "exercise": {"item_list": [{"sort": 1, "text": text_to_pt("求 $a$。", "q"),
                                                 "answer": text_to_pt("2", "a"), "analysis": []}]}}

    def audit(self, record=None):
        if record is None:
            record = _to_mcp_record(self.item)
        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(io.StringIO()) as output:
            path = Path(tmp) / "mcp_import.json"
            path.write_text(json.dumps({"list": [record]}), encoding="utf8")
            ok = audit_items("fixture", [self.item], strict_deep=True, mcp_import_path=str(path))
        return ok, output.getvalue()

    def test_blank_and_formula(self):
        self.assertEqual(extract_text(self.table), "\t小測 1\t小測 2\t小測 3\n分數\t50\t65\t90\n權\t1\ta\t6")
        formula = self.table["rows"][2]["cells"][2]["content"][0]["children"][0]
        self.assertEqual(formula["_type"], "latexFormula")
        ok, log = self.audit()
        self.assertTrue(ok, log)
        self.assertIn("questions=1, tables=1", log)

    def test_flat_rows_fail_strict_audit(self):
        for sep in (" | ", "｜", "|"):
            with self.subTest(sep=sep):
                self.item["content"] = text_to_pt(f"分數{sep}50{sep}65\n權{sep}1{sep}$a$", "flat")
                ok, log = self.audit()
                self.assertFalse(ok, log)
                self.assertIn("flat_table=1", log)

    def test_coordinate_rows(self):
        for sep in (" ", "　", "\t"):
            text = f"x{sep}1{sep}3{sep}4\ny{sep}___{sep}___{sep}___"
            self.assertTrue(_flat_table_sample(text_to_pt(text, "xy")))
        self.assertTrue(_flat_table_sample(text_to_pt("x –2.5 0 2.5\ny –1 0 1", "decimal")))
        self.assertIsNone(_flat_table_sample(text_to_pt("x - 2 = -2\ny = 0", "equation")))

    def test_floating_diagram_anchor(self):
        stem = text_to_pt("在圖中，弦", "one", figure="circle.png") + text_to_pt("PR 與弦 QS 相交。", "two")
        self.assertEqual(len(list(_interrupted_text(stem))), 1)
        self.assertFalse(list(_interrupted_text([stem[0], stem[2], stem[1]])))

    def test_math_is_not_a_table(self):
        for math in ("|x| = 2\n|y| = 3", "P(A | B)\nP(B | A)", "$|x|$\n$|y|$"):
            self.assertIsNone(_flat_table_sample(text_to_pt(math, "math")))

    def test_spans_and_trailing_blank(self):
        merged = table_to_pt([["組別", "測量值", ""], ["", "一", "二"], ["甲", "3", ""]],
                             "merged", header_rows=2, spans={(0, 0): (2, 1), (0, 1): (1, 2)})
        self.assertIsNone(_table_error(merged))
        self.assertEqual([len(row["cells"]) for row in merged["rows"]], [2, 2, 3])
        merged["rows"][2]["cells"].pop()
        self.item["content"] = [merged]
        ok, log = self.audit()
        self.assertFalse(ok, log)
        self.assertIn("invalid_table=1", log)

    def test_overlap_and_out_of_range(self):
        self.table["rows"][0]["cells"][1]["rowspan"] = 2
        self.table["rows"][1]["cells"][0]["colspan"] = 2
        self.assertIn("overlapping", _table_error(self.table))
        with self.assertRaises(ValueError):
            table_to_pt([["a", ""]], "bad", spans={(0, 0): (2, 1)})

    def test_export_cannot_lose_or_change_cells(self):
        for content in ([], copy.deepcopy([self.table])):
            if content:
                content[0]["rows"][0]["cells"][0]["content"] = text_to_pt("wrong", "edit")
            record = dict(_to_mcp_record(self.item), content=content)
            ok, log = self.audit(record)
            self.assertFalse(ok, log)
            self.assertIn("table_mismatch=1", log)

    def test_option_requires_both_rich_fields(self):
        opt = {"text": [self.table]}
        self.item["content"] = []
        self.item["exercise"]["item_list"] = [{"options": [opt]}]
        ok, log = self.audit()
        self.assertFalse(ok, log)
        self.assertIn("invalid_table=1", log)
        opt["text_json"] = copy.deepcopy(opt["text"])
        ok, log = self.audit()
        self.assertTrue(ok, log)
        self.assertIn("questions=1, tables=1", log)


if __name__ == "__main__":
    unittest.main()
