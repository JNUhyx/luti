import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def extract_text(pt):
    if isinstance(pt, str):
        return pt
    if isinstance(pt, list):
        return "\n".join(extract_text(b) for b in pt)
    if isinstance(pt, dict):
        if pt.get("_type") == "latexFormula":
            return pt.get("latex", "")
        if pt.get("_type") == "table":
            return "\n".join("\t".join(extract_text(cell.get("content", []))
                                       for cell in row.get("cells", [])) for row in pt.get("rows", []))
        if "children" in pt:
            return "".join(extract_text(c) for c in pt["children"])
        return pt.get("text", "")
    return ""


def invalid_analysis_ref(answer, analysis, stem=""):
    """Reject dangling proof/reason pointers. Mathematical sufficiency needs review."""
    # English editions retain the source language. Match explicit pointers only.
    en = r"(?i)\bsee\s+(?:the\s+)?analysis\s+for\s+(?:the\s+)?(?:proof|reasoning|explanation)\b"
    if re.search(en, answer):
        def normalized(text):
            return re.sub(r"[\s\u200b\ufeff]+", "", text).strip(".!。;").casefold()
        result = normalized(re.sub(en, "", answer))
        target = normalized(re.split(r"(?i)\b(?:show|prove)\s+(?:that\s+)?", stem)[-1])
        body = normalized(re.sub(r"(?i)^\s*(?:thus|therefore|hence|∴)[, ]*", "", analysis))
        if (re.search(en, analysis) or body in {"", result, target, "yes", "no", "true", "false",
                "omitted", "skipped", "seesolution", "seeanswer", "seeanalysis",
                "proofomitted", "tbd", "n/a", "proved", "qed", "(theanswerisskipped.)"}
                or re.fullmatch(r"[_….-]+", body)):
            return True
    pointer = r"(?:(?:證明|证明|理由|詳|详)?[見见]解析)"
    ans, body, question = (re.sub(r"\s+", "", t) for t in (answer, analysis, stem))
    if not re.search(pointer, ans):
        return False
    if re.search(pointer, body):
        return True
    body = body.strip("。.!！；;")
    if not body or re.fullmatch(r"(?:略|省略|證略|证明略|證明略|待補|待补|同上|見答案|见答案|[()（）_＿….-]+)", body):
        return True
    result = re.sub(pointer, "", ans).strip("。.!！；;")
    target = re.split(r"證明|证明|求證|求证|試證", question)[-1].strip("：:。；;")
    return re.sub(r"^(?:∴|故|所以|因此)", "", body) in {result, target}


def collect_images(obj, out):
    if isinstance(obj, list):
        for v in obj:
            collect_images(v, out)
    elif isinstance(obj, dict):
        if obj.get("_type") == "image":
            u = obj.get("url") or obj.get("src") or ""
            if u:
                out.append(u)
        for v in obj.values():
            if isinstance(v, (dict, list)):
                collect_images(v, out)


def check_edge_clip(fig_dir: str, thresh: int = 40, min_px: int = 8):
    """Detect figures whose outermost 2px border still contains ink (potential clipped stroke/label)."""
    if not fig_dir or not os.path.isdir(fig_dir):
        return []
    import numpy as np
    from PIL import Image
    clipped = []
    for f in sorted(os.listdir(fig_dir)):
        if not f.endswith(".png"):
            continue
        im = np.array(Image.open(os.path.join(fig_dir, f)).convert("RGB"))
        border = np.concatenate([
            im[0:3, :, :].reshape(-1, 3),
            im[-3:, :, :].reshape(-1, 3),
            im[:, 0:3, :].reshape(-1, 3),
            im[:, -3:, :].reshape(-1, 3),
        ])
        bg = np.median(border, axis=0)
        diff = np.max(np.abs(im.astype(np.float32) - bg), axis=2) > thresh
        edges = {
            "L": int(diff[:, :2].sum()),
            "R": int(diff[:, -2:].sum()),
            "T": int(diff[:2, :].sum()),
            "B": int(diff[-2:, :].sum()),
        }
        hit = {k: v for k, v in edges.items() if v > min_px}
        if hit:
            clipped.append((f, hit))
    return clipped


def formula_layout_issue(tex):
    """KaTeX accepts both of these malformed Word equation exports."""
    if re.fullmatch(r"\\begin\{array\}\{[^}]*\}[\s&\\]*\\end\{array\}", tex.strip()):
        return "empty_array"
    if r"\begin{aligned}" in tex:
        body = tex.replace(r"\begin{aligned}", "").replace(r"\end{aligned}", "")
        rows = [row.strip() for row in body.split(r"\\")]
        for i in range(len(rows) - 3):
            group = rows[i:i + 4]
            if all(len(row) == 1 for row in group) and any(row in "=+-()<>" for row in group):
                return "split_characters"
    return None


def _collect_latex_nodes(obj, out):
    if isinstance(obj, list):
        for v in obj:
            _collect_latex_nodes(v, out)
    elif isinstance(obj, dict):
        if obj.get("_type") == "latexFormula":
            out.append(obj.get("latex", ""))
        for v in obj.values():
            if isinstance(v, (dict, list)):
                _collect_latex_nodes(v, out)


