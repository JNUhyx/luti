import unittest

from scripts.audit_dataset import extract_text, invalid_analysis_ref


class ProofContract(unittest.TestCase):
    def test_english_references(self):
        proof = "See the analysis for the proof."
        reason = "No. See the analysis for the reasoning."
        for body in ("", "\u200b", proof, "Hence AB = CD.", "(The answer is skipped.)"):
            with self.subTest(body=body):
                self.assertTrue(invalid_analysis_ref(proof, body, "(a) Show that AB = CD."))
        self.assertTrue(invalid_analysis_ref(reason, "No."))
        self.assertFalse(invalid_analysis_ref(reason, "The discriminant is negative."))
        self.assertFalse(invalid_analysis_ref("x = 3. " + proof, "2x = 6, so x = 3."))

    def test_empty_or_circular(self):
        image = extract_text([{"_type": "image", "alt": "diagram"}])
        for body in ("", image, "略。", "（ ）", "______", "詳見解析", "證明見解析。"):
            with self.subTest(body=body):
                self.assertTrue(invalid_analysis_ref("證明見解析。", body))

    def test_repeated_claim(self):
        self.assertTrue(invalid_analysis_ref("證明見解析。", "∴ AB = CD", "(a) 證明 AB = CD。"))
        self.assertTrue(invalid_analysis_ref("否。理由见解析。", "否。"))

    def test_result_and_reason(self):
        self.assertFalse(invalid_analysis_ref("否。", ""))
        self.assertFalse(invalid_analysis_ref("是。理由見解析。", "SSS"))
        self.assertFalse(invalid_analysis_ref("VC = 17 cm。證明見解析。",
                                              "VA² + AC² = VC²，故 VA ⊥ AC。"))
