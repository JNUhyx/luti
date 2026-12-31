"""Replay verified text-only errata for 4A after the original part split."""
import copy
from weixue_builder import text_to_pt, to_plain


def apply_reviewed_parts(item, override):
    """Require the verified part count and exact source anchors before replacing text."""
    if not override:
        return
    qid = item["id"]
    parts = item["exercise"]["item_list"]
    if len(parts) != override.get("reviewed_count", len(parts)):
        raise ValueError(f"{qid}: reviewed part count changed")
    if override.get("common_formula_erratum"):
        patch = override["common_formula_erratum"]
        formulas = [c for block in item.get("content", []) for c in block.get("children", [])
                    if c.get("_type") == "latexFormula"]
        targets = [c for c in formulas if c["latex"] == patch["before"]]
        if len(targets) != 1 or not any(c["latex"] == patch["function"] for c in formulas):
            raise ValueError(f"{qid}: unexpected function or condition")
        targets[0]["latex"] = patch["after"]
    for i, part in enumerate(parts):
        spec = override.get("whole") or override.get("parts", {}).get(chr(97 + i), {})
        if spec.get("reviewed_stem"):
            stem = spec["reviewed_stem"]
            if any(bl.get("_type") != "block" for bl in part["text"]):
                raise ValueError(f"{qid}: cannot overwrite table in stem")
            images = [bl for bl in part["text"] if any(ch.get("_type") == "image" for ch in bl["children"])]
            part["text"] = text_to_pt(stem, f"{qid}-review-stem-{i}") + images
            part["search_text"] = part["plain_text"] = to_plain(stem)
        if spec.get("reviewed_analysis"):
            if any(block.get("_type") != "block" or
                   any(c.get("_type") not in ("span", "latexFormula") for c in block.get("children", []))
                   for block in part.get("analysis") or []):
                raise ValueError(f"{qid}: cannot replace a table or image with text")
            part["analysis"] = text_to_pt(spec["reviewed_analysis"], f"{qid}-review-sol-{i}")
        if spec.get("remove_prefix"):
            prefix = spec["remove_prefix"]
            first = part["text"][0]["children"][0]
            for obj, key in ((part, "plain_text"), (part, "search_text"), (first, "text")):
                if not obj[key].startswith(prefix):
                    raise ValueError(f"{qid}: unexpected label in part {i + 1}")
                obj[key] = obj[key][len(prefix):]
        if spec.get("option_erratum"):
            patch = spec["option_erratum"]
            option = part["options"][ord(patch["letter"]) - ord("A")]
            if option.get("search_text") != patch["before"] or not option["is_right"]:
                raise ValueError(f"{qid}: unexpected original choice")
            option["text"] = text_to_pt(patch["after"], f"{qid}-review-option-{i}")
            option["text_json"] = copy.deepcopy(option["text"])
            option["search_text"] = patch["after"]