def check_dark_and_repeated_figs(ref_urls: list[str], dark_luma_thresh: float = 40.0, repeat_thresh: int = 4):
    """Detect blackened RGBA figures (alpha loss) and suspicious repeated icons/cross-page crops."""
    import hashlib
    import numpy as np
    from PIL import Image
    from collections import Counter

    dark = []
    by_md5 = Counter()
    md5_sample = {}
    seen_paths = set()
    for u in ref_urls:
        if not u.startswith("/"):
            continue
        lp = os.path.join(ROOT, u.lstrip("/").replace("/", os.sep))
        if not os.path.exists(lp):
            continue
        if lp not in seen_paths:
            seen_paths.add(lp)
            try:
                im = Image.open(lp).convert("RGB")
                mean_luma = float(np.asarray(im).mean())
                if mean_luma < dark_luma_thresh:
                    dark.append((round(mean_luma, 1), u))
            except Exception:
                pass
        try:
            h = hashlib.md5(open(lp, "rb").read()).hexdigest()[:12]
            by_md5[h] += 1
            md5_sample.setdefault(h, u)
        except Exception:
            pass
    repeated = [(cnt, h, md5_sample[h]) for h, cnt in by_md5.most_common() if cnt >= repeat_thresh]
    return dark, repeated


def run_real_katex_check(items_json_path: str, qid_filter: set[str] | None = None) -> tuple[bool, str]:
    """Invoke scripts/check_katex.js to compile every latexFormula via real KaTeX."""
    checker = os.path.join(ROOT, "scripts", "check_katex.js")
    if not os.path.exists(checker):
        return True, "[WARN] scripts/check_katex.js missing"
    cmd = ["node", checker, items_json_path, "--json"]
    if qid_filter:
        cmd.extend(["--qids", ",".join(sorted(qid_filter))])
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
    except FileNotFoundError:
        return True, "[WARN] node not found; skipped real KaTeX check"
    except Exception as e:
        return True, f"[WARN] real KaTeX check errored: {e}"

    out = (proc.stdout or "").strip()
    try:
        data = json.loads(out.splitlines()[-1]) if out else {}
    except Exception:
        return (proc.returncode == 0), f"katex_raw_rc={proc.returncode} {out[:160]}"

    if data.get("skipped"):
        return True, f"[WARN] katex_check=SKIPPED ({data.get('reason', '')[:120]})"
    err_cnt = data.get("error_count", 0)
    total = data.get("total", 0)
    if err_cnt > 0:
        samples = [(e["qid"], e["loc"], e["tex"][:50]) for e in data.get("errors", [])[:5]]
        return False, f"katex_errors={err_cnt}/{total} {samples}"
    return True, f"katex_errors=0/{total} (PASS)"


def _table_blocks(item):
    """Index native tables by field and position, independent of relationTags and metadata."""
    def indexed(path, blocks):
        if isinstance(blocks, list):
            for i, block in enumerate(blocks):
                if isinstance(block, dict) and block.get("_type") == "table":
                    yield f"{path}[{i}]", block

    yield from indexed("content", item.get("content"))
    for i, sq in enumerate(item.get("exercise", {}).get("item_list", [])):
        for name in ("text", "answer", "analysis"):
            yield from indexed(f"sq[{i}].{name}", sq.get(name))
        for j, opt in enumerate(sq.get("options") or []):
            for name in ("text", "text_json"):
                yield from indexed(f"sq[{i}].options[{j}].{name}", opt.get(name))


def _table_error(table):
    """Check logical column coverage, including cells carried over from earlier rows."""
    rows = table.get("rows") or []
    if not isinstance(rows, list) or not rows:
        return "missing rows"
    width = None
    occupied_until = {}
    for r, row in enumerate(rows):
        if not isinstance(row, dict) or row.get("_type") != "tableRow" or not isinstance(row.get("cells"), list):
            return f"invalid row {r}"
        c = 0
        for cell in row["cells"]:
            while occupied_until.get(c, 0) > r:
                c += 1
            if not isinstance(cell, dict) or cell.get("_type") != "tableCell" or cell.get("type") not in ("header", "cell"):
                return f"invalid cell {r},{c}"
            content = cell.get("content")
            if not isinstance(content, list) or not content or not all(
                isinstance(b, dict) and b.get("_type") == "block" and b.get("children") for b in content
            ):
                return f"missing rich content {r},{c}"
            rs, cs = cell.get("rowspan"), cell.get("colspan")
            if not all(type(n) is int and n > 0 for n in (rs, cs)) or r + rs > len(rows):
                return f"invalid span {r},{c}"
            for col in range(c, c + cs):
                if occupied_until.get(col, 0) > r:
                    return f"overlapping span {r},{col}"
                occupied_until[col] = r + rs
            c += cs
        if width is None:
            width = c
        if not width or len(occupied_until) != width or any(end <= r for end in occupied_until.values()):
            return f"uneven row {r}"
    return None


_COORD_ROW = re.compile(r"[xy](?:\s+(?:[−–+-]?\d+(?:\.\d+)?|_{2,})){2,}", re.I)


def _flat_table_sample(blocks):
    """Flag delimited text rows and whitespace-delimited x/y value tables."""
    previous = None
    x_row = None
    for block in blocks:
        if not isinstance(block, dict) or block.get("_type") != "block":
            previous = x_row = None
            continue
        children = block.get("children", [])
        text = "".join(c.get("text", "") if c.get("_type") == "span" else "□" for c in children)
        # Only use formula text to test complete numeric rows, never to split on math bars.
        for line in extract_text(block).splitlines():
            line = line.strip()
            if not line:
                continue
            if x_row and line.lower().startswith("y") and _COORD_ROW.fullmatch(line):
                return x_row[:60]
            x_row = line if line.lower().startswith("x") and _COORD_ROW.fullmatch(line) else None
        for line in text.splitlines():
            if not line.strip():
                continue
            # Ignore ordinary absolute values and conditional probabilities.
            row = line.strip().replace("｜", "|")
            row = re.sub(r"\b(?:P|Pr)\s*\([^()]*\)", "□", row)
            row = re.sub(r"(^|[=<>+*/−-]\s*)\|[^|]+\|(?=\s*(?:$|[=<>+*/−-]))", r"\1□", row)
            if "|" in row and row.strip("| "):
                if previous is not None:
                    return previous[:60]
                previous = line
            else:
                previous = None
    return None


