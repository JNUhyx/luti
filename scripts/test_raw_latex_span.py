import unittest
from collections import defaultdict

from scripts.audit_dataset import _scan_pt_blocks


class RawLatexSpan(unittest.TestCase):
    def test_mixed_prose(self):
        out = defaultdict(list)
        children = [{"_type": "span", "text": s} for s in (
            r"\frac{3}{16} and 2\frac{3}{8}", "x^{2}", "L_{1}", r"k\ge 1",
            "$20", "____", "See the analysis for the proof.")]
        children.append({"_type": "latexFormula", "latex": r"\frac{3}{16}"})
        _scan_pt_blocks([{"_type": "block", "children": children}], "Q", "answer", out)
        self.assertEqual([x[2] for x in out["raw_latex_span"]],
                         [c["text"] for c in children[:4]])