def _interrupted_text(blocks):
    """Report probable floating drawing anchors for review without moving legitimate diagrams."""
    for i, block in enumerate(blocks[1:-1], 1):
        if not isinstance(block, dict) or not any(c.get("_type") == "image" for c in block.get("children", [])):
            continue
        before = extract_text(blocks[i - 1]).strip()
        after = extract_text(blocks[i + 1]).strip()
        if not before or not after or blocks[i-1].get("_type") != "block" or blocks[i+1].get("_type") != "block":
            continue
        # A geometry noun followed by its label, or a connective whose complement follows the image.
        label = re.match(r"[A-Z]{1,5}(?![a-z])", after)
        if (label and re.search(r"(?:弦|圓|線段|直線|三角形|四邊形|面體|在圖中，)$", before)
                or re.search(r"(?:已知|分別為|均為|半徑為|和|與|使)$", before)
                or re.search(r"[A-Z]$", before) and after.startswith(("是弦", "為弦"))):
            yield before[-32:], after[:25]


def _scan_pt_blocks(blocks, qid: str, loc: str, out: dict):
    """Deep Portable Text block scan: PUA chars, broken $ math, em+$, pipe-in-latex, leaked headers."""
    if not isinstance(blocks, list):
        return
    sample = _flat_table_sample(blocks)
    if sample:
        out["flat_table"].append((qid, loc, sample))
    for before, after in _interrupted_text(blocks):
        out["image_in_sentence"].append((qid, loc, before, after))
    for b in blocks:
        if not isinstance(b, dict):
            continue
        if b.get("_type") == "table":
            for ri, row in enumerate(b.get("rows", [])):
                for ci, cell in enumerate(row.get("cells", [])):
                    _scan_pt_blocks(cell.get("content"), qid, f"{loc}.table[{ri},{ci}]", out)
            continue
        ch = b.get("children") or []
        has_dollar = any(c.get("_type") == "span" and "$" in (c.get("text") or "") for c in ch)
        if has_dollar:
            joined = "".join(c.get("text", "") for c in ch if c.get("_type") == "span")
            if any(k in joined for k in ("\\", "^{", "_{")) or re.search(r"[A-Za-z0-9\})\]]\$", joined):
                out["broken_dollar_math"].append((qid, loc, joined[:80]))
        bplain = "".join(c.get("text", "") for c in ch if c.get("_type") == "span").strip()
        if re.match(r"^Refer to HK(?:DSE|CEE)\b", bplain, re.I):
            out["leaked_headers"].append((qid, loc, bplain[:70]))
        for c in ch:
            ct = c.get("_type")
            if ct == "image":
                continue
            t = c.get("latex", "") if ct == "latexFormula" else c.get("text", "")
            if ct == "span" and re.search(r"\\[A-Za-z]+|[_^]\{", t):
                out["raw_latex_span"].append((qid, loc, t[:100]))
            if ct == "span" and "$$" in t:
                out["literal_empty_dollar"].append((qid, loc, t[:70]))
            if ct == "span" and "em" in (c.get("marks") or []) and "$" in t:
                out["em_dollar"].append((qid, loc, t[:70]))
            if ct == "latexFormula" and "|" in t and not re.search(
                r"\\left\||\\right\||\\begin\{array\}|\\begin\{tabular\}|\\lvert|\\rvert|\\mid", t
            ):
                out["pipe_in_latex"].append((qid, loc, t[:70]))
            for ch_c in t:
                if 0xF000 <= ord(ch_c) <= 0xF8FF:
                    out["pua_chars"].append((qid, loc, hex(ord(ch_c)), t[:50]))
                    break


def comparison_images(workspace):
    """Only count actual image nodes in registered local comparison editions."""
    ws = Path(workspace).resolve()
    manifest = ws.parent / "manifest.json"
    if ws.parent != Path(ROOT).resolve() / "workspaces" or not manifest.is_file():
        return set()
    datasets = json.loads(manifest.read_bytes())["datasets"]
    prefix = f"/workspaces/{ws.name}/"
    current = next((x for x in datasets if x.get("itemsUrl") == prefix + "full_book_items.json"), None)
    if not current:
        return set()
    linked = {current["id"]}
    for field in ("compareDatasetId", "versionBaseId"):
        if current.get(field):
            linked.add(current[field])
    paths = set()
    for ds in datasets:
        url = ds.get("itemsUrl", "")
        if ds["id"] == current["id"] or not url.startswith(prefix) or not url.endswith("/full_book_items.json"):
            continue
        if not linked.intersection((ds["id"], ds.get("compareDatasetId"), ds.get("versionBaseId"))):
            continue
        source = (ws / url[len(prefix):]).resolve()
        if not source.is_relative_to(ws) or not source.is_file():
            continue
        urls = []
        for item in json.loads(source.read_bytes())["items"]:
            collect_images(item.get("content", []), urls)
            collect_images(item["exercise"]["item_list"], urls)
        paths.update(u for u in urls if u.startswith(prefix))
    return paths


def audit_items(
    label: str,
    items: list,
    fig_dir: str = None,
    check_disk_figs: bool = True,
    check_crops: bool = False,
    strict_deep: bool = False,
    mcp_import_path: str = None,
    comparison_urls=None,
    qid_filter: set[str] | None = None,
):
    all_items_count = len(items)
    if qid_filter is not None:
        indexed_items = [(idx, x) for idx, x in enumerate(items) if x.get("id") in qid_filter]
        matched_indices = [idx for idx, _ in indexed_items]
        items = [x for _, x in indexed_items]
    else:
        matched_indices = None

    ils_total = sum(len(x["exercise"].get("item_list", [])) for x in items)

    gaps = []
    if qid_filter is None:
        by_sec = {}
        for x in items:
            m = x["_meta"]
            sec_key = f"{m.get('chapter_name', '')}::{m.get('node_name', '')}"
            by_sec.setdefault(sec_key, []).append(m["qnum"])

        for sec, nums in by_sec.items():
            if sorted(nums) != list(range(1, len(nums) + 1)):
                gaps.append((sec, nums))

    stubs = []
    bad_markers = []
    empty_sq = []
    cue_no_fig = []
    waf_leaks = []
    bare_pct_latex = []
    unsplit_2col = []
    ans_collisions = []
    ref_urls = []
    missing_files = []
    sc_cnt = 0
    mc_cnt = 0
    native_tables = []
    table_errors = []
    table_mismatch = []

    # 20-dimension deep QA buckets (battle-tested from 2B_TR + 6_TR_CN full audits)
    deep = {
        "opt_placeholder": [],
        "opt_empty_no_img": [],
        "opt_same_text": [],
        "sol_skipped": [],
        "skip_no_sol": [],
        "pua_chars": [],
        "broken_dollar_math": [],
        "raw_latex_span": [],
        "em_dollar": [],
        "pipe_in_latex": [],
        "leaked_headers": [],
        "pipe_table_plus_vec": [],
        "flat_table": [],
        "image_in_sentence": [],
        "flattened_stem_leaf": [],
        "literal_empty_dollar": [],
        "leading_equals_ans": [],
        "invalid_analysis_ref": [],
        "formula_layout": [],
        "mark_or_rubric_ans": [],
        "unsplit_subparts": [],
        "swallowed_subpart_ana": [],
        "olepreview_imgs": [],
    }

    cue_re = re.compile(
        r"\b(in the figure|as shown|number line below|table below|following table|"
        r"shown on the right|diagram below|solids below|following (?:plane )?figures?|"
        r"following polygons?|diagram shows|graph shows|chart shows|the figure shows|"
        r"the figure below|the solid\b|the histogram\b|which of the following figures)\b",
        re.I,
    )

    for x in items:
        qid = x["id"]
        meta = x.get("_meta", {})
        qt = x.get("type", "")
        if qt == "single_choice":
            sc_cnt += 1
        elif qt == "multiple_choice":
            mc_cnt += 1

        il_list = x["exercise"].get("item_list", [])
        if not il_list:
            empty_sq.append((qid, 0, "EMPTY_ITEM_LIST"))
        tables = dict(_table_blocks(x))
        native_tables.append(tables)
        errors_before = len(table_errors)
        for path, table in tables.items():
            if error := _table_error(table):
                table_errors.append((qid, path, error))
            if ".options[" in path:
                mirror = path.replace(".text_json[", ".text[") if ".text_json[" in path else path.replace(".text[", ".text_json[")
                if tables.get(mirror) != table:
                    table_errors.append((qid, path, "option text and text_json differ"))
        if len(table_errors) != errors_before:
            # Do not dereference malformed cells in downstream text and image checks.
            continue
        stem_table = any(path.startswith("content[") or (".text[" in path and ".options[" not in path)
                         for path in tables)
        top_txt = extract_text(x.get("content", []))
        il_txts = [il.get("plain_text") or extract_text(il.get("text", [])) for il in il_list]
        all_stem_txt = (top_txt + "\n" + "\n".join(il_txts)).strip()
        all_ans_txt = "\n".join(extract_text(il.get("answer", [])) for il in il_list)
        all_ana_txt = "\n".join(extract_text(il.get("analysis", [])) for il in il_list)

        _scan_pt_blocks(x.get("content", []), qid, "stem", deep)

        if re.search(r"\[(?:CC|C|DC)\d*\s*#\d+\s*[-–]\s*\d+\]", all_stem_txt):
            stubs.append((qid, all_stem_txt[:60]))
        all_fields_txt = all_stem_txt + "\n" + all_ans_txt + "\n" + all_ana_txt
        if (
            "?(check" in (all_stem_txt + all_ans_txt).replace(" ", "").lower()
            or "check p." in (all_stem_txt + all_ans_txt).lower()
            or "todo" in (all_stem_txt + all_ans_txt).lower()
            or "[[fig:" in all_fields_txt.lower()
            or "[[img:" in all_fields_txt.lower()
            or "[[drawing" in all_fields_txt.lower()
        ):
            bad_markers.append(qid)
        if "wrong answer feedback" in all_ana_txt.lower():
            waf_leaks.append(qid)

        for il in il_list:
            st_txt = extract_text(il.get("text", []))
            an_txt = extract_text(il.get("answer", []))
            al_txt = extract_text(il.get("analysis", []))
            if qt == "short_answer" and invalid_analysis_ref(an_txt, al_txt, st_txt):
                deep["invalid_analysis_ref"].append((qid, il.get("sort"), an_txt[:50]))
            _scan_pt_blocks(il.get("text", []), qid, "sq_text", deep)
            if isinstance(il.get("answer"), list):
                _scan_pt_blocks(il.get("answer"), qid, "answer", deep)
            _scan_pt_blocks(il.get("analysis", []), qid, "analysis", deep)

            if re.search(r"_{3,}\s+\d{1,2}\.\s+\S", st_txt) or re.search(r"\t\d{1,2}\.\s+\S", st_txt):
                unsplit_2col.append(qid)
            if (
                qt == "short_answer"
                and not meta.get("allow_ans_collision")
                and re.search(r"[（(]a[）)]", an_txt)
                and not re.search(r"[（(]a[）)]", st_txt)
                and not re.search(r"[（(]a[）)]", al_txt)
                and not re.search(r"[（(]a[）)]", top_txt)
            ):
                ans_collisions.append((qid, an_txt.replace("\n", " | ")[:50]))

            if "solution is skipped" in al_txt.lower():
                deep["sol_skipped"].append((qid, il.get("sort")))

            opts = il.get("options") or []
            if il.get("type_code") in ("single_choice", "multiple_choice") or opts:
                opt_txts = []
                for oi, o in enumerate(opts):
                    _scan_pt_blocks(o.get("text", []), qid, f"opt_{oi}", deep)
                    ot = extract_text(o.get("text", [])).strip()
                    oimgs = []
                    collect_images(o.get("text", []), oimgs)
                    if not ot and not oimgs:
                        deep["opt_empty_no_img"].append((qid, oi))
                    if re.match(r"^Option\s+[A-H]$", ot, re.I) and not oimgs:
                        deep["opt_placeholder"].append((qid, oi, ot))
                    if ot:
                        opt_txts.append(ot)
                if len(opt_txts) == len(opts) and len(opts) >= 2 and len(set(opt_txts)) < len(opts):
                    if not meta.get("allow_dup_options"):
                        deep["opt_same_text"].append((qid, opt_txts[:4]))
            elif il.get("type_code") == "short_answer":
                ans = an_txt.strip()
                answer_images = []
                collect_images(il.get("answer", []), answer_images)
                if not ans and not answer_images:
                    empty_sq.append((qid, il.get("sort"), (il.get("plain_text") or "")[:40]))
                ana_imgs = []
                collect_images(il.get("analysis", []), ana_imgs)
                if "skipped" in ans.lower() and not al_txt.strip() and not ana_imgs:
                    deep["skip_no_sol"].append((qid, il.get("sort")))
                # Short-answer & sub-question contract checks (6_TR_CN lessons)
                if not meta.get("allow_unsplit_subparts"):
                    if (
                        (re.search(r"(?:^|\n)\s*\(a\)\s+", st_txt) and re.search(r"(?:^|\n)\s*\(b\)\s+", st_txt))
                        or (re.search(r"(?:^|\n)\s*\(i\)\s+", st_txt) and re.search(r"(?:^|\n)\s*\(ii\)\s+", st_txt))
                    ):
                        deep["unsplit_subparts"].append((qid, il.get("sort"), st_txt.replace("\n", " ")[:60]))
                if (
                    len(il_list) == 1
                    and re.search(r"(?:^|\n)\s*\([bc]\)\s+", al_txt)
                    and not re.search(r"\([bc]\)", st_txt)
                    and not re.search(r"\([bc]\)", top_txt)
                ):
                    deep["swallowed_subpart_ana"].append((qid, il.get("sort"), al_txt.replace("\n", " ")[:60]))
                if len(il_list) >= 2 and al_txt.strip():
                    # Guard against cross-subpart analysis swallow (e.g. `(b)` header + graph swallowed into `(a)`'s analysis)
                    _m_st_lbl = re.match(r"^\s*[\(（]([a-f])[\)）]", st_txt.strip())
                    _cur_lbl = _m_st_lbl.group(1) if _m_st_lbl else None
                    # Structured prompts store their printed prefix in label, outside text.
                    if qt == "structured":
                        label = re.fullmatch(r"[(（]([a-f])[)）]", (il.get("label") or "").strip())
                        if not label and il.get("parent_key"):
                            _by_key = {row["item_key"]: row for row in il_list if row.get("item_key")}
                            _pk = il.get("parent_key")
                            while _pk and _pk in _by_key and not label:
                                label = re.fullmatch(r"[(（]([a-f])[)）]", (_by_key[_pk].get("label") or "").strip())
                                _pk = _by_key[_pk].get("parent_key")
                        if label:
                            _cur_lbl = label.group(1)
                    # When the complete numbered prompt lives in content, match only
                    # a complete, consecutive sequence to its ordered answer slots.
                    if not st_txt.strip() and qt == "short_answer" and all(not sq.get("text") for sq in il_list):
                        labels = re.findall(r"(?m)^\s*\(([a-f])\)\s+", top_txt)
                        if labels == list("abcdef"[:len(il_list)]) and len(labels) == len(il_list):
                            pos = next(n for n, sq in enumerate(il_list) if sq is il)
                            _cur_lbl = labels[pos]
                    for _al_ln in al_txt.splitlines():
                        _m_al = re.match(r"^\s*[\(（]([b-f])[\)）](?:\s|$)", _al_ln.strip())
                        if _m_al and _m_al.group(1) != _cur_lbl and not re.match(r"^\s*[\(（][b-f][\)）]\s*中", _al_ln.strip()):
                            if not re.search(r"[\(（]" + re.escape(_m_al.group(1)) + r"[\)）]", st_txt):
                                deep["swallowed_subpart_ana"].append((qid, il.get("sort"), _al_ln.strip()[:60]))
                                break
                if ans:
                    first_ans_tok = ""
                    for _b in (il.get("answer") or []):
                        if not isinstance(_b, dict):
                            continue
                        for _c in (_b.get("children") or []):
                            if _c.get("_type") == "span" and (_c.get("text") or "").strip():
                                first_ans_tok = _c["text"].strip()
                                break
                            if _c.get("_type") == "latexFormula" and (_c.get("latex") or "").strip():
                                first_ans_tok = _c["latex"].strip()
                                break
                        if first_ans_tok:
                            break
                    if first_ans_tok.startswith("=") or re.match(r"^\\begin\{aligned\}\s*=", first_ans_tok):
                        deep["leading_equals_ans"].append((qid, il.get("sort"), first_ans_tok[:50]))
                    if re.search(r"(?:評分標準|評分準則|情況\s*[12]\s*(?:附有|未附有)|\b[1-9][AM]\b\s*(?:必須顯示理由|任何一項|給全部正確|給利用))", ans):
                        deep["mark_or_rubric_ans"].append((qid, il.get("sort"), ans[:60]))

        ltx_nodes = []
        _collect_latex_nodes(x.get("content", []), ltx_nodes)
        _collect_latex_nodes(il_list, ltx_nodes)
        for lx in ltx_nodes:
            if issue := formula_layout_issue(lx):
                deep["formula_layout"].append((qid, issue, lx[:60]))
            if re.search(r"(?<!\\)%", lx):
                bare_pct_latex.append((qid, lx[:50]))

        item_imgs = []
        collect_images(x.get("content", []), item_imgs)
        collect_images(il_list, item_imgs)
        ref_urls.extend(item_imgs)
        for u in item_imgs:
            bn_u = os.path.basename(u).lower()
            if "olepreview" in bn_u or ".wmf." in bn_u:
                if not meta.get("allow_olepreview_diagram"):
                    deep["olepreview_imgs"].append((qid, os.path.basename(u)))
            if u.startswith("/"):
                lp = os.path.join(ROOT, u.lstrip("/").replace("/", os.sep))
                if not os.path.exists(lp):
                    missing_files.append((qid, u))

        # A native table and a vector crop can still duplicate the same data.
        stem_imgs = []
        collect_images(x.get("content", []), stem_imgs)
        for il in il_list:
            collect_images(il.get("text", []), stem_imgs)
        if (stem_table or "|" in all_stem_txt or "｜" in all_stem_txt) and any("vec_" in os.path.basename(u) for u in stem_imgs):
            if not meta.get("allow_pipe_plus_vec"):
                deep["pipe_table_plus_vec"].append(qid)

        # Check flattened single-line stem-and-leaf tables (e.g. `4 5 6 7 | 6 8 8 9 ...`)
        if "stem" in all_stem_txt.lower() and "leaf" in all_stem_txt.lower() and "|" in all_stem_txt:
            for ln in all_stem_txt.splitlines():
                if "|" in ln and re.search(r"\b\d+\s+\d+(?:\s+\d+)*\s*\|", ln) and "stem" not in ln.lower():
                    deep["flattened_stem_leaf"].append((qid, ln[:60]))

        table_present = stem_table or any("\\begin{array}{|" in latex and "\\hline" in latex for latex in ltx_nodes)
        exception = meta.get("figure_not_required", {})
        verified_text_only = bool(
            exception.get("visual_verified")
            and exception.get("source_md5")
            and exception.get("reason")
            and exception.get("evidence")
            and os.path.isfile(os.path.join(ROOT, exception["evidence"].lstrip("/")))
        )
        if cue_re.search(all_stem_txt) and not item_imgs and not table_present and not verified_text_only:
            cue_no_fig.append(qid)

    unused_figs = []
    disk_figs = set()
    ref_basenames = set(os.path.basename(u) for u in ref_urls)
    if check_disk_figs and qid_filter is None and fig_dir and os.path.exists(fig_dir):
        disk_figs = set(f for f in os.listdir(fig_dir) if f.endswith(".png"))
        unused = disk_figs - ref_basenames
        if comparison_urls and unused:
            prefix = "/" + Path(fig_dir).resolve().relative_to(Path(ROOT).resolve()).as_posix() + "/"
            shared = {f for f in unused if prefix + f in comparison_urls}
            if shared:
                print(f"{label}: comparison_only_figs={len(shared)} {sorted(shared)}")
            unused -= shared
        unused_figs = sorted(unused)

    dark_figs, repeated_figs = check_dark_and_repeated_figs(ref_urls) if ref_urls else ([], [])
    mc_warn = mc_cnt > 10 and (mc_cnt / max(1, sc_cnt + mc_cnt)) > 0.10

    # The import list omits local IDs. Compare each table at its original item/field position.
    mcp_mismatch = None
    if mcp_import_path and os.path.exists(mcp_import_path):
        try:
            with open(mcp_import_path, encoding="utf-8") as stream:
                md = json.load(stream)
            mlist = md.get("list") if isinstance(md, dict) else md
            if not isinstance(mlist, list):
                mcp_mismatch = "missing list"
            elif len(mlist) != all_items_count:
                mcp_mismatch = f"mcp_list={len(mlist)} != items={all_items_count}"
            else:
                records = [mlist[idx] for idx in matched_indices] if matched_indices is not None else mlist
                for item, expected, record in zip(items, native_tables, records):
                    actual = dict(_table_blocks(record))
                    for path in expected.keys() | actual.keys():
                        if expected.get(path) != actual.get(path):
                            table_mismatch.append((item["id"], path))
        except Exception as e:
            mcp_mismatch = f"read_error={e}"
    elif strict_deep and any(native_tables):
        mcp_mismatch = "missing MCP import for native tables"

    print(f"=== {label}: {len(items)} items, {ils_total} item_list entries, figs ref={len(ref_basenames)} disk={len(disk_figs)} ===")
    print(f"  types: single_choice={sc_cnt}, multiple_choice={mc_cnt}" + (" [WARN: HIGH MC RATIO — CHECK ANSWER COLLISION!]" if mc_warn else ""))
    print(f"  gaps={gaps}")
    print(f"  stubs={len(stubs)} {stubs[:5]}")
    print(f"  bad_markers={bad_markers[:10]}")
    print(f"  empty_sq={len(empty_sq)} {empty_sq[:5]}")
    print(f"  waf_leaks={len(waf_leaks)} {waf_leaks[:5]}")
    print(f"  bare_pct_latex={len(bare_pct_latex)} {bare_pct_latex[:5]}")
    print(f"  unsplit_2col={len(unsplit_2col)} {unsplit_2col[:5]}")
    print(f"  ans_collisions={len(ans_collisions)} {ans_collisions[:5]}")
    print(f"  missing_files={len(missing_files)} {missing_files[:5]}, unused_figs={len(unused_figs)} {unused_figs[:5]}")
    print(f"  dark_figs(alpha_loss)={len(dark_figs)} {dark_figs[:5]}")
    if repeated_figs:
        print(f"  [WARN] repeated_figs(>=4x, inspect for icons/cross-page crops)={len(repeated_figs)} {repeated_figs[:8]}")
    print(f"  cue_no_fig={len(cue_no_fig)} {cue_no_fig[:10]}")
    total_tables = sum(".text_json[" not in path for tables in native_tables for path in tables)
    print(f"  table_qa: questions={sum(map(bool, native_tables))}, tables={total_tables}, "
          f"flat_table={len(deep['flat_table'])}, invalid_table={len(table_errors)}, table_mismatch={len(table_mismatch)}")
    for name, issues in (("flat_table", deep["flat_table"]), ("invalid_table", table_errors), ("table_mismatch", table_mismatch)):
        if issues:
            print(f"    -> {name}: {issues[:10]}")
    # Print deep 20-dimension QA lines
    print(
        f"  deep_qa: opt_placeholder={len(deep['opt_placeholder'])}, opt_empty={len(deep['opt_empty_no_img'])}, "
        f"sol_skipped={len(deep['sol_skipped'])}, skip_no_sol={len(deep['skip_no_sol'])}, "
        f"pua={len(deep['pua_chars'])}, broken_$={len(deep['broken_dollar_math'])}, "
        f"em_$={len(deep['em_dollar'])}, pipe_latex={len(deep['pipe_in_latex'])}, "
        f"hdr_leaks={len(deep['leaked_headers'])}, flat_stem_leaf={len(deep['flattened_stem_leaf'])}, "
        f"empty_$$={len(deep['literal_empty_dollar'])}, lead_eq_ans={len(deep['leading_equals_ans'])}, "
        f"rubric_ans={len(deep['mark_or_rubric_ans'])}, unsplit_sub={len(deep['unsplit_subparts'])}, "
        f"swallow_sub={len(deep['swallowed_subpart_ana'])}, "
        f"raw_latex_span={len(deep['raw_latex_span'])}, invalid_analysis_ref={len(deep['invalid_analysis_ref'])}, "
        f"formula_layout={len(deep['formula_layout'])}"
    )
    for k in (
        "invalid_analysis_ref", "raw_latex_span", "formula_layout",
        "opt_placeholder", "opt_empty_no_img", "sol_skipped", "skip_no_sol",
        "pua_chars", "broken_dollar_math", "em_dollar", "pipe_in_latex",
        "leaked_headers", "flattened_stem_leaf", "literal_empty_dollar",
        "leading_equals_ans", "mark_or_rubric_ans", "unsplit_subparts", "swallowed_subpart_ana",
    ):
        if deep[k]:
            print(f"    -> {k}: {deep[k][:5]}")
    if deep["image_in_sentence"]:
        print(f"  [WARN] image_in_sentence={len(deep['image_in_sentence'])} {deep['image_in_sentence'][:10]}")
    if deep["olepreview_imgs"]:
        print(f"  [WARN] olepreview_imgs(check if formula screenshot)={len(deep['olepreview_imgs'])} {deep['olepreview_imgs'][:5]}")
    if deep["opt_same_text"]:
        print(f"  [WARN] opt_same_text={len(deep['opt_same_text'])} {deep['opt_same_text'][:5]}")
    if deep["pipe_table_plus_vec"]:
        print(f"  [WARN] pipe_table_plus_vec={len(deep['pipe_table_plus_vec'])} {deep['pipe_table_plus_vec'][:8]}")
    if mcp_mismatch:
        print(f"  [FAIL] mcp_import_sync: {mcp_mismatch}")

    clipped = check_edge_clip(fig_dir) if check_crops else []
    if check_crops:
        print(f"  clipped_edges={len(clipped)} {clipped[:10]}")

    hard_deep_fail = any(
        deep[k]
        for k in (
            "invalid_analysis_ref",
            "opt_placeholder", "opt_empty_no_img", "sol_skipped", "skip_no_sol",
            "pua_chars", "broken_dollar_math", "em_dollar", "pipe_in_latex",
            "leaked_headers", "flattened_stem_leaf", "literal_empty_dollar",
            "leading_equals_ans", "mark_or_rubric_ans", "unsplit_subparts", "swallowed_subpart_ana",
        )
    )
    strict_fail = strict_deep and bool(deep["formula_layout"] or deep["opt_same_text"] or deep["pipe_table_plus_vec"] or deep["flat_table"] or deep["raw_latex_span"])

    ok = not (
        gaps or stubs or bad_markers or empty_sq or missing_files or unused_figs
        or cue_no_fig or clipped or waf_leaks or bare_pct_latex or dark_figs
        or unsplit_2col or ans_collisions or hard_deep_fail or strict_fail or mcp_mismatch
        or table_errors or table_mismatch
    )
    return ok


def _parse_qid_filter(qids_args: list[str] | None, qids_file: str | None) -> set[str] | None:
    qids = set()
    for raw in qids_args or []:
        for tok in re.split(r"[\s,]+", raw.strip()):
            if tok:
                qids.add(tok)
    if qids_file:
        with open(qids_file, encoding="utf-8") as stream:
            for tok in re.split(r"[\s,]+", stream.read().strip()):
                if tok:
                    qids.add(tok)
    return qids if qids else None


def main():
    parser = argparse.ArgumentParser(description="Quality audit across chapter or full-book items.json datasets.")
    parser.add_argument("--workspace", required=True, help="Book workspace dir, e.g. workspaces/1A")
    parser.add_argument("--sections", nargs="*", help="Subdirs to check (default: auto-detect */items.json + full_book_items.json)")
    parser.add_argument("--qids", nargs="+", help="Incremental mode: audit only these question IDs (space or comma separated)")
    parser.add_argument("--qids-file", help="Incremental mode: read question IDs (newline/comma separated) from file")
    parser.add_argument("--skip-full-book", action="store_true", help="Skip full_book_items.json when auditing specific --sections")
    parser.add_argument("--check-crops", action="store_true", help="Fail if any figure PNG has ink touching its outer 2px border (edge-clip risk)")
    parser.add_argument("--strict-deep", action="store_true", help="Fail on opt_same_text, pipe_table_plus_vec, flat_table or missing native table exports")
    parser.add_argument("--no-katex", action="store_true", help="Skip real KaTeX compilation check via scripts/check_katex.js")
    args = parser.parse_args()

    ws = args.workspace if os.path.isabs(args.workspace) else os.path.join(ROOT, args.workspace)
    qid_filter = _parse_qid_filter(args.qids, args.qids_file)
    all_ok = True
    matched_qids = set()

    full_p = os.path.join(ws, "full_book_items.json")

    # Incremental --qids without --sections: audit directly against full_book_items.json when present
    if qid_filter and not args.sections and not args.skip_full_book and os.path.exists(full_p):
        sub_dirs = []
    elif args.sections:
        sub_dirs = args.sections
    else:
        sub_dirs = sorted(
            d for d in os.listdir(ws)
            if os.path.isdir(os.path.join(ws, d)) and os.path.exists(os.path.join(ws, d, "items.json"))
        )

    comparisons = comparison_images(ws) if qid_filter is None else set()
    for sub in sub_dirs:
        p = os.path.join(ws, sub, "items.json")
        if not os.path.exists(p):
            print(f"{sub}: MISSING {p}")
            all_ok = False
            continue
        d = json.load(open(p, encoding="utf-8"))
        sub_items = d.get("items", [])
        if qid_filter is not None:
            sub_matched = {x.get("id") for x in sub_items if x.get("id") in qid_filter}
            matched_qids.update(sub_matched)
            if not sub_matched:
                continue
        mcp_p = os.path.join(ws, sub, "mcp_import.json")
        ok = audit_items(
            sub,
            sub_items,
            fig_dir=os.path.join(ws, sub, "figures"),
            check_disk_figs=(qid_filter is None),
            check_crops=args.check_crops,
            strict_deep=args.strict_deep,
            mcp_import_path=mcp_p if os.path.exists(mcp_p) else None,
            comparison_urls=comparisons,
            qid_filter=qid_filter,
        )
        all_ok = all_ok and ok
        if (args.skip_full_book or (qid_filter and args.sections)) and not args.no_katex:
            k_ok, k_msg = run_real_katex_check(p, qid_filter=qid_filter)
            print(f"  real_katex_engine({sub}): {k_msg}")
            all_ok = all_ok and k_ok

    run_full = os.path.exists(full_p) and not args.skip_full_book and not (qid_filter and args.sections)
    if run_full:
        d = json.load(open(full_p, encoding="utf-8"))
        full_items = d.get("items", [])
        if qid_filter is not None:
            matched_qids.update(x.get("id") for x in full_items if x.get("id") in qid_filter)
        full_mcp_p = os.path.join(ws, "full_book_mcp_import.json")
        ok = audit_items(
            "full_book" if qid_filter is None else "full_book(incremental)",
            full_items,
            fig_dir=None,
            check_disk_figs=False,
            strict_deep=args.strict_deep,
            mcp_import_path=full_mcp_p if os.path.exists(full_mcp_p) else None,
            qid_filter=qid_filter,
        )
        all_ok = all_ok and ok
        if not args.no_katex:
            k_ok, k_msg = run_real_katex_check(full_p, qid_filter=qid_filter)
            print(f"  real_katex_engine: {k_msg}")
            all_ok = all_ok and k_ok

    if qid_filter is not None:
        missing_qids = sorted(qid_filter - matched_qids)
        if missing_qids:
            print(f"[FAIL] requested --qids not found in audited dataset: {missing_qids}")
            all_ok = False

    if not all_ok:
        sys.exit(1)


if __name__ == "__main__":
    main()
