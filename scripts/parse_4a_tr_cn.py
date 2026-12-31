# -*- coding: utf-8 -*-
"""
Structured DOCX-Draft Parser for `4A_TR_CN` (培生 高中數學與生活【教师资源 中文版】 4A).

Reuses formula cleanup / KaTeX safety / logical image widths from
`scripts/parse_1b_tr.py` and `scripts/parse_4a_tr.py`, adapted for Traditional
Chinese Pearson HKDSE Mathematics in Action (3E) 4A teacher resources:
  01 持續評核試卷套 (cont_assess): Section Quizzes + Chapter Tests + Marking
  02 期中期末考試卷 (term_exam): 2023-2025 Term Exam Paper I/II + Marking
  03 題目庫 (qb): (4A0xXnnn) ID-headed Qs_SOL split into 23 section leaves
  04 進階 MCQ 特訓班 (adv_mcq): 第 N 題 + 4 bare option paras + Answers + Solutions
  05 跨課題 MCQ 特訓班 (cross_mcq): 第 N 題 [跨課題：...] + 4 bare options + Answers + Solutions
  06 額外重温練習 (add_rev): 初階 / 進階 / 多項選擇題 + Ans + Sol
  07 鞏固及強化工作紙 (basic_enhanced): 鞏固/強化工作紙 x.y + Ans + Sol
  08 課堂工作紙 (lesson_ws): TE edition (想一想 + 做一做; 例題 excluded) + Ans
  09 補底工作紙 (remedial): 51 unique TE sheets with inline worked equations & underlines
"""
import collections
import copy
import hashlib
import json
import math
import os
import re
import shutil
import sys
from datetime import datetime

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.stderr.reconfigure(encoding="utf-8", errors="replace")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import fitz
import parse_1a_tr as base
from weixue_builder import ChapterBuilder, register_book_manifest, split_parts, table_to_pt, text_to_pt
from reviewed_4a_parts import apply_reviewed_parts

BOOK_ID = "4A_TR_CN"
BOOK_NAME = "培生 高中數學與生活【教师资源 中文版】 4A"
WS_DIR = os.path.join(ROOT, "workspaces", BOOK_ID)
DRAFT_DIR = os.path.join(WS_DIR, "docx_draft")
RAW_MEDIA_DIR = os.path.join(DRAFT_DIR, "raw_media")
MANIFEST_PATH = os.path.join(ROOT, "books", BOOK_ID, "sources.json")

base.BOOK_ID = BOOK_ID
base.BOOK_NAME = BOOK_NAME
base.WS_DIR = WS_DIR
base.DRAFT_DIR = DRAFT_DIR
base.RAW_MEDIA_DIR = RAW_MEDIA_DIR
base.MANIFEST_PATH = MANIFEST_PATH


# ---------------------------------------------------------------------------
# Self-contained LaTeX / DOCX block helpers (fixes broken_$ & zero external dep)
# ---------------------------------------------------------------------------

def _fix_latex_spans(line: str) -> str:
    """Safely normalize `$...$` inline math, upgrade multiline `\\` to aligned,
    escape `%` inside math, and ONLY escape HKD currency `$` when NOT breaking valid math."""
    saved = []

    def _stash(m):
        saved.append(m.group(0))
        return f"\x00DISP{len(saved)-1}\x00"

    # Only stash true display-math blocks `$$\begin{...}\end{...}$$` (never greedy across adjacent `$A$$B$ ... $C$$D$`)
    line = re.sub(r"\$\$\s*\\begin\{[\s\S]*?\\end\{[^}]+\}\s*\$\$", _stash, line)
    # Split adjacent inline math `$A$$B$` into `$A$ $B$` and strip empty `$$`
    line = re.sub(r"(?<=\S)\$\$(?=\S)", "$ $", line)
    line = re.sub(r"(?<!\$)\$\$(?!\$)", "", line)
    # Escape HKD currency `$` inside MTEF aligned steps like `\\ =$80` -> `\\ =\$80`
    line = re.sub(r"(\\\\\s*=\s*)\$(\d)", r"\1\\$\2", line)
    line = re.sub(r"(?<!\\)\$(\d)\s+(and|or|及|和|與)\s+\$(\d)\b", r"\\$\1 \2 \\$\3", line)

    if len(re.findall(r"(?<!\\)\$", line)) % 2 == 1:
        line = re.sub(
            r"(?<!\\)\$(\d+(?:[, ]\d{3})*(?:\.\d+)?)(?!\d)(?=(?:\s|$|[,.;:!?)\]]|[\u3000-\u9FFF\uFF00-\uFF5E]))",
            r"\\$\1",
            line,
        )
        if len(re.findall(r"(?<!\\)\$", line)) % 2 == 1:
            line = re.sub(r"(?<!\\)\$([A-Za-z])(?=(?:\s|$|[,.;:!?)\]]|[\u3000-\u9FFF\uFF00-\uFF5E]))", r"\\$\1", line)
        if len(re.findall(r"(?<!\\)\$", line)) % 2 == 1:
            line = re.sub(r"(?<!\\)\$\(", r"\\$(", line)

    def _sanitize_katex_inner(inner_s: str) -> str:
        # Remove MTEF garbage tokens that crash KaTeX (`_{}_FENCE:`, standalone `_`, combining diacritics, empty arrays, `\rangle` glued to letters)
        inner_s = re.sub(r"(?:_?\{\})?_FENCE:", "", inner_s)
        inner_s = re.sub(r"[\u0300-\u036f]", "", inner_s)
        inner_s = re.sub(r"\\begin\{array\}\{c+\}[\s\\&]*\\end\{array\}", "", inner_s)
        inner_s = re.sub(r"\\langle\s*\\rangle(?=[A-Za-z])", r"\\langle \\rangle ", inner_s)
        inner_s = re.sub(r"\\langle\s*\\rangle", "", inner_s)
        inner_s = re.sub(r"\\begin\{array\}\{c{5,}\}(.*?)\\end\{array\}", lambda mm: mm.group(1).replace("&", " "), inner_s, flags=re.S)
        # Strip orphan `\end{array}` / `\begin{array}`
        if "\\end{array}" in inner_s and "\\begin{array}" not in inner_s:
            inner_s = inner_s.replace("\\end{array}", "")
        if "\\begin{array}" in inner_s and "\\end{array}" not in inner_s:
            inner_s = re.sub(r"\\begin\{array\}\{[^{}]*\}", "", inner_s)
        # Strip ALL MTEF empty-base / stray subscripts (`{}_x`, `_ >`, `_ \\`, standalone `_`)
        inner_s = re.sub(r"\{\}_(?=[A-Za-z0-9=<>+\-])", "", inner_s)
        inner_s = re.sub(r"(?:^|(?<=[\s&\\]))_(?=\s*(?:\\\\|&|=|>|<|\+|-|\s|$))", "", inner_s)
        inner_s = re.sub(r"(?<!\\)_(?=\s*(?:\\\\|&|$))", "", inner_s)
        inner_s = inner_s.replace("•", r"\cdot ")
        inner_s = re.sub(r"(?<!\\)%", r"\\%", inner_s)
        # Strip any stray unescaped `$` inside math so KaTeX never throws "Can't use function '$' in math mode"
        inner_s = re.sub(r"(?<!\\)\$", "", inner_s)
        # Strip trailing empty PILE/array rows (`\\ \\ \\ \end{array}`) left by empty slot lists
        inner_s = re.sub(r"(?:\\\\\s+){2,}(\\end\{array\})", r" \1", inner_s)
        # Strip trailing lone backslash (even if preceded by space) so it never escapes closing `$`
        inner_s = re.sub(r"(?<!\\)\\\s*$", "", inner_s).strip()
        inner_s = re.sub(r"^(?:\\\\\s*)+|(?:\\\\\s*)+$", "", inner_s).strip()
        if inner_s in ("_", "^", "&", "\\\\", "\\"):
            return ""
        return inner_s

    # First strip trailing `\\` or stray `\` right before closing `$` so `(?<!\\)\$` always matches!
    line = re.sub(r"(?<!\\)\$([^$\n]+?)\s*\\+\s*\$", lambda mm: f"${mm.group(1).rstrip()}$", line)
    line = re.sub(r"(?<!\\)\$([^$\n]*?)(?<!\\)\\\$", lambda mm: f"${mm.group(1).rstrip()}$", line)

    out = []
    pos = 0
    for m in re.finditer(r"(?<!\\)\$((?:\\.|[^$\\])+?)(?<!\\)\$", line):
        out.append(line[pos:m.start()])
        inner_raw = m.group(1)
        inner_s = inner_raw.strip()
        if re.fullmatch(r"[-\u2013\u2212]?\d+(?:\.\d+)?(?:\s*或\s*[-\u2013\u2212]?\d+(?:\.\d+)?)+", inner_s):
            # Numeric choice list like $1 或 2$ / $-1 或 2$ in MCQ options — unwrap to plain text
            out.append(inner_s)
        elif re.match(r"^\d+(?:[ ,]\d{3})*(?:\.\d+)?(?:\s+(?:and|or|to|with|for)\b|\s*[\uFF0C\u3001\uFF1B\uFF1A]|\s*[\u4e00-\u9fff])", inner_s, re.I) and not re.search(r"[\\=<>^_{}]", inner_s):
            out.append("\\$" + inner_raw + "\\$")
        elif re.fullmatch(r"-?\d+(?:\.\d+)?(?:\s*,\s*-?\d+(?:\.\d+)?)*", inner_s) or re.fullmatch(
            r"[-\u2013\u2212]?\d+(?:\.\d+)?(?:\s*或\s*[-\u2013\u2212]?\d+(?:\.\d+)?)+", inner_s
        ):
            # Pure number or numeric list like $7.11$ or $0.123, 0.123, 0.1$ — unwrap `$...$` so currency guard never breaks it!
            out.append(inner_s)
        else:
            inner_s = _sanitize_katex_inner(inner_s)
            if not inner_s:
                pass
            elif "\\\\" in inner_s and "\\begin{" not in inner_s:
                out.append(f"\n$$\\begin{{aligned}} {inner_s} \\end{{aligned}}$$\n")
            else:
                out.append(f"${inner_s}$")
        pos = m.end()
    tail = line[pos:]
    tail = re.sub(r"(?<!\\)\$(\d+(?:[ ,]\d{3})*(?:\.\d+)?)(?!\d)(?![A-Za-z\\^{}_=+\-*/])", r"\\$\1", tail)
    # Remove any lingering lone unmatched `$` on a line
    if len(re.findall(r"(?<!\\)\$", "".join(out) + tail)) % 2 == 1:
        tail = re.sub(r"(?<!\\)\$", "", tail)
    out.append(tail)
    res = "".join(out)
    for i, blk in enumerate(saved):
        blk_inner = _sanitize_katex_inner(blk[2:-2])
        res = res.replace(f"\x00DISP{i}\x00", f"$${blk_inner}$$" if blk_inner else "")
    return res


def _clean_text_core(s: str) -> tuple[str, list[str], bool]:
    if not s:
        return "", [], False
    s = s.replace("\uf0a2", "'").replace("\u2032", "'").replace("\u2033", "''")
    imgs = base.IMG_TAG_RE.findall(s)
    has_drawing = bool(base.DRAWING_TAG_RE.search(s))
    s = base.IMG_TAG_RE.sub("", s)
    s = base.DRAWING_TAG_RE.sub("", s)
    s = base.CHECK_TAG_RE.sub("", s)
    s = base.EQ_CHK_RE.sub("", s)
    # Strip any multi-line split unclosed `[[DRAWING ...` / `...]]` fragments so zero bad_markers survive
    s = re.sub(r"\[\[DRAWING[^\]]*$", "", s, flags=re.M)
    s = re.sub(r"\[\[IMG:[^\]]*$", "", s, flags=re.M)
    s = s.replace("\t", " ")
    s = re.sub(r"[ \u00a0]+", " ", s).strip()
    s = re.sub(r"\s*\(\d+\s*marks?\)\s*$", "", s, flags=re.I).strip()
    s = s.lstrip("•☑\u2022 ")

    def _fix_cases(m):
        inner = re.sub(r"(?<!\\)%", r"\\%", m.group(1).strip())
        return rf"$$\begin{{cases}} {inner} \end{{cases}}$$"

    s = re.sub(r"\$\\?\{([^$]*?\\\\[^$]*?)\\?\}\$?", _fix_cases, s)
    s = re.sub(r"\$([^$]*?\\\\[^$]*?)\{\s*\$", _fix_cases, s)
    # Part labels sometimes sit INSIDE the cases block ("$\begin{cases} (b) ..."):
    # move the label outside the math span so split_parts does not sever the cases body.
    s = re.sub(r"\$\$(\s*\\begin\{cases\})\s*(\([a-z]\))\s*", r"\2 $$\1 ", s)
    s = re.sub(r"(?<!\$)\$(\\begin\{cases\})\s*(\([a-z]\))\s*", r"\2 $\1 ", s)
    s = s.replace("[]]", "]")
    while re.search(r"\^\{([^{}]+)\}\s*\^\{([^{}]+)\}", s):
        s = re.sub(
            r"\^\{([^{}]+)\}\s*\^\{([^{}]+)\}",
            lambda m: f"^{{{m.group(1).replace('–', '-').replace('−', '-')}{m.group(2).replace('–', '-').replace('−', '-')}}}",
            s,
        )
    s = re.sub(r"(\\end\{cases\}\$\$)\s*\+?\s*", r"\1\n", s)
    s = re.sub(r"\$\$([\s\S]*?)\$\$", lambda mm: "$$" + re.sub(r"\s*\n\s*", " ", mm.group(1)).strip() + "$$", s)
    s = "\n".join(_fix_latex_spans(ln) for ln in s.split("\n"))
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip(), imgs, has_drawing


_LEADING_MEDIA_Q_RE = re.compile(r"^((?:\[\[(?:IMG|DRAWING)[^\]]*\]\][ \t]*)+)(\d{1,3}\.\s+.*)$")
_TWO_COL_Q_RE = re.compile(r"^(\d{1,3}\.\s+.*?)[ \t]+\t+(\d{1,3}\.\s+.*)$")


def _split_multi_opt_line(text: str) -> list[str]:
    if not re.match(r"^[A-D]\.(?:\s|$)", text):
        return [text]
    matches = list(re.finditer(r"(?:^|\t+|\s{2,})([A-D])\.(?=\s|$)", text))
    if len(matches) < 2:
        return [text]
    labels = [m.group(1) for m in matches]
    if any(ord(labels[i]) >= ord(labels[i + 1]) for i in range(len(labels) - 1)):
        return [text]
    parts = []
    for i, m in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        parts.append(f"{m.group(1)}. {text[m.end():end].strip()}")
    return parts


def _preprocess_blocks_for_parse(blocks: list[dict]) -> list[dict]:
    out = []
    for blk in blocks:
        if blk.get("type") != "p":
            out.append(blk)
            continue
        raw = blk.get("text", "")
        has_drw = "[[DRAWING" in raw
        raw_clean = re.sub(r"\[\[DRAWING\]\]\s*", "", raw)
        raw_clean = re.sub(r"^[ \t]+", "", raw_clean)
        trailing_media = []
        m_lm = _LEADING_MEDIA_Q_RE.match(raw_clean)
        if m_lm:
            trailing_media.append(m_lm.group(1).strip())
            raw_clean = m_lm.group(2)
        raw_clean = re.sub(r"^([A-D])\t+(?=\S)", r"\1.\t", raw_clean)
        m_2c = _TWO_COL_Q_RE.match(raw_clean)
        if m_2c:
            n1 = int(m_2c.group(1).split(".", 1)[0])
            n2 = int(m_2c.group(2).split(".", 1)[0])
            if n2 == n1 + 1:
                out.append({"type": "p", "text": m_2c.group(1).strip(), "_orig_has_drawing": has_drw})
                out.append({"type": "p", "text": m_2c.group(2).strip(), "_orig_has_drawing": has_drw})
                for tm in trailing_media:
                    out.append({"type": "p", "text": tm, "_orig_has_drawing": has_drw})
                continue
        for part in _split_multi_opt_line(raw_clean):
            out.append({"type": "p", "text": part, "_orig_has_drawing": has_drw})
        for tm in trailing_media:
            out.append({"type": "p", "text": tm, "_orig_has_drawing": has_drw})
    return out


def parse_inline_options(text: str) -> list[tuple[str, str]]:
    matches = list(re.finditer(r"(?:^|\t+|\s{2,})([A-D])\.\s*", text))
    if len(matches) < 2:
        return []
    labels = [m.group(1) for m in matches]
    if labels[0] not in ("A", "C"):
        return []
    out = []
    for i, m in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        out.append((m.group(1), text[m.end():end].strip()))
    return out


class _P1BShim:
    clean_text_1b = staticmethod(_clean_text_core)
    _preprocess_blocks_for_parse = staticmethod(_preprocess_blocks_for_parse)
    parse_inline_options_1b = staticmethod(parse_inline_options)


p1b = _P1BShim()

CH_TITLES = {
    1: "一元二次方程(一)",
    2: "一元二次方程(二)",
    3: "函數及其圖像",
    4: "直線的方程",
    5: "續多項式",
}
SEC_TITLES = {
    "1.1": "1.1 實數系",
    "1.2": "1.2 利用因式法解二次方程",
    "1.3": "1.3 利用二次公式解二次方程",
    "1.4": "1.4 利用圖解法解二次方程",
    "1.5": "1.5 二次方程的應用題",
    "2.1": "2.1 二次方程的根的性質",
    "2.2": "2.2 利用已知根來建立二次方程",
    "2.3": "2.3 根與係數的關係",
    "2.4": "2.4 複數系",
    "3.1": "3.1 函數簡介",
    "3.2": "3.2 函數的記法",
    "3.3": "3.3 一些常見的函數及其圖像",
    "3.4": "3.4 二次函數的極值",
    "4.1": "4.1 斜率和傾角",
    "4.2": "4.2 直線的方程",
    "4.3": "4.3 直線方程的一般式",
    "4.4": "4.4 兩直線相交的各種情況",
    "5.1": "5.1 重温多項式",
    "5.2": "5.2 多項式的除法",
    "5.3": "5.3 餘式定理",
    "5.4": "5.4 因式定理",
    "5.5": "5.5 多項式的 H.C.F. 和 L.C.M.",
    "5.6": "5.6 有理函數及其運算",
}
SEC_ORDER = list(SEC_TITLES.keys())

Q_START_RE = base.Q_START_RE
OPT_LINE_RE = base.OPT_LINE_RE
TAG_RE = re.compile(r"\[\[(?!NATIVETBL:)[^\]]*\]\]")
BADGE_TAG_RE = re.compile(
    r"\[\[DRAWING(?:\s+(?:NF|非基礎|教師版||~\s*例題[^\]]*|由課本[^\]]*|由教學例題[^\]]*|"
    r"由即時練習[^\]]*|\d+\s*(?:\|\s*分數)?|進階\s*MCQ[^\]]*|MCQ\s*特訓班[^\]]*|"
    r"一元二次方程[^\]]*|函數及其圖像[^\]]*|直線的方程[^\]]*|續多項式[^\]]*|"
    r"把循環小數[^\]]*|技巧提示[^\]]*|要點提示[^\]]*))?\]\]"
)
INSTR_RANGE_RE = re.compile(r"^(.*?)\s*[（(](\d{1,3})\s*[–—\-－~]\s*(\d{1,3})[)）]\s*$")
CUSTOM_SKIP_RE = re.compile(
    r"^(?:姓名[:：]|班別[:：]|日期[:：]|時限[:：]|總分[:：]|分數[:：]|"
    r"name:|class:|date:|time allowed|instructions?:|general instructions|total marks|"
    r"考生須知|一般指引|建議題解|評卷參考|佔分\b|注意事項|"
    r"本試卷分為|所有題目均須作答|除特別指明外|下列每題各佔|本測驗|"
    r"中四級|上學期試卷|下學期試卷|數學科\s*[（(]卷|分段小測|每章測驗|"
    r"第\s*\d+\s*章(?:\s*[–—-]\s*每章測驗)?\s*$|4A\s*冊?\s*第\s*\d+\s*章|"
    r"重點[:：]|要點提示|補底工作紙\s*\d*|技巧提示|"
    r"鞏固工作紙\s*\d+\.\d+\s*(?:非基礎)?\s*$|強化工作紙\s*\d+\.\d+\s*(?:非基礎)?\s*$|"
    r"課堂工作紙\s*\d+\.\d+\s*(?:非基礎)?\s*$|額外重温練習\s*$|"
    r"進階\s*$|MCQ\s*特訓班|答案\s*(?:\((?:鞏固|強化|基礎)工作紙\))?\s*[:：]?$|"
    r"詳解\s*(?:\((?:鞏固|強化|基礎)工作紙\))?\s*[:：]?$|"
    r"題解\s*[:：]?$|參考答案\s*[:：]?$|"
    r"甲部\s*[（(]\d+\s*分[)）]|乙部\s*[（(]\d+\s*分[)）]|丙部\s*[（(]\d+\s*分[)）]|"
    r"\(\d+\)\s*(?:錯別字|算式表達|單位錯漏)|\(全卷最多只扣|"
    r"~.*~$|\*+\s*$|全卷完|完\s*$|^\d+\s+(?:一元二次方程|函數及其圖像|直線的方程|續多項式)\s*$)",
    re.I,
)


def _normalize_4a_cn_raw(s: str) -> str:
    if not s:
        return ""
    for a, b in [
        ("\uf07e", "∼"), ("\uf0a2", "'"), ("\u2032", "'"), ("\u2033", "''"),
        ("\uf0ae", "→"), ("\uf0e8", "⇒"), ("\uf0b0", "°"),
        ("\uf0d0", "∠"), ("\uf044", "△"), ("\uf072", "△"), ("\uf05c", "∴"), ("\uf027", "'"),
        ("\uf02d", "-"), ("\uf03d", "="), ("\uf0b4", "×"), ("\uf0b8", "÷"),
        ("\uf0bb", "≈"), ("\uf040", "≅"), ("\uf05e", "⊥"), ("\uf02f", "/"),
        ("\uf050", "✓"), ("\uf04f", "✗"), ("\uf0fc", "✓"), ("\uf0fb", "✗"),
        ("\uf061", "α"), ("\uf062", "β"), ("\uf066", "φ"), ("\uf06c", "ℓ"),
        ("\uf070", "π"), ("\uf071", "θ"), ("\uf064", "Δ"),
        ("\uf0bc", "…"), ("\uf0ba", "≡"), ("\uf063", "□"), ("\uf0a8", "□"), ("\uf0a9", "△"),
        ("\uf083", "◄"),
        ("\uf030", "0"), ("\uf031", "1"), ("\uf032", "2"), ("\uf033", "3"), ("\uf034", "4"),
        ("\uf035", "5"), ("\uf036", "6"), ("\uf037", "7"), ("\uf038", "8"), ("\uf039", "9"),
        ("\uf041", "A"), ("\uf04d", "M"),
        ("\uf028", "("), ("\uf029", ")"), ("\uf05b", "["), ("\uf05d", "]"),
        ("\uf07b", "{"), ("\uf07d", "}"), ("\uf02a", "*"), ("\uf02e", "."), ("\uf02c", ","),
    ]:
        s = s.replace(a, b)
    s = re.sub(
        r"\$\s*([A-Za-z0-9'’ ]{1,8}?)\s*⌢\s*\$\s*\[\[CHECK\]\]",
        lambda m: rf"$\overset{{\frown}}{{{m.group(1).strip()}}}$",
        s,
    )

    def _sys_fix(m):
        inner = re.sub(r"(?<!\\)%", r"\\%", m.group(1).strip())
        return rf"$$\begin{{cases}} {inner} \end{{cases}}$$"

    s = re.sub(r"\$([^$\n]*?\\\\[^$\n]*?)\{\s*\$\s*\[\[CHECK\]\]", _sys_fix, s)
    s = re.sub(r"\$\s*\[\[CHECK\]\]", "$", s)
    s = re.sub(r"([A-Za-z0-9)\]])[-–−]\$\^\{([^{}]+)\}\$", r"\1$^{-\2}$", s)
    s = re.sub(r"(?<=[A-Za-z0-9)\]])\s*[-–−]\s*\$\^\{([^{}]+)\}\$", r"$^{-\1}$", s)
    s = re.sub(r"__EMB_\d+__", "", s)
    return s


def clean_text_4a_cn(s: str, strip_underline: bool = False) -> tuple[str, list[str], bool]:
    s = _normalize_4a_cn_raw(s)
    _has_check = ("[[CHECK]]" in s) or ("[[EQ_CHECK" in s)
    txt, imgs, has_drw = p1b.clean_text_1b(s)
    while re.search(r"\$\^\{([^{}]+)\}\$\s*([+\-–−])\s*\$\^\{([^{}]+)\}\$", txt):
        txt = re.sub(
            r"\$\^\{([^{}]+)\}\$\s*([+\-–−])\s*\$\^\{([^{}]+)\}\$",
            lambda m: f"$^{{{m.group(1)}{m.group(2).replace('–','-').replace('−','-')}{m.group(3)}}}$",
            txt,
        )
    txt = re.sub(r"(\d)\s+°", r"\1°", txt)
    if strip_underline:
        while r"\underline{" in txt:
            nxt = re.sub(r"\\underline\{([^{}]*)\}", r"\1", txt)
            if nxt == txt:
                break
            txt = nxt
    # Unwrap pure numeric `$7.11$` after strip_underline too (e.g. `$\underline{7.11}$` -> `$7.11$` -> `7.11`)
    txt = re.sub(r"(?<!\\)\$(-?\d+(?:\.\d+)?(?:\s*,\s*-?\d+(?:\.\d+)?)*)\$", r"\1", txt)
    txt = re.sub(r"\n{3,}", "\n\n", txt).strip()
    if _has_check and "[[CHECK]]" not in txt:
        txt = (txt + " [[CHECK]]").strip()
    return txt, imgs, has_drw


def strip_mark_tokens(text: str, is_analysis: bool = False) -> str:
    if not text:
        return ""
    lines = []
    for ln in text.splitlines():
        if not is_analysis and re.match(r"^\s*(?:評分標準|評分準則|情況\s*[12]\s*(?:附有|未附有))", ln):
            break
        ln = re.sub(r"\t+(?:for\s+(?:both|each|all)|給(?:兩項|每項|所有|正確|任何)|可接受|或接受|全對|接受).*$", "", ln)
        if re.match(r"^\s*(?:[1-9][AM](?:\s*[+,]\s*[1-9][AM])*|\(\d+\s*(?:marks?|分)\)|（\d+\s*分）|1M\s+for\b.*|1[AM]\s*(?:任何一項|給全部正確|必須顯示理由|可接受).*)\s*$", ln, re.I):
            continue
        ln = re.sub(r"(?:\t+|\s+)\b[1-9]\s*[AM](?:\s*[+,]\s*[1-9]\s*[AM])*(?:\s*(?:必須顯示理由|或等價|任何一項\*?|給全部正確|給兩[項者](?:皆)?正確|全對|給分|可接受|給正確[^\n]*|給利用[^\n]*))?\]*\s*$", "", ln)
        if not is_analysis:
            ln = re.sub(r"\s+\b[1-9]\s*[AM](?:\s*[+,]\s*[1-9]\s*[AM])*\s*(?:任何一項\*?|給全部正確|必須顯示理由|給兩[項者](?:皆)?正確)?(?=\s|$|或|；|;)", " ", ln)
            ln = re.sub(r"\s*(?:任何一項\*?|給全部正確|必須顯示理由)\s*", " ", ln)
            ln = re.sub(r"(?<=[。])\s+[1-9]\s*$", "", ln)
        ln = re.sub(r"(?:\t+|\s+)[（(]\d+\s*(?:marks?|分)[)）]\s*$", "", ln, flags=re.I)
        if is_analysis:
            ln = re.sub(r"\s+[1-9][AM](?:\s*\+\s*[1-9][AM])*(?=\s*$)", "", ln)
        ln = ln.strip()
        if ln:
            lines.append(ln)
    return "\n".join(lines).strip()


def realign_ans_parts(stem_txt: str, ans_txt: str) -> str:
    if not ans_txt or not stem_txt:
        return ans_txt
    _, stem_parts = split_parts(stem_txt)
    if not stem_parts:
        return ans_txt
    stem_labels = [lbl for lbl, _ in stem_parts]
    _, ans_parts = split_parts(ans_txt)
    if ans_parts and [lbl for lbl, _ in ans_parts] == stem_labels:
        return ans_txt
    matches = list(re.finditer(r"(?m)^[ \t]*\(([a-z])\)[ \t]*", ans_txt))
    if not matches:
        return ans_txt
    segments = []
    if matches[0].start() > 0 and ans_txt[:matches[0].start()].strip():
        segments.append((None, ans_txt[:matches[0].start()].strip()))
    for i, m in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(ans_txt)
        segments.append((m.group(1), ans_txt[m.end():end].strip()))
    if len(segments) < len(stem_labels):
        return ans_txt
    seg_map = {}
    orphans = []
    for lbl, seg in segments:
        if lbl is not None and lbl in stem_labels and lbl not in seg_map:
            seg_map[lbl] = seg
        elif lbl is not None and lbl in stem_labels and lbl in seg_map:
            kept = seg_map[lbl]
            if ("____" in kept or "___" in kept) and "____" not in seg and "___" not in seg:
                seg_map[lbl] = seg
            else:
                orphans.append(seg)
        else:
            orphans.append(seg)
    missing = [lbl for lbl in stem_labels if lbl not in seg_map]
    for seg in orphans:
        if missing:
            seg_map[missing.pop(0)] = seg
    if missing:
        return ans_txt
    return "\n".join(f"({lbl}) {seg_map[lbl]}".rstrip() for lbl in stem_labels)


def _extract_underlines(text: str) -> list[str]:
    out = []
    i = 0
    while True:
        j = text.find("\\underline{", i)
        if j < 0:
            break
        k = j + len("\\underline{")
        depth = 1
        chars = []
        while k < len(text) and depth > 0:
            c = text[k]
            if c == "{":
                depth += 1
                chars.append(c)
            elif c == "}":
                depth -= 1
                if depth > 0:
                    chars.append(c)
            else:
                chars.append(c)
            k += 1
        out.append("".join(chars))
        i = k
    return out


def _replace_underlines(text: str) -> str:
    out = []
    i = 0
    while i < len(text):
        j = text.find("\\underline{", i)
        if j < 0:
            out.append(text[i:])
            break
        out.append(text[i:j])
        k = j + len("\\underline{")
        depth = 1
        chars = []
        while k < len(text) and depth > 0:
            c = text[k]
            if c == "{":
                depth += 1
                chars.append(c)
            elif c == "}":
                depth -= 1
                if depth > 0:
                    chars.append(c)
            else:
                chars.append(c)
            k += 1
        out.append("".join(chars))
        i = k
    return "".join(out)


def _aligned_last_cand(s: str) -> str:
    """Extract the final step of an aligned/cases block as a clean answer (preserving bordered array tables & multi-line `或`/`及` roots!)."""
    t = s.strip()
    # NEVER split a bordered KaTeX `\begin{array}{|c|...}\hline ...\end{array}` table on `\\`!
    if r"\begin{array}" in t and r"\hline" in t:
        return t if t.startswith("$") else f"$${t}$$"
    t = re.sub(r"^\$\$?\s*", "", t)
    t = re.sub(r"\s*\$\$?$", "", t)
    t = re.sub(r"\\begin\{aligned\}", "", t)
    t = re.sub(r"\\end\{aligned\}", "", t)
    t = re.sub(r"\\begin\{cases\}", "", t)
    t = re.sub(r"\\end\{cases\}", "", t)
    t = re.sub(r"\\begin\{array\}\{[^}]*\}", "", t)
    t = re.sub(r"\\end\{array\}", "", t)
    subs = [
        x.strip() for x in t.split("\\\\")
        if x.strip() and not re.fullmatch(r"[1-9][AM](?:\s*[+,]\s*[1-9][AM])*|\\hline", x.strip())
    ]
    if not subs:
        return ""
    # If the final subline is a continuation (`或 -1.28 ...` / `及 ...` / `和 ...`), merge with preceding root subline!
    chosen = [subs[-1]]
    k = len(subs) - 1
    while k > 0 and re.match(r"^(?:或|及|和|or\b|and\b)", chosen[0], re.I):
        k -= 1
        chosen.insert(0, subs[k])
    formatted = []
    for part in chosen:
        cand = re.sub(r"^\s*[=&]+\s*", "", part)
        cand = re.sub(r"\s*[1-9][AM](?:\s*[+,]\s*[1-9][AM])*(?:\s*(?:任何一項\*?|給全部正確|必須顯示理由))?\s*$", "", cand).strip()
        cand = cand.rstrip("\\").strip()
        if not cand:
            continue
        m_cjk = re.search(r"[\u4e00-\u9fff]", cand)
        if m_cjk and cand[: m_cjk.start()].strip():
            math_part = cand[: m_cjk.start()].strip()
            rest = re.sub(r"\s*[1-9][AM]\s*$", "", cand[m_cjk.start():]).strip()
            formatted.append(f"${math_part}$ {rest}".strip())
        elif m_cjk:
            # Leading Chinese conj like `或 -1.28 (準確至三位有效數字)`
            m_lead = re.match(r"^((?:或|及|和)\s*)([-+]?\d[^\u4e00-\u9fff()]*)(.*)$", cand)
            if m_lead:
                formatted.append(f"{m_lead.group(1).strip()} ${m_lead.group(2).strip()}$ {m_lead.group(3).strip()}".strip())
            else:
                formatted.append(cand)
        elif cand.startswith("$") and cand.endswith("$") and len(cand) >= 2:
            formatted.append(cand)
        else:
            formatted.append(f"${cand}$")
    return " ".join(formatted).strip()


_PREMISE_ONLY_RE = re.compile(
    r"^(?:設\s|把\s|代入\s|考慮\s|利用\s|令\s|在\s*△|∵|因為|對於\s+.*[,，]\s*$|\.{2,}|\.$|\(?\d+\)?\s*$)"
)


def _clean_derived_ans_val(s: str) -> str:
    s = (s or "").strip()
    s = re.sub(r"^\s*(?:∴|因此[，,]?|故[，,]?|所以[，,]?|答案(?:是|為|[:：]))\s*", "", s).strip()
    s = re.sub(r"(?:\s+)[1-9]\s*[AM](?:\s*[+,]\s*[1-9]\s*[AM])*(?:\s*(?:任何一項\*?|給全部正確|必須顯示理由))?\s*$", "", s).strip()
    s = re.sub(r"(?<=[。])\s+[1-9]\s*$", "", s).strip()
    s = re.sub(r"^\.{2,}\s*", "", s).strip()
    # Unwrap single-number TE fill-in parens like `(3)` -> `3` or `$(3)$` -> `$3$` (never coordinates `(1, 2)`)
    m_tp = re.fullmatch(r"\((-?\d+(?:\.\d+)?)\)", s)
    if m_tp:
        return m_tp.group(1)
    m_tp2 = re.fullmatch(r"\$\((-?\d+(?:\.\d+)?)\)\$", s)
    if m_tp2:
        return m_tp2.group(1)
    return s


def _stitch_conclusion(lines: list[str], idx: int, base_str: str) -> str:
    res = base_str.strip()
    j = idx + 1
    while j < len(lines) and j <= idx + 2 and re.search(r"[，,、：:；;]$|(?:及|和|與|或|為)$", res):
        nxt = re.sub(r"^\s*(?:∴|因此[，,]?|故[，,]?|所以[，,]?)\s*", "", lines[j]).strip()
        if not nxt or re.match(r"^(?:∵|設\s|把\s|評分|情況)", nxt):
            break
        res = (res + " " + nxt).strip() if (res[-1] in "及和與或為" and not nxt.startswith(("(", "（"))) else (res + nxt).strip()
        j += 1
    return _clean_derived_ans_val(res)


def _extract_multi_value_ans(lines: list[str], stem_hint: str) -> str | None:
    if not stem_hint or not lines:
        return None
    flat_lines = []
    for ln in lines:
        cleaned = _replace_underlines(ln)
        if "\\begin{aligned}" in cleaned or "\\\\" in cleaned:
            inner = re.sub(r"^\$\$?\s*|\s*\$\$?$", "", cleaned)
            inner = re.sub(r"\\begin\{aligned\}|\\end\{aligned\}", "", inner)
            for sub in inner.split("\\\\"):
                ss = sub.strip()
                if ss:
                    flat_lines.append(f"${ss}$" if ("\\" in ss or "^" in ss or "_" in ss) and not ss.startswith("$") else ss)
        else:
            flat_lines.append(cleaned)
    joined = "\n".join(flat_lines)

    # 1. 商式 + 餘式
    if re.search(r"商式\s*[及和與]\s*餘式", stem_hint):
        q_val, r_val = None, None
        for ln in reversed(flat_lines):
            mq = re.search(r"商式\s*=?\s*([^\n，,；;]+)", ln)
            if mq and not q_val and "餘式" not in mq.group(1):
                q_val = _clean_derived_ans_val(mq.group(1).strip().rstrip("。"))
            elif mq and not q_val and "餘式" in mq.group(1):
                q_part, _, r_part = mq.group(1).partition("餘式")
                q_val = _clean_derived_ans_val(q_part.strip().rstrip("，,；;。"))
                if not r_val:
                    r_val = _clean_derived_ans_val(r_part.lstrip("=：: ").strip().rstrip("。"))
            mr = re.search(r"餘式\s*=?\s*([^\n，,；;]+)", ln)
            if mr and not r_val:
                r_val = _clean_derived_ans_val(mr.group(1).strip().rstrip("。"))
        if q_val and r_val:
            return f"商式 $= {q_val.strip('$')}$，餘式 $= {r_val.strip('$')}$"

    # 2. H.C.F. + L.C.M.
    if re.search(r"H\.?C\.?F\.?\s*[及和與]\s*L\.?C\.?M\.?", stem_hint, re.I):
        h_val, l_val = None, None
        for idx_l in range(len(flat_lines) - 1, -1, -1):
            ln = flat_lines[idx_l]
            if not h_val and re.search(r"H\.?C\.?F\.?", ln, re.I):
                mh = re.search(r"H\.?C\.?F\.?\s*=\s*([^\n；;]+)", ln, re.I)
                if mh:
                    raw_h = re.split(r"\s+L\.?C\.?M\.?", mh.group(1), maxsplit=1)[0]
                    h_val = _clean_derived_ans_val(raw_h.strip().rstrip("。，,"))
                else:
                    for k_n in range(idx_l + 1, min(len(flat_lines), idx_l + 5)):
                        nxt = flat_lines[k_n]
                        if re.search(r"L\.?C\.?M\.?", nxt, re.I):
                            break
                        if "=" in nxt and "\\end{" not in nxt and "\\begin{" not in nxt and "。" not in nxt:
                            h_val = _clean_derived_ans_val(nxt.split("=")[-1].strip().strip("$").rstrip("。，,"))
            if not l_val and re.search(r"L\.?C\.?M\.?", ln, re.I):
                ml = re.search(r"L\.?C\.?M\.?\s*=\s*([^\n；;]+)", ln, re.I)
                if ml and "\\end{" not in ml.group(1):
                    l_val = _clean_derived_ans_val(ml.group(1).strip().rstrip("。，,"))
                else:
                    for k_n in range(idx_l + 1, min(len(flat_lines), idx_l + 5)):
                        nxt = flat_lines[k_n]
                        if "=" in nxt and "\\end{" not in nxt and "\\begin{" not in nxt and "。" not in nxt:
                            l_val = _clean_derived_ans_val(nxt.split("=")[-1].strip().strip("$").rstrip("。，,"))
        if h_val and l_val and "\\end{" not in h_val and "\\end{" not in l_val:
            return f"$\\text{{H.C.F.}} = {h_val.strip('$')}$，$\\text{{L.C.M.}} = {l_val.strip('$')}$"

    # 3. 斜率 / x 截距 / y 截距 multi-ask
    if re.search(r"(?:斜率.*截距|x\s*截距\s*[及和與]\s*y\s*截距)", stem_hint, re.I):
        picks = []
        want_slope = "斜率" in stem_hint
        want_x = bool(re.search(r"x\s*截距", stem_hint, re.I))
        want_y = bool(re.search(r"y\s*截距", stem_hint, re.I))
        for want, label, rx in [
            (want_slope, "斜率", r"(?:斜率)\s*=\s*([^\n，,；;。]+)"),
            (want_x, "$x$ 截距", r"(?:x\s*截距)\s*=\s*([^\n，,；;。]+)"),
            (want_y, "$y$ 截距", r"(?:y\s*截距)\s*=\s*([^\n，,；;。]+)"),
        ]:
            if not want:
                continue
            val = None
            for idx_l in range(len(flat_lines) - 1, -1, -1):
                ln = flat_lines[idx_l]
                m = re.search(rx, ln, re.I)
                if m:
                    cand = _clean_derived_ans_val(m.group(1))
                    if cand and not re.search(r"-\s*\\frac\{[ABC]\}", cand) and "的" not in cand:
                        # If cand is chained `= expr1 = final`, keep the final value after last `=`
                        if "=" in cand:
                            cand = cand.split("=")[-1].strip()
                        val = _clean_derived_ans_val(cand)
                        break
                elif label.replace("$", "") in ln and idx_l + 1 < len(flat_lines):
                    nxt_c = _clean_derived_ans_val(flat_lines[idx_l + 1].lstrip("= "))
                    if nxt_c and re.fullmatch(r"\$?[-\d\\frac\{\}\(\)\.\s]+\$?", nxt_c):
                        val = _clean_derived_ans_val(nxt_c)
                        break
            if val:
                picks.append(f"{label} $= {val.strip('$')}$")
        if len(picks) >= 2:
            return "，".join(picks)

    # 4. Two named unknowns: 求 a 及 b / 求 p 和 q / 求 m, n / 求 A 和 B
    m2 = re.search(r"(?:求|寫出|找出)\s*([a-zA-Zαβ])\s*[及和與、,]\s*([a-zA-Zαβ])(?:\s*的值)?", stem_hint)
    if m2 and m2.group(1) != m2.group(2) and m2.group(1) not in ("x", "y"):
        v1, v2 = m2.group(1), m2.group(2)
        found = {}
        for v in (v1, v2):
            v_rx = re.compile(rf"(?<![A-Za-z\\]){re.escape(v)}\s*=\s*([^=,\n；;。]+)")
            for ln in reversed(flat_lines):
                if re.match(r"^(?:設|把|當|若|已知)", ln):
                    continue
                ms = list(v_rx.finditer(ln))
                if ms:
                    cand = _clean_derived_ans_val(ms[-1].group(1).strip().replace("$", "").strip())
                    # Must be a resolved value (contains a digit or \sqrt or \pi, no Chinese prose/punctuation, not in the other var)
                    if (
                        cand
                        and re.search(r"\d|\\sqrt|\\pi", cand)
                        and len(cand) <= 45
                        and "\\end{" not in cand
                        and "\\begin{" not in cand
                        and "...." not in cand
                        and not re.search(r"[，。；：、]|[\u4e00-\u9fff]{2,}", cand)
                        and not re.search(rf"(?<![A-Za-z\\]){re.escape(v2 if v == v1 else v1)}(?![A-Za-z])", cand)
                    ):
                        found[v] = cand
                        break
        if v1 in found and v2 in found:
            return f"${v1} = {found[v1]}$，${v2} = {found[v2]}$"
    return None


def _segment_answer(seg_text: str, stem_hint: str = "") -> str:
    """Derive a clean final answer from one Chinese/English solution segment."""
    lines = [ln.strip() for ln in seg_text.splitlines() if ln.strip()]
    if not lines:
        return ""
    # Drop trailing HKDSE grading rubrics before picking answer
    cut = len(lines)
    for i, ln in enumerate(lines):
        if re.match(r"^(?:評分標準|評分準則|情況\s*[12]\s*(?:附有|未附有))", ln):
            cut = i
            break
    if cut > 0:
        lines = lines[:cut]
    if not lines:
        return ""
    # Check multi-value ask (商式+餘式, H.C.F.+L.C.M., 2 unknowns, slope+intercepts) first!
    multi = _extract_multi_value_ans(lines, stem_hint)
    if multi:
        return multi
    ul_idx = [i for i, ln in enumerate(lines) if "\\underline{" in ln]
    if ul_idx:
        li = ul_idx[-1]
        raw_ul = lines[li]
        # If multiple \\-sublines in the underlined aligned block carry \underline{}, preserve all underlined sublines!
        if "\\\\" in raw_ul:
            inner_u = re.sub(r"^\$\$?\s*|\s*\$\$?$", "", raw_ul.strip())
            inner_u = re.sub(r"\\begin\{aligned\}|\\end\{aligned\}", "", inner_u)
            usubs = [x.strip() for x in inner_u.split("\\\\") if x.strip()]
            ul_subs = [x for x in usubs if "\\underline{" in x]
            if len(ul_subs) >= 2:
                joined_u = _aligned_last_cand(_replace_underlines(" \\\\ ".join(ul_subs)))
                if joined_u:
                    return _clean_derived_ans_val(joined_u)
        ans = _replace_underlines(raw_ul)
        _m_eq = re.fullmatch(r"\$\s*=\s*(.+?)\s*\$", ans.strip())
        if _m_eq:
            ans = f"${_m_eq.group(1)}$"
        else:
            ans = re.sub(r"^\s*\$\s*=\s*", "$", ans)
            ans = re.sub(r"^\s*[=∴∵]\s*", "", ans).strip()
        if "\\begin{aligned}" in ans or "\\\\" in ans:
            _cand = _aligned_last_cand(ans)
            if _cand:
                return _clean_derived_ans_val(_cand)
        for nxt in lines[li + 1: li + 3]:
            if re.match(r"^(?:∴|因此|故|所以|它是|該數是)", nxt) and ("是" in nxt or "為" in nxt):
                tail = re.sub(r"^\s*(?:∴|因此[，,]?|故[，,]?|所以[，,]?)\s*", "", nxt)
                tail = re.sub(r"^(?:它|該數|\$[^$]*\$)\s*", "", tail).strip()
                tail = re.sub(r"^(?:是|為)\s*", "", tail).rstrip("。.")
                if tail and len(tail) <= 24:
                    ans = f"{ans}；{tail}"
                break
        return _stitch_conclusion(lines, li, ans)
    # Search backwards for a conclusion line (`∴` / `因此` / `故` / `所以`) before falling back
    for li in range(len(lines) - 1, -1, -1):
        ln = lines[li]
        if re.match(r"^(?:∴|因此|所以|故)", ln):
            cleaned_c = re.sub(r"^\s*(?:∴|因此[，,]?|故[，,]?|所以[，,]?)\s*", "", ln).strip()
            if "\\begin{aligned}" in cleaned_c or "\\\\" in cleaned_c:
                _cand = _aligned_last_cand(cleaned_c)
                if _cand:
                    return _clean_derived_ans_val(_cand)
            return _stitch_conclusion(lines, li, cleaned_c)
    # Pick last non-premise line if possible
    non_prem_idxs = [i for i, ln in enumerate(lines) if not _PREMISE_ONLY_RE.match(ln) and not ln.endswith(("可得：", "可得:"))]
    last_i = non_prem_idxs[-1] if non_prem_idxs else len(lines) - 1
    last = lines[last_i]
    if last.startswith("$") and last.endswith("$") and "\\\\" in last:
        _cand = _aligned_last_cand(last)
        if _cand:
            return _clean_derived_ans_val(_cand)
    plain_first = re.sub(r"\$[^$]*\$", " ", lines[0])
    # Guard: a first line starting with ∵/因為/把/對於 is the premise, never the answer
    if (
        len(lines) >= 2
        and len(plain_first.strip()) <= 50
        and not _PREMISE_ONLY_RE.match(lines[0])
        and not lines[0].endswith(("可得：", "可得:", "，", ","))
        and not re.match(r"^\s*(?:\([a-z]+\))?\s*(?:∵|因為)", lines[0])
        and "\\begin{aligned}" not in lines[0]
        and "\\\\" not in lines[0]
        and re.match(r"^(?:對於|∵|設|由|根據|利用|∴|因為)", lines[1])
    ):
        _concl = [re.sub(r"^∴\s*", "", ln).rstrip("。") for ln in lines[1:] if ln.startswith("∴")]
        if len(_concl) >= 2 and "=" in lines[0]:
            return _clean_derived_ans_val("；".join(_concl[:4]))
        return _clean_derived_ans_val(re.sub(r"^\s*\([a-z]\)\s*", "", lines[0]).strip())

    def _strip_lead_eq(s: str) -> str:
        s = re.sub(r"^\s*\$\s*=\s*", "$", s)
        s = re.sub(r"^\s*=\s*", "", s)
        return s

    if len(lines) == 1:
        line = re.sub(r"^\s*\([a-z]\)\s*", "", lines[0]).strip()
        line = re.sub(r"^\s*(?:答案(?:是|為|[:：])|∴|因此[，,]?|故[，,]?|所以[，,]?)\s*", "", line).strip()
        res = _strip_lead_eq(line)
        if "\\begin{aligned}" in res or "\\\\" in res:
            return _clean_derived_ans_val(_aligned_last_cand(res) or res)
        return _clean_derived_ans_val(res)
    last = re.sub(r"^\s*\([a-z]\)\s*", "", last).strip()
    last = re.sub(r"^\s*(?:答案(?:是|為|[:：])|∴|因此[，,]?|故[，,]?|所以[，,]?)\s*", "", last).strip()
    res = _strip_lead_eq(last)
    if "\\begin{aligned}" in res or "\\\\" in res:
        return _clean_derived_ans_val(_aligned_last_cand(res) or res)
    return _stitch_conclusion(lines, last_i, res)


_ROMAN_LINE_RE = re.compile(r"(?m)^[ \t]*\((i{1,3}|iv|v)\)[ \t]*")
_ROMAN_BROAD_RE = re.compile(r"(?m)(?:^[ \t]*|[；;])\s*\((i{1,3}|iv|v)\)[ \t]*")


def _flatten_roman_parts(text: str, broad: bool = False):
    """Split nested roman sub-parts "(a) (i) ... (ii) ..." into flat "(a) ... (b) ...".

    Returns (new_text, changed, orig_labels) where orig_labels aligns with the
    flat parts and records each part's ORIGINAL label ("a", "a(i)", "b(ii)", ...)
    so the displayed stem can restore the source numbering after building.
    Only acts when a letter-part contains >=2 line-start roman markers beginning
    at (i); the pre-(i) text of such a part stays attached to its first sub-part.
    """
    if not text:
        return text, False, []
    prefix, parts = split_parts(text)
    if not parts:
        return text, False, []
    rx = _ROMAN_BROAD_RE if broad else _ROMAN_LINE_RE
    flat = []
    orig_labels = []
    changed = False
    for _lbl, seg in parts:
        # split_parts segments include their own "(a)" label; strip it first
        seg = re.sub(r"^\s*\([a-z]\)[ \t]*", "", seg)
        matches = list(rx.finditer(seg))
        if len(matches) >= 2 and matches[0].group(1) == "i":
            changed = True
            pre = seg[: matches[0].start()].strip()
            subs = []
            for i, m in enumerate(matches):
                end = matches[i + 1].start() if i + 1 < len(matches) else len(seg)
                subs.append(seg[m.end():end].strip())
                orig_labels.append(f"{_lbl}({m.group(1)})")
            if pre and subs:
                subs[0] = (pre + "\n" + subs[0]).strip() if subs[0] else pre
            flat.extend(subs)
        else:
            flat.append(seg.strip())
            orig_labels.append(_lbl)
    if not changed:
        return text, False, []
    out = [f"({chr(ord('a') + i)}) {seg}".rstrip() for i, seg in enumerate(flat)]
    new = ((prefix.rstrip() + "\n") if prefix and prefix.strip() else "") + "\n".join(out)
    return new.strip(), True, orig_labels


def derive_answer(seg_text: str, stem_clean: str) -> str:
    if not seg_text or not seg_text.strip():
        return ""
    cleaned_probe, _, _ = clean_text_4a_cn(seg_text)
    stem_pfx, stem_parts = split_parts(stem_clean or "")
    if stem_parts:
        _, seg_parts = split_parts(cleaned_probe)
        _stem_labels = {lbl for lbl, _ in stem_parts}
        raw_matches = [m for m in re.finditer(r"\(([a-z])\)", seg_text)
                       if m.group(1) in _stem_labels and (m.start() == 0 or seg_text[m.start() - 1] in " \t\n$")]
        _line_matches = [m for m in raw_matches if m.start() == 0 or seg_text[max(0, m.start() - 12):m.start()].rstrip(" \t").endswith("\n") or seg_text[m.start() - 1] == "\n"]
        if len({m.group(1) for m in _line_matches}) >= 2:
            raw_matches = _line_matches
        raw_segs = {}
        for i, m in enumerate(raw_matches):
            end = raw_matches[i + 1].start() if i + 1 < len(raw_matches) else len(seg_text)
            raw_segs.setdefault(m.group(1), seg_text[m.end():end].strip())
        if not raw_segs and seg_parts:
            for lbl, seg in seg_parts:
                raw_segs.setdefault(lbl, seg)
        parts_out = []
        for lbl, _seg in stem_parts:
            raw_seg = raw_segs.get(lbl, "")
            a = _segment_answer(raw_seg, stem_hint=(stem_pfx + " " + _seg).strip()) if raw_seg else ""
            parts_out.append(f"({lbl}) {a}".rstrip() if a else f"({lbl})")
        if any(re.sub(r"^\([a-z]\)\s*", "", p).strip() for p in parts_out) or raw_segs:
            return "\n".join(parts_out)
    return _segment_answer(seg_text, stem_hint=stem_clean or "")


def _normalize_ans_parts(stem_txt: str, ans_txt: str) -> str:
    if not ans_txt:
        return ans_txt
    _, stem_parts = split_parts(stem_txt)
    if not stem_parts:
        return ans_txt
    labels = [lbl for lbl, _ in stem_parts]
    matches = [m for m in re.finditer(r"\(([a-z])\)", ans_txt)
               if m.group(1) in labels and (m.start() == 0 or ans_txt[m.start() - 1] in " \t\n")]
    if len(matches) < 2:
        return ans_txt
    seg_map = {}
    orphans = []
    for i, m in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(ans_txt)
        seg = ans_txt[m.end():end].strip()
        lbl = m.group(1)
        if lbl not in seg_map:
            seg_map[lbl] = seg
        else:
            orphans.append(seg)
    missing = [lbl for lbl in labels if lbl not in seg_map]
    for seg in orphans:
        if missing:
            seg_map[missing.pop(0)] = seg
    if missing:
        return ans_txt
    return "\n".join(f"({lbl}) {seg_map[lbl]}".rstrip() for lbl in labels)


def _fill_ans_from_sol(stem_txt: str, ans_txt: str, sol_txt: str) -> str:
    if not sol_txt:
        return ans_txt
    _, stem_parts = split_parts(stem_txt)
    if not stem_parts:
        return ans_txt
    _, ans_parts = split_parts(ans_txt) if ans_txt else (ans_txt, [])
    ans_map = {lbl: re.sub(r"^\([a-z]\)\s*", "", seg).strip() for lbl, seg in ans_parts}
    if not ans_map and ans_txt:
        _m_single = re.match(r"^\s*\(([a-z])\)\s*([\s\S]+)$", ans_txt.strip())
        if _m_single and not re.search(r"(?m)^\s*\([a-z]\)", _m_single.group(2)):
            ans_map[_m_single.group(1)] = _m_single.group(2).strip()
    _, sol_parts = split_parts(sol_txt)
    sol_map = {lbl: re.sub(r"^\([a-z]\)\s*", "", seg).strip() for lbl, seg in sol_parts}

    def _table_last_cells(text: str):
        rows = []
        for ln in (text or "").splitlines():
            if "|" not in ln:
                continue
            if any(w in ln for w in ("一般式", "方程的根", "root")):
                continue
            cells = [c.strip() for c in ln.split("|")]
            rows.append(cells[-1] if cells else "")
        return rows

    changed = False
    out = []
    for lbl, _seg in stem_parts:
        cur = ans_map.get(lbl, "")
        if not cur and sol_map.get(lbl):
            if "[[NATIVETBL:" in sol_map[lbl]:
                derived = "\n".join(re.findall(r"\[\[NATIVETBL:\d+\]\]", sol_map[lbl]))
            else:
                derived = _segment_answer(sol_map[lbl], stem_hint=_seg)
            if derived:
                cur = derived
                changed = True
        out.append(f"({lbl}) {cur}".rstrip())
    if any(not re.sub(r"^\([a-z]\)\s*", "", o).strip() for o in out):
        for src_text in (ans_txt, sol_txt):
            rows = _table_last_cells(src_text)
            if len(rows) == len(stem_parts):
                new_out = []
                for (lbl, _seg), row_ans in zip(stem_parts, rows):
                    cur = re.sub(r"^\([a-z]\)\s*", "", out[len(new_out)]).strip()
                    new_out.append(f"({lbl}) {cur or row_ans}".rstrip())
                    if row_ans and not cur:
                        changed = True
                out = new_out
                break
    return "\n".join(out) if changed else ans_txt


def strip_badge_blocks(blocks: list[dict]) -> list[dict]:
    out = []
    for blk in blocks:
        if blk.get("type") == "p":
            txt = blk.get("text", "")
            # Only strip known badge/header DRAWING tags, preserve genuine [[DRAWING]] markers if non-badge
            # Note: bare [[DRAWING]] with no text inside is preserved for _preprocess_blocks_for_parse
            cleaned = re.sub(
                r"\[\[DRAWING\s+(?:NF|非基礎|教師版||~\s*例題[^\]]*|由課本[^\]]*|由教學例題[^\]]*|"
                r"由即時練習[^\]]*|\d+\s*(?:\|\s*分數)?|進階\s*MCQ[^\]]*|MCQ\s*特訓班[^\]]*|"
                r"一元二次方程[^\]]*|函數及其圖像[^\]]*|直線的方程[^\]]*|續多項式[^\]]*|"
                r"把循環小數[^\]]*|技巧提示[^\]]*|要點提示[^\]]*)\]\]",
                "",
                txt,
            )
            out.append({**blk, "text": cleaned})
        else:
            out.append(blk)
    return out


def match_text_of(raw: str) -> str:
    return TAG_RE.sub("", raw).strip()


# ---------------------------------------------------------------------------
# Native Weixue Portable Text Table Registry (`_type: "table"` via table_to_pt)
# ---------------------------------------------------------------------------
_TABLE_REGISTRY: dict[str, dict] = {}
_TABLE_SEQ = 0
_NATIVE_TBL_RE = re.compile(r"\[\[NATIVETBL:(\d+)\]\]")


def _register_native_table(rows: list[list[str]], header_rows: int = 1, header_cols: int = 1, spans=None) -> str:
    global _TABLE_SEQ
    _TABLE_SEQ += 1
    tid = str(_TABLE_SEQ)
    cleaned = []
    for r in rows:
        cr = []
        for c in r:
            s = (c or "").replace("\n", " ").strip()
            if s:
                s, _, _ = clean_text_4a_cn(s, strip_underline=True)
            cr.append(s)
        cleaned.append(cr)
    _TABLE_REGISTRY[tid] = {
        "rows": cleaned,
        "header_rows": header_rows,
        "header_cols": header_cols,
        "spans": spans or {},
    }
    return f"[[NATIVETBL:{tid}]]"


def _table_plain_summary(tid: str) -> str:
    spec = _TABLE_REGISTRY.get(tid)
    if not spec:
        return ""
    return " ; ".join(" ".join(c for c in r if c) for r in spec["rows"] if any(r))


def _materialize_table_blocks(blocks: list, qid: str, field: str) -> list:
    if not isinstance(blocks, list):
        return blocks
    out = []
    tbl_idx = 0
    for bi, blk in enumerate(blocks):
        if not isinstance(blk, dict) or blk.get("_type") != "block":
            out.append(blk)
            continue
        ch = blk.get("children") or []
        raw_joined = "".join(c.get("text", "") for c in ch if isinstance(c, dict) and c.get("_type") == "span")
        if "[[NATIVETBL:" not in raw_joined:
            out.append(blk)
            continue
        # Rebuild full line text (preserving inline latexFormula if any appeared alongside the marker)
        pieces = []
        for c in ch:
            if not isinstance(c, dict):
                continue
            if c.get("_type") == "span":
                pieces.append(c.get("text", ""))
            elif c.get("_type") == "latexFormula":
                pieces.append(f"${c.get('latex', '')}$")
        full_line = "".join(pieces)
        parts = _NATIVE_TBL_RE.split(full_line)
        for pi, seg in enumerate(parts):
            if pi % 2 == 0:
                seg_s = seg.strip()
                if seg_s:
                    out.extend(text_to_pt(seg_s, f"{qid}_{field}_tb{bi}_{pi}"))
            else:
                spec = _TABLE_REGISTRY.get(seg)
                if spec:
                    tbl_idx += 1
                    out.append(
                        table_to_pt(
                            spec["rows"],
                            f"{qid}_{field}_t{tbl_idx}",
                            header_rows=spec["header_rows"],
                            header_cols=spec["header_cols"],
                            spans=spec["spans"] or None,
                        )
                    )
    return out


def _materialize_item_tables(it: dict, qid: str):
    it["content"] = _materialize_table_blocks(it.get("content", []), qid, "content")
    for si, sq in enumerate(it.get("exercise", {}).get("item_list", []), 1):
        sq["text"] = _materialize_table_blocks(sq.get("text", []), qid, f"sq{si}_text")
        if isinstance(sq.get("answer"), list):
            sq["answer"] = _materialize_table_blocks(sq.get("answer", []), qid, f"sq{si}_ans")
        sq["analysis"] = _materialize_table_blocks(sq.get("analysis", []), qid, f"sq{si}_ana")
        for oi, opt in enumerate(sq.get("options") or [], 1):
            t_blocks = _materialize_table_blocks(opt.get("text", []), qid, f"sq{si}_opt{oi}")
            opt["text"] = t_blocks
            opt["text_json"] = t_blocks
        for pf in ("plain_text", "search_text"):
            if pf in sq and isinstance(sq[pf], str) and "[[NATIVETBL:" in sq[pf]:
                sq[pf] = _NATIVE_TBL_RE.sub(lambda m: _table_plain_summary(m.group(1)), sq[pf]).strip()


_RUBRIC_CELL_RE = re.compile(
    r"^\s*(?:[1-9][AM](?:\s*[+,]\s*[1-9][AM])*(?:\s*(?:給全部正確|給兩[項者](?:皆)?正確|全對|可接受|必須顯示理由|任何一項\*?|給正確[^\n]*|給利用[^\n]*))?|[（(]\d+\s*(?:marks?|分)[)）])\s*$",
    re.I,
)


def _strip_cell_rubric(s: str) -> str:
    if not s:
        return ""
    if _RUBRIC_CELL_RE.match(s):
        return ""
    return re.sub(
        r"(?:\s+)[1-9][AM](?:\s*[+,]\s*[1-9][AM])*\s*(?:給全部正確|給兩[項者](?:皆)?正確|全對|可接受|必須顯示理由|任何一項\*?)\s*$",
        "",
        s,
    ).strip()


def _reconstruct_merged_headers(rows: list[list[str]]) -> tuple[list[list[str]], int, int, dict]:
    """Reconstruct merged multi-row header layouts (colspan/rowspan) when docx_extract outputs ragged header rows."""
    if len(rows) < 2:
        return rows, 1, 1, {}
    r0 = rows[0]
    r1 = rows[1]
    # Pattern A: Polynomial coefficients table — row 0 has '係數', row 1 has x^3/x^2/x or x^4/x^3/x^2/x
    if (
        len(rows) >= 3
        and any("係數" in c for c in r0)
        and len(r1) > len(r0)
        and any(("x^" in c or "x$" in c or "x{" in c) for c in r1)
    ):
        ci_coef = next(i for i, c in enumerate(r0) if "係數" in c)
        k = sum(1 for c in r1 if c.strip())
        if k >= 2 and len(r0) + (k - 1) == len(r1):
            exp_r0 = list(r0[:ci_coef + 1]) + [""] * (k - 1) + list(r0[ci_coef + 1:])
            width = len(exp_r0)
            out = [exp_r0, list(r1) + [""] * (width - len(r1))]
            for r in rows[2:]:
                out.append(list(r) + [""] * (width - len(r)))
            spans = {(0, ci_coef): (1, k)}
            for c in range(width):
                if c < ci_coef or c >= ci_coef + k:
                    if not out[1][c]:
                        spans[(0, c)] = (2, 1)
            return out, 2, 1, spans
    # Pattern B: Slope / y-intercept / intersections table — row 0 has '斜率', 'y 截距', '交點數目'
    if (
        len(rows) >= 3
        and any("斜率" in c for c in r0)
        and any("交點數目" in c for c in r0)
        and len(r1) == len(r0) + 4
    ):
        ci_m = next(i for i, c in enumerate(r0) if "斜率" in c)
        exp_r0 = list(r0[:ci_m]) + ["斜率", "", "y 截距", "", "交點數目", "", ""]
        if len(exp_r0) == len(r1):
            width = len(exp_r0)
            out = [exp_r0, list(r1)]
            for r in rows[2:]:
                out.append(list(r) + [""] * (width - len(r)))
            spans = {
                (0, ci_m): (1, 2),
                (0, ci_m + 2): (1, 2),
                (0, ci_m + 4): (1, 3),
            }
            for c in range(ci_m):
                if not out[1][c]:
                    spans[(0, c)] = (2, 1)
            return out, 2, 1, spans
    # Pattern C: Nature of roots table — row 0 ends with '根的性質', row 1 adds 3 sub-headers
    if (
        len(rows) >= 3
        and any("根的性質" in c for c in r0)
        and len(r1) == len(r0) + 2
    ):
        ci_nat = next(i for i, c in enumerate(r0) if "根的性質" in c)
        exp_r0 = list(r0[:ci_nat + 1]) + ["", ""] + list(r0[ci_nat + 1:])
        if len(exp_r0) == len(r1):
            width = len(exp_r0)
            out = [exp_r0, list(r1)]
            for r in rows[2:]:
                out.append(list(r) + [""] * (width - len(r)))
            spans = {(0, ci_nat): (1, 3)}
            for c in range(width):
                if c < ci_nat or c >= ci_nat + 3:
                    if not out[1][c]:
                        spans[(0, c)] = (2, 1)
            return out, 2, 1, spans
    return rows, 0, 0, {}


def _trim_and_register_table(padded: list[list[str]], spans: dict | None = None, hr: int = 0, hc: int = 0) -> str:
    # Drop trailing pure marking-scheme rubric columns (e.g. `1A 給全部正確`, `2A`)
    max_cols = len(padded[0]) if padded else 0
    while max_cols > 1:
        col_vals = [r[-1] for r in padded if r[-1]]
        if col_vals and all(_RUBRIC_CELL_RE.match(v) for v in col_vals):
            padded = [r[:-1] for r in padded]
            max_cols -= 1
            if spans:
                spans = {k: v for k, v in spans.items() if k[1] + v[1] <= max_cols}
        else:
            break
    # Drop leading/trailing all-empty columns (only when no spans reference them)
    if not spans:
        while max_cols > 1 and all(not r[0] for r in padded):
            padded = [r[1:] for r in padded]
            max_cols -= 1
        while max_cols > 1 and all(not r[-1] for r in padded):
            padded = [r[:-1] for r in padded]
            max_cols -= 1
    else:
        while max_cols > 1 and all(not r[0] for r in padded):
            padded = [r[1:] for r in padded]
            max_cols -= 1
            spans = {(rr, cc - 1): v for (rr, cc), v in spans.items() if cc > 0}
        while max_cols > 1 and all(not r[-1] for r in padded):
            padded = [r[:-1] for r in padded]
            max_cols -= 1
            spans = {k: v for k, v in spans.items() if k[1] + v[1] <= max_cols}
    if max_cols < 2:
        return "\n".join(r[0] for r in padded if r[0])
    # Clean any inline rubric tail inside data cells
    padded = [[_strip_cell_rubric(c) for c in r] for r in padded]
    if not hr:
        c00 = padded[0][0].strip()
        if len(padded) == 2 and re.match(r"^(?:[xtnNa]|x\s*[–-]\s*a|mx\s*[–-]\s*n|直線|t\s*\(|a\s*\()", c00, re.I):
            hr, hc = 1, 1
        elif not c00:
            hr, hc = 1, 1
        elif re.match(r"^(?:多項式|二次方程|直線|斜率|開口方向|項目|組別)", c00):
            hr, hc = 1, 0
        else:
            hr, hc = 1, 1 if len(padded) <= 3 else 0
    return _register_native_table(padded, header_rows=hr, header_cols=hc, spans=spans or None)


def _table_text(blk: dict) -> str:
    rows = blk.get("rows") or []
    if not rows:
        return ""
    # 0. Single-row layout table holding paired `(a) <img/text> | (b) <img/text>` (e.g. qb_qb_15_07):
    #    preserve each subpart label paired with its image on separate lines!
    if len(rows) == 1:
        raw_cells = [(c or "").replace("\n", " ").strip() for c in rows[0]]
        lbl_idxs = [ci for ci, c in enumerate(raw_cells) if re.match(r"^\([a-f]\)(?:\s|$)", c)]
        if len(lbl_idxs) >= 2:
            lines_out = []
            for li, start_ci in enumerate(lbl_idxs):
                end_ci = lbl_idxs[li + 1] if li + 1 < len(lbl_idxs) else len(raw_cells)
                seg = " ".join(c for c in raw_cells[start_ci:end_ci] if c).strip()
                if seg:
                    lines_out.append(seg)
            return "\n".join(lines_out)
    # Extract any embedded [[IMG:...]] / [[DRAWING...]] tags out of table cells so the grid stays pure data
    extra_media = []
    cleaned_rows = []
    for r in rows:
        cr = []
        for c in r:
            cs = (c or "").replace("\n", " ").strip()
            for im in re.findall(r"\[\[IMG:[^\]]+\]\]", cs):
                extra_media.append(im)
            cs = re.sub(r"\[\[(?:IMG|DRAWING)[^\]]*\]\]", "", cs).strip()
            cr.append(cs)
        if any(cr):
            cleaned_rows.append(cr)
    if not cleaned_rows:
        return "\n".join(extra_media)
    # 1. Detect 2-column question-part layout table (e.g. BasicWS 1.1 Q5: `(a) ... | (b) ...` / `(c) ... | (d) ...`)
    #    where cells hold independent sub-questions rather than a data table -> flatten into paragraphs!
    non_empty_cells = [c for r in cleaned_rows for c in r if c]
    if non_empty_cells and sum(1 for c in non_empty_cells if re.match(r"^\([a-f]\)\s+\S", c)) >= 2:
        if all(re.match(r"^\([a-f]\)\s+\S", c) or re.search(r"有理數|無理數|____", c) for c in non_empty_cells):
            lines_out = []
            for r in cleaned_rows:
                for c in r:
                    if c:
                        lines_out.append(c)
            if extra_media:
                lines_out.extend(extra_media)
            return "\n".join(lines_out)
    # 2. Detect single-row/trivial layout fragment like `['(d)', '']`
    if len(cleaned_rows) == 1:
        line = " ".join(c for c in cleaned_rows[0] if c).strip()
        if extra_media:
            return (line + "\n" + "\n".join(extra_media)).strip()
        return line
    # 3. Strip lone question-number prefix in top-left cell (e.g. `2.` in LessonWS_4A05_Ans_c) when col 0 is blank below
    if (
        len(cleaned_rows[0]) >= 3
        and re.fullmatch(r"\d{1,3}\.", cleaned_rows[0][0])
        and all(len(r) == 0 or not r[0] for r in cleaned_rows[1:])
    ):
        cleaned_rows[0] = [""] + cleaned_rows[0][1:]
    # 4. Reconstruct merged multi-row headers (Pattern A/B/C) BEFORE padding uneven rows!
    merged_rows, m_hr, m_hc, m_spans = _reconstruct_merged_headers(cleaned_rows)
    if m_spans:
        tok = _trim_and_register_table(merged_rows, spans=m_spans, hr=m_hr, hc=m_hc)
        return ("\n".join([tok] + extra_media)).strip()
    max_cols = max(len(r) for r in cleaned_rows)
    padded = [r + [""] * (max_cols - len(r)) for r in cleaned_rows]
    # Trim leading all-empty columns BEFORE checking for `(a)` / `(b)` leading subpart labels!
    while max_cols > 1 and all(not r[0] for r in padded):
        padded = [r[1:] for r in padded]
        max_cols -= 1
    # 5. Detect side-by-side `(a)` & `(b)` sub-tables in one Word table (e.g. BasicWS 3.1 Q3) -> split into TWO native tables!
    if (
        max_cols >= 6
        and re.fullmatch(r"\(a\)", padded[0][0])
        and all(not r[0] for r in padded[1:])
    ):
        b_col = next((ci for ci in range(2, max_cols - 1) if re.fullmatch(r"\(b\)", padded[0][ci]) and all(not r[ci] for r in padded[1:])), None)
        if b_col is not None:
            left_rows = [r[1:b_col] for r in padded]
            right_rows = [r[b_col + 1:] for r in padded]
            tok_a = _trim_and_register_table(left_rows)
            tok_b = _trim_and_register_table(right_rows)
            parts_out = [f"(a) {tok_a}".strip(), f"(b) {tok_b}".strip()] + extra_media
            return "\n".join(p for p in parts_out if p)
    # Check if col 0 holds ONLY a single leading subpart label like `(a)`/`(b)` at (0,0) with blank below -> pull label outside!
    lead_lbl = ""
    if max_cols >= 3 and re.fullmatch(r"\([a-f]\)", padded[0][0]) and all(not r[0] for r in padded[1:]):
        lead_lbl = padded[0][0]
        padded = [r[1:] for r in padded]
        max_cols -= 1
    tok = _trim_and_register_table(padded)
    parts_out = []
    if lead_lbl and tok:
        parts_out.append(f"{lead_lbl} {tok}")
    elif lead_lbl:
        parts_out.append(lead_lbl)
    elif tok:
        parts_out.append(tok)
    parts_out.extend(extra_media)
    return "\n".join(parts_out)


def _expand_mcq_group_tables(blocks: list[dict], group_headers) -> list[dict]:
    if not group_headers:
        return blocks
    out = []
    group = "main"
    for blk in blocks:
        if blk.get("type") == "p":
            mt = match_text_of(blk.get("text", ""))
            for rx, gname in group_headers:
                m_g = re.match(rx, mt)
                if m_g:
                    group = gname(m_g) if callable(gname) else gname
                    break
            out.append(blk)
        elif blk.get("type") == "tbl" and group == "MCQ":
            for row in blk.get("rows") or []:
                for cell in row:
                    for ln in (cell or "").split("\n"):
                        if ln.strip():
                            out.append({"type": "p", "text": ln.strip()})
        else:
            out.append(blk)
    return out


def _expand_numbered_tables(blocks: list[dict]) -> list[dict]:
    out = []
    for blk in blocks:
        if blk.get("type") == "tbl":
            lines = [ln.strip() for row in (blk.get("rows") or []) for cell in row
                     for ln in (cell or "").split("\n") if ln.strip()]
            numbered = [ln for ln in lines if Q_START_RE.match(ln) or re.match(r"^\d{1,3}\.\s*$", ln)]
            if len(numbered) >= 2:
                for ln in lines:
                    out.append({"type": "p", "text": ln})
                continue
        out.append(blk)
    return out


def _expand_soft_breaks(blocks: list[dict], extra_header_res=None) -> list[dict]:
    """Split soft-break (\\n) paragraphs when a sub-line starts an option (A.-D.),
    a numbered question, or a section/group header; also split glued '...。A.\\t'."""
    out = []
    for blk in blocks:
        if blk.get("type") != "p":
            out.append(blk)
            continue
        raw = blk.get("text", "")
        # Split glued stem + "A.\t..." (e.g. "求 a 的值。A.\t-6")
        raw = re.sub(r"([。？?!.])\s*(A\.\s+)", r"\1\n\2", raw)
        if "\n" not in raw:
            out.append({**blk, "text": raw})
            continue
        sublines = raw.split("\n")
        should_split = any(
            OPT_LINE_RE.match(re.sub(r"^\[\[DRAWING\]\]\s*", "", ln.strip()))
            or Q_START_RE.match(ln.strip())
            or (extra_header_res and any(re.match(rx, match_text_of(ln)) for rx, _ in extra_header_res))
            for ln in sublines[1:]
        )
        if should_split:
            for ln in sublines:
                if ln.strip():
                    out.append({**blk, "text": ln.strip()})
        else:
            out.append({**blk, "text": raw})
    return out


def _parse_drawing_inline_opts(raw: str):
    """Handle vector-figure inline options like 'A.[[DRAWING y|x|O]]B.[[DRAWING...]]C.[[DRAWING...]]D.[[DRAWING...]]'."""
    s = re.sub(r"^\[\[DRAWING\]\]\s*", "", raw.strip())
    ms = list(re.finditer(r"(?:^|(?<=[\]\]\s]))([A-D])\.\s*", s))
    if [m.group(1) for m in ms] != ["A", "B", "C", "D"]:
        return None
    out = []
    for i, m in enumerate(ms):
        end = ms[i + 1].start() if i + 1 < len(ms) else len(s)
        out.append((m.group(1), s[m.end():end].strip()))
    return out


def _split_two_col_paras(blocks: list[dict]) -> list[dict]:
    out = []
    seg_re = re.compile(r"(?:^|\t+|(?<=_{3})\s+)(\d{1,3})\.\s+")
    for blk in blocks:
        if blk.get("type") != "p":
            out.append(blk)
            continue
        raw = blk.get("text", "")
        tag_spans = [(m.start(), m.end()) for m in re.finditer(r"\[\[[^\]]*\]\]", raw)]

        def _inside(pos):
            return any(a <= pos < b for a, b in tag_spans)

        matches = [m for m in seg_re.finditer(raw) if not _inside(m.start())]
        qns = [int(m.group(1)) for m in matches]
        sequential = len(qns) >= 2 and all(qns[i] + 1 == qns[i + 1] for i in range(len(qns) - 1))
        if not sequential:
            # Also split single trailing "___  2. ..." where 1st part has no leading number
            m_tr = re.search(r"(_{3,})\s+(\d{1,3}\.\s+\S.*)$", raw)
            if m_tr and not _inside(m_tr.start()):
                left = raw[:m_tr.start(1) + len(m_tr.group(1))].strip()
                right = m_tr.group(2).strip()
                if left:
                    out.append({"type": "p", "text": left})
                if right:
                    out.append({"type": "p", "text": right})
                continue
            out.append(blk)
            continue
        if matches[0].start() > 0:
            prefix = raw[:matches[0].start()].strip()
            if prefix:
                out.append({"type": "p", "text": prefix})
        for i, m in enumerate(matches):
            end = matches[i + 1].start() if i + 1 < len(matches) else len(raw)
            seg = raw[m.start():end].strip().strip("\t").strip()
            if seg:
                out.append({"type": "p", "text": seg})
    return out


def _extract_table_mcq_opts(blk: dict) -> dict | None:
    """If a Word table encodes MCQ choices (rows starting with A., B., C., D.), extract clean 4-option dict."""
    rows = blk.get("rows") or []
    if len(rows) < 4:
        return None
    hdr = None
    data_rows = rows
    c0_first = match_text_of(rows[0][0]) if rows[0] else ""
    if not re.match(r"^A\.$", c0_first):
        hdr = [match_text_of(c).replace("\n", " ").strip() for c in rows[0]]
        data_rows = rows[1:]
    if len(data_rows) != 4:
        return None
    opts = {}
    for idx, r in enumerate(data_rows):
        if not r:
            return None
        lbl = match_text_of(r[0])
        exp = f"{chr(ord('A') + idx)}."
        if lbl != exp:
            return None
        vals = [c.replace("\n", " ").strip() for c in r[1:]]
        if hdr and len(hdr) >= len(r):
            parts = []
            for h, v in zip(hdr[1:], vals):
                if h and v:
                    parts.append(f"{h} = {v}")
                elif v:
                    parts.append(v)
            opts[exp[0]] = "，".join(parts)
        else:
            opts[exp[0]] = "；".join(v for v in vals if v)
    return opts if len(opts) == 4 else None


def parse_numbered_stems(blocks: list[dict], group_headers=None) -> list[dict]:
    blocks = _expand_mcq_group_tables(blocks, group_headers)
    blocks = _expand_numbered_tables(blocks)
    blocks = _expand_soft_breaks(blocks, extra_header_res=group_headers)
    pre = p1b._preprocess_blocks_for_parse(strip_badge_blocks(blocks))
    pre = _split_two_col_paras(pre)
    items = []
    cur = None
    last_qn = 0
    group = "main"
    group_changed = False
    active_instr = None  # [text, lo, hi]
    collecting_instr = False
    pending = []
    in_objectives = False

    def flush():
        nonlocal cur
        if cur and (cur["stem_lines"] or cur["opts"]):
            items.append(cur)
        cur = None

    for blk in pre:
        if blk.get("type") == "tbl":
            if cur is not None:
                tbl_opts = _extract_table_mcq_opts(blk) if not cur["opts"] else None
                if tbl_opts:
                    cur["opts"].update(tbl_opts)
                else:
                    tt = _table_text(blk)
                    if tt.strip():
                        cur["stem_lines"].append(tt)
            continue
        raw = blk.get("text", "")
        mt = match_text_of(raw)
        if not mt:
            if TAG_RE.search(raw):
                if cur is not None and not cur["opts"]:
                    cur["stem_lines"].append(raw.strip())
                    cur["has_drawing"] = True
                elif cur is not None and cur["opts"]:
                    pending.append(raw.strip())
                elif items:
                    pending.append(raw.strip())
            continue
        if re.match(r"^重點[:：]", mt):
            in_objectives = True
            continue
        if re.match(r"^要點提示\s*$", mt):
            in_objectives = True
            continue
        if group_headers:
            handled = False
            for rx, gname in group_headers:
                m_g = re.match(rx, mt)
                if m_g:
                    new_g = gname(m_g) if callable(gname) else gname
                    if new_g != group:
                        group = new_g
                        group_changed = True
                    handled = True
                    break
            if handled:
                in_objectives = False
                continue
        if CUSTOM_SKIP_RE.match(mt) or base.HEADER_SKIP_RE.match(mt):
            continue
        if in_objectives and cur is None and not items:
            # Exit objectives immediately if an instruction range header like `對於給定的... (1 - 2)` appears!
            if INSTR_RANGE_RE.match(mt) and len(mt) >= 6:
                in_objectives = False
            else:
                # Skip ALL objective / Key Points bullets (never skip real questions containing `給定`/`下列`/`考慮`/`設 `/`已知`/`圖像`)
                if re.match(r"^\d{1,2}\.\s*(?:理解|討論|認識|掌握|學會|學習|探究|運用|利用|繪畫|解|求|判斷|找出|了解|知道|由直線|因式定理|餘式定理|重温|點斜式|兩點式|斜截式)", mt) and not any(k in mt for k in ("下列", "考慮", "設 ", "已知", "給定")):
                    continue
                if re.match(r"^\([a-z]\)\s*(?:若\s*f|反過來說|\(i\)\s*y\s*截距)", mt):
                    continue
                # Only exit objectives when a real Question 1 starts!
                if re.match(r"^1\.\s+", mt) or re.match(r"^1\.\s*$", mt):
                    in_objectives = False
                else:
                    continue
        if cur is None and not items and re.match(r"^\d{1,2}\.\s*(?:理解|討論|認識|掌握|學會|學習|探究|利用|了解|知道|重温|解與)", mt) and "$" not in mt and not any(k in mt for k in ("下列", "給定")):
            continue
        if re.match(r"^(?:Solution\s*){1,2}$", mt, re.I) or re.match(r"^(?:解|題解)\s*[:：]?\s*$", mt):
            continue
        if re.match(r"^(?:End\s+of|~\s*End|END\s*$|全卷完|完\s*$)", mt, re.I):
            continue
        m_instr = INSTR_RANGE_RE.match(mt)
        if m_instr and len(m_instr.group(1)) >= 4 and not Q_START_RE.match(mt):
            active_instr = [mt, int(m_instr.group(2)), int(m_instr.group(3))]
            collecting_instr = True
            continue
        if active_instr and collecting_instr and re.match(r"^\([a-z]\)\s+\S", mt):
            active_instr[0] = active_instr[0] + "\n" + raw.strip()
            continue
        first_line = mt.split("\n")[0]
        m_q = Q_START_RE.match(first_line)
        m_nodot = None
        if not m_q:
            # Handle publisher typo missing "." after question number (e.g. `56\t設 k 為一個常數...` in Add_Rev 4A05)
            # Guard: require Chinese prose in body so stem-and-leaf rows like `11\t0 1 1 3 4 5` or `12\t4 8` are never split!
            m_nd = re.match(r"^(\d{1,3})\t+(?=\S)(.*)$", first_line)
            if m_nd and int(m_nd.group(1)) == last_qn + 1 and re.search(r"[\u4e00-\u9fff]{2,}", m_nd.group(2)):
                m_nodot = m_nd
        m_bare = None if (m_q or m_nodot) else re.match(r"^(\d{1,3})\.\s*$", first_line)
        if m_q or m_nodot or m_bare:
            m_hit = m_q or m_nodot or m_bare
            qn = int(m_hit.group(1))
            accept = (
                cur is None
                or qn == last_qn + 1
                or group_changed
                or (qn == 1 and last_qn >= 3)
            )
            if accept:
                flush()
                in_objectives = False
                collecting_instr = False
                seed_lines = []
                if active_instr and active_instr[1] <= qn <= active_instr[2]:
                    seed_lines.append(active_instr[0])
                seed_lines.extend(pending)
                pending = []
                rest = (m_q or m_nodot).group(2).strip() if (m_q or m_nodot) else ""
                tags = "".join(re.findall(r"\[\[(?:IMG|DRAWING)[^\]]*\]\]", raw))
                seed_lines.append((tags + rest).strip() if tags and "[[DRAWING]]" != tags.strip() else rest)
                for extra in mt.split("\n")[1:]:
                    if extra.strip():
                        seed_lines.append(extra.strip())
                cur = {
                    "orig_qnum": qn,
                    "group": group,
                    "stem_lines": [x for x in seed_lines if x],
                    "opts": {},
                    "has_drawing": bool(blk.get("_orig_has_drawing")) or ("[[DRAWING" in raw and tags.strip() not in ("", "[[DRAWING]]")),
                }
                last_qn = qn
                group_changed = False
                continue
        if cur is None:
            continue
        if blk.get("_orig_has_drawing"):
            cur["has_drawing"] = True
        stripped = re.sub(r"^\[\[DRAWING\]\]\s*", "", raw.strip())
        drw_opts = _parse_drawing_inline_opts(raw) if not cur["opts"] else None
        if drw_opts:
            for lbl, val in drw_opts:
                cur["opts"][lbl] = val
            cur["has_drawing"] = True
        else:
            m_opt = OPT_LINE_RE.match(stripped)
            if m_opt and (not cur["opts"] or m_opt.group(1) not in cur["opts"] or len(cur["opts"]) < 4):
                cur["opts"][m_opt.group(1)] = m_opt.group(2).strip()
            else:
                in_opts = p1b.parse_inline_options_1b(raw)
                if in_opts and not cur["opts"]:
                    for lbl, val in in_opts:
                        cur["opts"][lbl] = val
                else:
                    cur["stem_lines"].append(raw.strip())
    flush()
    return items


def parse_numbered_map(blocks: list[dict], group_headers=None) -> dict:
    blocks = _expand_soft_breaks(blocks, extra_header_res=group_headers)
    pre = p1b._preprocess_blocks_for_parse(strip_badge_blocks(blocks))
    out = {}
    cur_key = None
    group = "main"
    group_changed = False
    dup_shift = 0  # Auto-increments when publisher prints duplicate consecutive qnum (e.g. `1, 2, 2, 3, 4, 5` -> `1..6`)

    def key_for(qn):
        return (group, qn) if group_headers else qn

    for blk in pre:
        if blk.get("type") == "tbl":
            # Table whose first cell starts with "N." (e.g. BasicWS Ans tables "5. | a | b | c | 根" or "2. | 斜率 | ...")
            rows = blk.get("rows") or []
            if rows and rows[0]:
                c0 = match_text_of(rows[0][0])
                # Accept "4." and "4. (a)" first-cell forms (the latter starts a
                # new numbered solution whose table header row carries the x-values;
                # missing it would swallow the whole table into the previous item).
                m_tn = re.match(r"^(\d{1,3})\.\s*(?:\(([a-z])\))?\s*$", c0)
                if m_tn:
                    qn = int(m_tn.group(1))
                    part_lbl = m_tn.group(2)
                    cur_key = key_for(qn)
                    out.setdefault(cur_key, [])
                    # Preserve the answer/solution table as a native `_type: "table"` (strip question number from [0][0])
                    tbl_rows = [list(r) for r in rows]
                    tbl_rows[0][0] = ""
                    tt = _table_text({"type": "tbl", "rows": tbl_rows})
                    if tt.strip():
                        if part_lbl:
                            out[cur_key].append(f"({part_lbl}) {tt}")
                        else:
                            out[cur_key].append(tt)
                    group_changed = False
                    continue
            if cur_key is not None:
                tt = _table_text(blk)
                if tt.strip():
                    out[cur_key].append(tt)
            continue
        raw = blk.get("text", "")
        mt = match_text_of(raw)
        if not mt:
            continue
        if group_headers:
            handled = False
            for rx, gname in group_headers:
                m_g = re.match(rx, mt)
                if m_g:
                    new_g = gname(m_g) if callable(gname) else gname
                    if new_g != group:
                        group = new_g
                        group_changed = True
                    handled = True
                    break
            if handled:
                continue
        if CUSTOM_SKIP_RE.match(mt) or base.HEADER_SKIP_RE.match(mt):
            continue
        first_line = mt.split("\n")[0]
        # Handle publisher omitting question number on MCQ solution line (e.g. `答案：B` right after Q9 in Add_Rev_4A05_Sol)
        if group_headers and group == "MCQ" and cur_key is not None and re.match(r"^答案[:：]\s*[A-D]\s*$", first_line):
            prev_lines = out.get(cur_key) or []
            if any(re.match(r"^答案[:：]\s*[A-D]\b", pl.strip()) for pl in prev_lines):
                cur_qn = cur_key[1] if isinstance(cur_key, tuple) else cur_key
                cur_key = key_for((cur_qn or 0) + 1)
                out.setdefault(cur_key, []).append(first_line)
                continue
        m_q = Q_START_RE.match(first_line)
        m_bare = None if m_q else re.match(r"^(\d{1,3})\.\s*$", first_line)
        if m_q or m_bare:
            raw_qn = int((m_q or m_bare).group(1))
            cur_qn = cur_key[1] if isinstance(cur_key, tuple) else cur_key
            if not group_headers and cur_qn is not None and raw_qn == 1 and cur_qn >= 2:
                dup_shift = 0
            elif not group_headers and cur_qn is not None and (raw_qn + dup_shift) == cur_qn and out.get(cur_key):
                # Publisher misnumbered next question with same number as previous (e.g. 4A01 Sec 2 Quiz Marking: 1, 2, 2, 3, 4, 5)
                dup_shift += 1
            qn = raw_qn + (dup_shift if not group_headers else 0)
            accept = (
                cur_key is None
                or group_changed
                or qn == (cur_qn or 0) + 1
                or (raw_qn == 1 and (cur_qn or 0) >= 2)
                or (cur_qn is not None and cur_qn < qn <= cur_qn + 5 and out.get(cur_key))
            )
            if accept:
                if raw_qn == 1 and (cur_qn or 0) >= 2:
                    qn = 1
                base_text = m_q.group(2).strip() if m_q else ""
                if m_bare:
                    seed_raw = re.sub(r"^\s*\d{1,3}\.\s*", "", raw).strip()
                    if seed_raw and TAG_RE.search(seed_raw):
                        base_text = seed_raw
                segments = [(qn, base_text)]
                for mm in re.finditer(r"\t+(\d{1,3})\.\s+", first_line):
                    nxt = int(mm.group(1))
                    if nxt == segments[-1][0] + 1:
                        segments.append((nxt, first_line[mm.end():].strip()))
                if len(segments) > 1:
                    bounds = []
                    for mm in re.finditer(r"(?:^|\t+)(\d{1,3})\.\s+", first_line):
                        bounds.append((int(mm.group(1)), mm.start(), mm.end()))
                    segments = []
                    for bi, (bqn, _bs, be) in enumerate(bounds):
                        bend = bounds[bi + 1][1] if bi + 1 < len(bounds) else len(first_line)
                        segments.append((bqn, first_line[be:bend].strip().strip("\t").strip()))
                rest_lines = [ln.strip() for ln in mt.split("\n")[1:] if ln.strip()]
                for sqn, sval in segments:
                    cur_key = key_for(sqn)
                    out.setdefault(cur_key, [])
                    if sval:
                        out[cur_key].append(sval)
                for rl in rest_lines:
                    out[cur_key].append(rl)
                group_changed = False
                continue
        if cur_key is not None:
            out[cur_key].append(raw.strip())
    return out


def copy_fig_to_mod(raw_fn: str, mod_fig_dir: str, extent_px=None):
    src = os.path.join(RAW_MEDIA_DIR, raw_fn)
    if not os.path.exists(src):
        return None
    # Check content-MD5 exclusion list (decorative icons / blank fragments)
    excl_md5 = ICON_EXCLUSIONS.get("excluded_md5") if isinstance(ICON_EXCLUSIONS, dict) else None
    if excl_md5:
        content_h = hashlib.md5(open(src, "rb").read()).hexdigest()[:12]
        if content_h in excl_md5 or content_h[:10] in excl_md5:
            return None
    os.makedirs(mod_fig_dir, exist_ok=True)
    stem, ext = os.path.splitext(raw_fn)
    short_hash = hashlib.md5(raw_fn.encode("utf-8")).hexdigest()[:10]
    safe_tail = re.sub(r"[^A-Za-z0-9_]+", "_", stem)[-20:].strip("_")
    dst_fn = f"{safe_tail}_{short_hash}{ext.lower() or '.png'}"
    if f"{os.path.basename(os.path.dirname(mod_fig_dir))}/{dst_fn}" in ICON_EXCLUSIONS:
        return None
    dst = os.path.join(mod_fig_dir, dst_fn)
    if not os.path.exists(dst):
        shutil.copy2(src, dst)
    mod_name = os.path.basename(os.path.dirname(mod_fig_dir))
    url = f"/workspaces/{BOOK_ID}/{mod_name}/figures/{dst_fn}"
    w_css, h_css = 220, None
    if extent_px and isinstance(extent_px, (list, tuple)) and len(extent_px) == 2:
        try:
            ew, eh = float(extent_px[0]), float(extent_px[1])
            if ew > 0 and eh > 0:
                lw, lh = ew * 1.35, eh * 1.35
                if lw > 440:
                    r_ = 440.0 / lw
                    lw, lh = lw * r_, lh * r_
                if lh > 250:
                    r_ = 250.0 / lh
                    lw, lh = lw * r_, lh * r_
                if lw < 84 and ew >= 40:
                    r_ = 84.0 / lw
                    lw, lh = lw * r_, lh * r_
                w_css = int(round(lw))
                h_css = int(round(lh))
        except Exception:
            pass
    return {"file": dst_fn, "url": url, "local_path": dst, "width": f"{w_css}px", "width_int": w_css, "height_int": h_css}


def _norm_zh_text(txt: str) -> str:
    return re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", (txt or "").lower())


def build_page_index(mod_key: str):
    mod_dir = os.path.join(WS_DIR, mod_key)
    pm_path = os.path.join(mod_dir, "page_map.json")
    pdf_path = os.path.join(mod_dir, "merged_source.pdf")
    if not (os.path.exists(pm_path) and os.path.exists(pdf_path)):
        return None
    pm = json.load(open(pm_path, encoding="utf-8"))
    by_key = {e["key"]: e for e in pm.get("entries", [])}
    doc = fitz.open(pdf_path)
    norm_pages = {}
    for pno in range(1, len(doc) + 1):
        txt = doc[pno - 1].get_text("text")
        norm_pages[pno] = _norm_zh_text(txt)
    doc.close()
    return {"total_pages": len(norm_pages), "by_key": by_key, "norm_pages": norm_pages}


def locate_page_mono(page_idx, entry_key, orig_qn, probe_text, min_page=0, max_span=0, fallback=None, orig_id=None):
    if not page_idx or not entry_key:
        return fallback
    e = page_idx["by_key"].get(entry_key)
    if not e:
        return fallback
    p_lo = max(int(e["start_page"]), min_page or int(e["start_page"]))
    p_hi = int(e["end_page"])
    if max_span and p_lo + max_span < p_hi:
        p_hi = p_lo + max_span
    if p_lo > p_hi:
        p_lo = int(e["start_page"])
        p_hi = int(e["end_page"])
    if p_lo == p_hi:
        return p_lo
    # Exact orig_id hit (QBW 4A01A001)
    if orig_id:
        oid = orig_id.lower()
        for pno in range(p_lo, p_hi + 1):
            if oid in page_idx["norm_pages"].get(pno, ""):
                return pno
    plain = re.sub(r"\$[^$]*\$", "", probe_text or "")
    norm = _norm_zh_text(plain)
    probes = []
    if len(norm) >= 14:
        probes.append(norm[:14])
        probes.append(norm[4:16])
    if len(norm) >= 8:
        probes.append(norm[:8])
    grams = [norm[i:i + 4] for i in range(0, min(len(norm) - 3, 40), 3)] if len(norm) >= 4 else []
    best_p, best_sc = None, 0
    for pno in range(p_lo, p_hi + 1):
        ptxt = page_idx["norm_pages"].get(pno, "")
        for pr in probes:
            if pr and pr in ptxt:
                return pno
        if grams:
            sc = sum(1 for g in grams if g in ptxt)
            if sc > best_sc:
                best_sc, best_p = sc, pno
    if best_p is not None and best_sc >= max(2, len(grams) // 3):
        return best_p
    return fallback if fallback is not None else p_lo


def load_draft(key: str):
    p = os.path.join(DRAFT_DIR, f"{key}.json")
    if not os.path.exists(p):
        return None
    with open(p, encoding="utf-8") as f:
        return json.load(f)


# ---------------------------------------------------------------------------
# Module-specific item producers
# ---------------------------------------------------------------------------

def items_from_stems_and_marking(stem_blocks, marking_blocks):
    stems = parse_numbered_stems(stem_blocks)
    if marking_blocks is None:
        return [{"orig_qnum": s["orig_qnum"], "stem_lines": s["stem_lines"], "opts": s["opts"],
                 "ans_raw": None, "sol_raw": None, "mc_letter": None,
                 "has_drawing": s.get("has_drawing", False)} for s in stems]
    segmap = parse_numbered_map(marking_blocks)

    out = []
    for s in stems:
        # Strict 1-to-1 orig_qnum pairing (NEVER fuzzy-swap question numbers across Marking!)
        seg_lines = segmap.get(s["orig_qnum"]) or []
        mc_letter = None
        sol_lines = seg_lines
        if seg_lines:
            first0 = re.sub(r"\t+[1-9][AM].*$", "", seg_lines[0]).strip()
            m_l = re.match(r"^([A-D])(?:\s+[1-9][AM].*)?$", first0)
            if m_l:
                mc_letter = m_l.group(1)
                sol_lines = seg_lines[1:]
        sol_raw = strip_mark_tokens("\n".join(sol_lines), is_analysis=True) if sol_lines else ""
        if not mc_letter and s["opts"] and sol_raw:
            m_ans = re.search(r"(?:答案(?:是|為|[:：])|answer\s+is)\s*([A-D])\b", sol_raw, re.I)
            if m_ans:
                mc_letter = m_ans.group(1).upper()
        stem_lines = list(s["stem_lines"])
        opts = dict(s["opts"])
        # Handle Paper II MCQs whose 4 choices had Word auto-numbering omitted (e.g. `2025 Paper II Q5`: 只有 I 及 II / III / ...)
        if mc_letter and not opts and len(stem_lines) >= 5:
            cand = stem_lines[-4:]
            if all(len(match_text_of(x)) <= 60 and not re.match(r"^(?:I|II|III)\.", match_text_of(x)) for x in cand):
                if any("只有" in x or "及" in x for x in cand):
                    opts = {chr(ord("A") + i): re.sub(r"^\[\[DRAWING\]\]\s*", "", cand[i]).strip() for i in range(4)}
                    stem_lines = stem_lines[:-4]
        out.append({
            "orig_qnum": s["orig_qnum"], "stem_lines": stem_lines, "opts": opts,
            "ans_raw": None, "sol_raw": sol_raw or None, "mc_letter": mc_letter,
            "has_drawing": s.get("has_drawing", False), "_derive_from_sol": mc_letter is None,
        })
    return out


def items_qbw(qs_sol_blocks, default_ch: int = 1):
    qs_sol_blocks = _expand_soft_breaks(qs_sol_blocks)
    pre = p1b._preprocess_blocks_for_parse(strip_badge_blocks(qs_sol_blocks))
    items = []
    cur = None
    level = 1
    sec = f"{default_ch}.1"
    state = "stem"

    def flush():
        nonlocal cur
        if cur and (cur["stem_lines"] or cur["sol_lines"]):
            items.append(cur)
        cur = None

    lv_map = {"一": 1, "二": 2, "三": 3, "1": 1, "2": 2, "3": 3}
    for blk in pre:
        if blk.get("type") == "tbl":
            if cur is not None:
                tbl_opts = _extract_table_mcq_opts(blk) if (state == "stem" and not cur["opts"]) else None
                if tbl_opts:
                    cur["opts"].update(tbl_opts)
                else:
                    tt = _table_text(blk)
                    if tt.strip():
                        (cur["stem_lines"] if state == "stem" else cur["sol_lines"]).append(tt)
            continue
        raw = blk.get("text", "")
        mt = match_text_of(raw)
        if not mt:
            if cur is not None and TAG_RE.search(raw):
                (cur["stem_lines"] if state == "stem" else cur["sol_lines"]).append(raw.strip())
                cur["has_drawing"] = True
            continue
        m_lv = re.match(r"^程度([一二三123])\s*題目\s*$", mt) or re.match(r"^Level\s+(\d)\s+Questions?\s*$", mt, re.I)
        if m_lv:
            flush()
            level = lv_map.get(m_lv.group(1), 1)
            state = "stem"
            continue
        if re.match(r"^多項選擇題\s*$", mt):
            flush()
            state = "stem"
            continue
        m_sec = re.match(r"^§\s*(\d\.\d)\s*(.*)$", mt)
        if m_sec:
            flush()
            sec = m_sec.group(1)
            state = "stem"
            continue
        if re.match(r"^第\s*\d+\s*章\b", mt) or re.match(r"^Chapter\s+\d+\b", mt):
            continue
        m_id = re.match(r"^\((4A\d{2}[A-Z]\d{3})\)\s*(.*)$", mt)
        if m_id:
            flush()
            cur = {
                "orig_id": m_id.group(1), "level": level, "sec": sec,
                "stem_lines": [m_id.group(2).strip()] if m_id.group(2).strip() else [],
                "sol_lines": [], "opts": {}, "has_drawing": bool(blk.get("_orig_has_drawing")),
            }
            state = "stem"
            continue
        if cur is None:
            continue
        if re.match(r"^(?:解|題解|Solution)\s*[:：]?\s*$", mt, re.I):
            state = "sol"
            continue
        if re.match(r"^[（(]\d+\s*(?:marks?|分)[)）]\s*$", mt, re.I):
            continue
        if blk.get("_orig_has_drawing"):
            cur["has_drawing"] = True
        if state == "stem":
            if len(cur["opts"]) == 4 and re.fullmatch(r"[A-D]", mt):
                state = "sol"
                cur["sol_lines"].append(raw.strip())
                continue
            drw_opts = _parse_drawing_inline_opts(raw) if not cur["opts"] else None
            if drw_opts:
                for lbl, val in drw_opts:
                    cur["opts"][lbl] = val
                cur["has_drawing"] = True
                continue
            m_opt = OPT_LINE_RE.match(re.sub(r"^\[\[DRAWING\]\]\s*", "", raw.strip()))
            if m_opt and m_opt.group(1) not in cur["opts"]:
                cur["opts"][m_opt.group(1)] = m_opt.group(2).strip()
            else:
                in_opts = p1b.parse_inline_options_1b(raw)
                if in_opts and not cur["opts"]:
                    for lbl, val in in_opts:
                        cur["opts"][lbl] = val
                else:
                    cur["stem_lines"].append(raw.strip())
        else:
            cur["sol_lines"].append(raw.strip())
    flush()
    out = []
    for it in items:
        sol_raw = strip_mark_tokens("\n".join(it["sol_lines"]), is_analysis=True)
        mc_letter = None
        if len(it["opts"]) == 4 and sol_raw:
            m_l = re.search(r"(?:^|\n)\s*([A-D])\s*(?:$|\n)", sol_raw)
            if not m_l:
                m_l = re.search(r"(?:答案(?:是|為|[:：])|answer\s+is)\s*([A-D])\b", sol_raw, re.I)
            if m_l:
                mc_letter = m_l.group(1).upper()
        out.append({
            "orig_qnum": 0, "orig_id": it["orig_id"], "sec": it["sec"] or f"{default_ch}.1",
            "stem_lines": it["stem_lines"], "opts": it["opts"],
            "ans_raw": None, "sol_raw": sol_raw or None, "mc_letter": mc_letter,
            "has_drawing": it["has_drawing"], "_derive_from_sol": mc_letter is None,
        })
    return out


def _mcq_answers_map(blocks) -> dict:
    txt = []
    for blk in blocks:
        if blk.get("type") == "tbl":
            for row in blk.get("rows") or []:
                txt.extend(row)
        else:
            txt.append(blk.get("text", ""))
    joined = "\n".join(txt)
    return {int(n): letter for n, letter in re.findall(r"(\d{1,3})\.\s*([A-D])\b", joined)}


def items_mcq_training(q_blocks, ans_blocks, sol_blocks):
    # Expand soft line breaks inside paragraphs so `第 4 題 ...\n已知...` splits cleanly into question header + stem!
    expanded_q = []
    for blk in q_blocks:
        if blk.get("type") == "p" and "\n" in (blk.get("text") or ""):
            for ln in blk["text"].split("\n"):
                if ln.strip():
                    expanded_q.append({"type": "p", "text": ln.strip()})
        else:
            expanded_q.append(blk)
    pre = p1b._preprocess_blocks_for_parse(strip_badge_blocks(expanded_q))
    ans_map = _mcq_answers_map(ans_blocks) if ans_blocks else {}
    sol_map = parse_numbered_map(sol_blocks) if sol_blocks else {}
    groups = []
    cur = None
    for blk in pre:
        if blk.get("type") == "p":
            mt = match_text_of(blk.get("text", ""))
            m_q = re.match(r"^第\s*(\d+)\s*題\b\s*(.*)$", mt) or re.match(r"^Question\s+(\d+)\b\s*(.*)$", mt)
            if m_q:
                cur = (int(m_q.group(1)), [])
                groups.append(cur)
                rest = m_q.group(2).strip()
                if rest:
                    cur[1].append({"type": "p", "text": rest})
                continue
        if cur is not None:
            cur[1].append(blk)
    out = []
    for qn, blks in groups:
        opts = {}
        stem_lines = []
        opt_raws = []
        tbl_done = False
        for b in blks:
            if b.get("type") == "tbl":
                cells = [c.strip() for row in (b.get("rows") or []) for c in row if c.strip()]
                if len(cells) == 4 and not tbl_done:
                    opt_raws = cells
                    tbl_done = True
                else:
                    stem_lines.append(_table_text(b))
                continue
            if not match_text_of(b.get("text", "")) and "[[IMG:" not in b.get("text", ""):
                continue
            stem_lines.append(b.get("text", "").strip())
        if not tbl_done:
            expanded = []
            for ln in stem_lines:
                in_opts = p1b.parse_inline_options_1b(ln)
                if in_opts and len(in_opts) >= 2 and re.match(r"^[A-D]\.", ln.strip()):
                    expanded.extend(v for _, v in in_opts)
                else:
                    expanded.append(ln)
            if len(expanded) >= 5:
                opt_raws = expanded[-4:]
                stem_lines = expanded[:-4]
            elif len(expanded) == 4:
                opt_raws = expanded
                stem_lines = []
        for idx, ov in enumerate(opt_raws[:4]):
            # Strip any leading `A.\t` / `B. ` prefix so options never render as `A. A. ...`
            ov_clean = re.sub(r"^\s*[A-D]\.\s+", "", ov.strip())
            opts[chr(ord("A") + idx)] = ov_clean
        seg = sol_map.get(qn) or []
        mc_letter = ans_map.get(qn)
        sol_lines = seg
        if seg and seg[0].strip() in ("A", "B", "C", "D"):
            mc_letter = mc_letter or seg[0].strip()
            sol_lines = seg[1:]
        sol_raw = strip_mark_tokens("\n".join(sol_lines), is_analysis=True) if sol_lines else ""
        if not mc_letter and sol_raw:
            m_ans = re.search(r"(?:答案(?:是|為|[:：])|answer\s+is)\s*([A-D])\b", sol_raw, re.I)
            if m_ans:
                mc_letter = m_ans.group(1).upper()
        out.append({
            "orig_qnum": qn, "stem_lines": stem_lines, "opts": opts,
            "ans_raw": None, "sol_raw": sol_raw or None, "mc_letter": mc_letter,
            "has_drawing": any("[[DRAWING" in ln for ln in stem_lines),
        })
    return out


GROUP_HEADERS_ADDREV = [
    (re.compile(r"^初階\s*$"), "L1"),
    (re.compile(r"^進階\s*$"), "L2"),
    (re.compile(r"^高階\s*$"), "L3"),
    (re.compile(r"^多項選擇題\s*$"), "MCQ"),
]


def items_grouped(stem_blocks, ans_blocks, sol_blocks, group_headers):
    stems = parse_numbered_stems(stem_blocks, group_headers=group_headers)
    ans_map = parse_numbered_map(ans_blocks, group_headers=group_headers) if ans_blocks else {}
    sol_map = parse_numbered_map(sol_blocks, group_headers=group_headers) if sol_blocks else {}
    out = []
    for s in stems:
        g = s.get("group", "main")
        qn = s["orig_qnum"]
        ans_lines = ans_map.get((g, qn)) or ans_map.get(qn) or []
        sol_lines = sol_map.get((g, qn)) or sol_map.get(qn) or []
        mc_letter = None
        if g == "MCQ":
            joined = " ".join(ans_lines)
            m_letter = re.search(r"\b([A-D])\b", joined)
            mc_letter = m_letter.group(1) if m_letter else None
        out.append({
            "orig_qnum": qn, "group": g, "stem_lines": s["stem_lines"], "opts": s["opts"],
            "ans_raw": ("\n".join(ans_lines).strip() or None) if ans_lines else None,
            "sol_raw": (strip_mark_tokens("\n".join(sol_lines), is_analysis=True) or None) if sol_lines else None,
            "mc_letter": mc_letter, "has_drawing": s.get("has_drawing", False),
        })
    return out


def _strip_student_scaffold(lines: list[str]) -> list[str]:
    """Strip repeated student-work fill-in scaffolds (e.g. second `(a)...(b)...`, lines after `解`, `( )` fill-ins, and `____` answer blanks) from WS stems."""
    expanded = []
    for raw_ln in lines:
        for ln in raw_ln.split("\n"):
            s = ln.strip()
            if not s:
                continue
            if "[[" not in s and re.search(r"\([a-e]\)\s+\S.*\s+\([b-f]\)\s+\S", s):
                parts = re.split(r"(?=\([b-f]\)\s+\S)", s)
                expanded.extend(p.strip() for p in parts if p.strip())
            else:
                expanded.append(s)
    out = []
    seen_parts = set()
    in_scaffold = False
    for ln in expanded:
        mt = match_text_of(ln)
        if re.match(r"^(?:解|題解|Solution)(?:\s+(?:解|題解|Solution))*\s*[:：]?\s*$", mt, re.I):
            in_scaffold = True
            continue
        if re.match(r"^(?:∵|∴|即\s*\(|根據(?:除法算式|餘式定理|因式定理)|設\s+[pf]\s*\(x\)\s*(?:=|為所求)|對於二次方程\s+.*[,，]\s*$)", mt):
            if (
                "( )" in mt
                or "( > / = / < )" in mt
                or "____" in mt
                or re.search(r"\\frac\{\(\s*\)\}", ln)
                or re.search(r"p\(\s*\)\s*=", ln)
                or re.match(r"^(?:∵|根據(?:除法算式|餘式定理)|設\s+p\s*\(x\)\s*為所求)", mt)
            ):
                in_scaffold = True
                continue
        if re.match(r"^(?:根[:：]|斜率\s*=|傾角\s*θ\s*=|L(?:\$\_\{[^}]+\}\$)?[:：]|交點的坐標[:：]|它是\s*\(有理數|y\s*=.*圖像的\s*x\s*截距是\s*_|因此[，,].*的根是\s*_|\(?[i]{1,3}\)?\s*_{4,}|_{4,})", mt):
            continue
        if re.match(r"^\(準確至(?:三位有效數字|二位小數|一位小數)\)(?:\s*\(準確至[^\)]+\))*\s*$", mt):
            continue
        # Clean inline trailing answer blanks like `(a) 2-5i _____ _____` -> `(a) 2-5i` or `= ____` -> ``
        if "____" in ln and "[[" not in ln:
            cleaned_b = re.sub(r"(?:\s*=\s*)?_{4,}(?:\s+_{4,})*", "", ln).strip()
            if not cleaned_b:
                continue
            ln = cleaned_b
            mt = match_text_of(ln)
        # Clean `basic_enhanced_24_01..06` student fill-in `\\ =` inside single-expression aligned math
        if "\\\\" in ln and re.search(r"\\\\\s*=\s*(?:\\end\{aligned\})?\$*\s*$", ln):
            ln = re.sub(r"\s*\\\\\s*=\s*(?=(?:\\end\{aligned\})?\$*\s*$)", "", ln)
            mt = match_text_of(ln)
        m_p = re.match(r"^\(([a-f])\)(?:\s+(.*)|\s*$)", mt)
        if m_p:
            lbl = m_p.group(1)
            body = (m_p.group(2) or "").strip()
            if lbl in seen_parts:
                in_scaffold = True
                continue
            if in_scaffold:
                if body and not re.match(r"^(?:∵|∴|設\s|把\s|解|即|由|根據|_+|\(i\)\s*_)", body):
                    in_scaffold = False
                    seen_parts.add(lbl)
                    out.append(ln)
                continue
            seen_parts.add(lbl)
            out.append(ln)
            continue
        if in_scaffold:
            continue
        out.append(ln)
    return out


def items_basic_enhanced(stem_blocks, ans_blocks, sol_blocks, sec_code):
    group_headers = [(re.compile(r"^(?:鞏固|基礎|強化)工作紙\s*(\d\.\d)\b"), lambda m: m.group(1))]
    stems = parse_numbered_stems(stem_blocks)
    # If front-matter formula/concept bullets produced an earlier `1..k` before real Q1..QN, slice from the LAST `orig_qnum == 1`!
    one_idxs = [i for i, s in enumerate(stems) if s["orig_qnum"] == 1]
    if len(one_idxs) >= 2:
        stems = stems[one_idxs[-1]:]
    elif one_idxs and one_idxs[0] > 0:
        stems = stems[one_idxs[0]:]
    ans_map = parse_numbered_map(ans_blocks, group_headers=group_headers) if ans_blocks else {}
    sol_map = parse_numbered_map(sol_blocks, group_headers=group_headers) if sol_blocks else {}
    out = []
    for s in stems:
        qn = s["orig_qnum"]
        ans_lines = ans_map.get((sec_code, qn)) or []
        sol_lines = sol_map.get((sec_code, qn)) or []
        clean_stem = _strip_student_scaffold(s["stem_lines"])
        out.append({
            "orig_qnum": qn, "stem_lines": clean_stem or s["stem_lines"], "opts": s["opts"],
            "ans_raw": ("\n".join(ans_lines).strip() or None) if ans_lines else None,
            "sol_raw": (strip_mark_tokens("\n".join(sol_lines), is_analysis=True) or None) if sol_lines else None,
            "mc_letter": None, "has_drawing": s.get("has_drawing", False),
        })
    return out


def parse_lesson_ans(blocks):
    """{sec: {'checks': [[lines], ...], 'tries': {token: [lines]}}}"""
    pre = p1b._preprocess_blocks_for_parse(strip_badge_blocks(blocks))
    result = {}
    sec = None
    kind = None
    cur_lines = None
    cur_token = None

    def flush():
        nonlocal cur_lines, cur_token
        if sec is None or kind is None or cur_lines is None:
            return
        entry = result.setdefault(sec, {"checks": [], "tries": {}})
        if kind == "check":
            if any(ln.strip() for ln in cur_lines):
                entry["checks"].append(list(cur_lines))
        elif kind == "try" and cur_token:
            entry["tries"][cur_token] = list(cur_lines)
        cur_lines = None
        cur_token = None

    for blk in pre:
        if blk.get("type") == "tbl":
            if cur_lines is not None:
                tt = _table_text(blk)
                if tt.strip():
                    cur_lines.append(tt)
            continue
        raw = blk.get("text", "")
        mt = match_text_of(raw)
        if not mt:
            continue
        m_sec = re.match(r"^課堂工作紙\s*(\d\.\d)\b", mt)
        if m_sec:
            flush()
            sec = m_sec.group(1)
            result.setdefault(sec, {"checks": [], "tries": {}})
            kind = None
            continue
        if re.match(r"^想一想\s*$", mt):
            flush()
            kind = "check"
            cur_lines = []
            continue
        if re.match(r"^例題\s*$", mt):
            flush()
            kind = "example"
            cur_lines = []
            continue
        if re.match(r"^做一做\s*$", mt):
            flush()
            kind = "try"
            cur_lines = []
            cur_token = None
            continue
        if sec is None or kind is None:
            continue
        if kind in ("example", "try"):
            m_entry = re.match(r"^(\d+\.\d+|\d+\.)\s*(.*)$", mt)
            if m_entry:
                flush()
                cur_lines = []
                cur_token = m_entry.group(1).rstrip(".")
                if m_entry.group(2).strip():
                    cur_lines.append(m_entry.group(2).strip())
                continue
            if cur_token is not None:
                cur_lines.append(raw.strip())
        elif kind == "check":
            if cur_lines is not None:
                cur_lines.append(raw.strip())
    flush()
    return result


def _strip_inline_answers(text: str) -> str:
    parts = re.split(r"(?=\([a-z]\))", text)
    out = []
    for part in parts:
        if "？" in part:
            head, _sep, _tail = part.partition("？")
            out.append(head + "？")
        elif "?" in part:
            head, _sep, _tail = part.partition("?")
            out.append(head + "?")
        else:
            out.append(part)
    return "".join(out)


def _parse_try_cell(cell_text: str):
    raw_lines = [ln.rstrip() for ln in cell_text.split("\n")]
    # Split inline `(a) ... (b) ...` on the same line onto separate lines
    lines = []
    for ln in raw_lines:
        s = ln.strip()
        if "[[" not in s and re.search(r"\(a\)\s+\S.*\s+\(b\)\s+\S", s):
            lines.extend(p.strip() for p in re.split(r"(?=\([b-f]\)\s+\S)", s) if p.strip())
        else:
            lines.append(ln)
    token = None
    stem_lines = []
    segs = []
    seen_lbls = set()
    cur_seg = None
    in_work_repeat = False
    work_segs = {}
    cur_work_lbl = None
    for ln in lines:
        stripped = ln.strip()
        m_try = re.search(r"做一做\s*(\d+(?:\.\d+)?)", stripped)
        if m_try and token is None:
            token = m_try.group(1)
            continue
        m_part = re.match(r"^\(([a-z])\)\s*(.*)$", stripped)
        if m_part:
            lbl = m_part.group(1)
            rest = m_part.group(2).strip()
            if lbl in seen_lbls or in_work_repeat:
                in_work_repeat = True
                cur_work_lbl = lbl
                work_segs.setdefault(lbl, [])
                if rest:
                    work_segs[lbl].append(rest)
                continue
            seen_lbls.add(lbl)
            cur_seg = (lbl, [rest] if rest else [])
            segs.append(cur_seg)
            continue
        if in_work_repeat:
            if cur_work_lbl and stripped:
                work_segs.setdefault(cur_work_lbl, []).append(stripped)
            continue
        if cur_seg is None:
            if stripped:
                stem_lines.append(stripped)
        else:
            cur_seg[1].append(ln.strip())
    stem_out = []
    sol_out = []
    if not segs:
        in_sol = False
        for ln in stem_lines:
            if not in_sol:
                m_sol = re.match(r"^(?:解|題解|Solution)\b\s*[:：]?\s*(.*)$", ln.strip())
                if m_sol:
                    in_sol = True
                    if m_sol.group(1).strip():
                        sol_out.append(m_sol.group(1).strip())
                    continue
                stem_out.append(ln)
            else:
                sol_out.append(ln)
        return token, stem_out, sol_out
    stem_out = list(stem_lines)
    for lbl, seg_lines in segs:
        expr_lines = []
        sol_lines = list(work_segs.get(lbl) or [])
        in_sol = False
        for ln in seg_lines:
            if not in_sol:
                m_sol = re.match(r"^(?:解|題解|Solution)\b\s*[:：]?\s*(.*)$", ln.strip())
                if m_sol:
                    in_sol = True
                    if m_sol.group(1).strip():
                        sol_lines.append(m_sol.group(1).strip())
                    continue
                if "解" in ln and ("設" in ln or "∵" in ln or "即" in ln) and re.search(r"\s解\s", ln):
                    before, _s, after = ln.partition("解")
                    if before.strip():
                        expr_lines.append(before.strip())
                    in_sol = True
                    if after.strip():
                        sol_lines.append(after.strip())
                    continue
                expr_lines.append(ln)
            else:
                sol_lines.append(ln)
        expr = " ".join(x.strip() for x in expr_lines if x.strip())
        stem_out.append(f"({lbl}) {expr}".rstrip())
        sol_text = "\n".join(x for x in sol_lines if x.strip())
        if sol_text.strip():
            sol_out.append(f"({lbl}) {sol_text}".rstrip())
    return token, stem_out, sol_out


_INLINE_NUM_SPLIT_RE = re.compile(r"(?<=_)\s+(?=\d{1,2}\.\s)|\t+(?=\d{1,2}\.\s)")


def _split_sequential_numbered(lines):
    flat = []
    for ln in lines:
        s = ln.strip()
        if s and "[[" not in s:
            flat.extend(p.strip() for p in _INLINE_NUM_SPLIT_RE.split(s) if p.strip())
        elif s:
            flat.append(s)
    intro, groups, nxt = [], [], 1
    for ln in flat:
        m = re.match(r"^(\d{1,2})\.\s", ln)
        if m and int(m.group(1)) == nxt:
            groups.append([ln])
            nxt += 1
        elif groups:
            groups[-1].append(ln)
        else:
            intro.append(ln)
    if len(groups) < 2:
        return None
    return [intro + g for g in groups]


def items_lesson_te(te_blocks, ans_by_sec, sec_code):
    pre = p1b._preprocess_blocks_for_parse(strip_badge_blocks(te_blocks))
    ans_entry = ans_by_sec.get(sec_code) or {"checks": [], "tries": {}}
    items = []
    check_buf = None
    check_idx = 0

    def flush_check():
        nonlocal check_buf, check_idx
        if check_buf is None:
            return
        stem_lines = []
        for b in check_buf:
            if b.get("type") == "tbl":
                rows = b.get("rows") or []
                max_c = max((len(r) for r in rows), default=0)
                is_fill_tbl = (
                    len(rows) >= 3
                    and max_c >= 5
                    and not re.match(r"^\(a\)", (rows[0][0] or "").strip())
                    and any(re.match(r"^\(a\)", (r[0] or "").strip()) for r in rows[1:])
                )
                if is_fill_tbl:
                    # Keep header rows intact; blank TE answer columns (col >= 2) on data rows (a), (b), ...
                    blanked = []
                    for row in rows:
                        if row and re.match(r"^\([a-f]\)$", (row[0] or "").strip()):
                            blanked.append([row[0], row[1] if len(row) > 1 else ""] + [""] * max(0, len(row) - 2))
                        else:
                            blanked.append(list(row))
                    tt = _table_text({"type": "tbl", "rows": blanked})
                    if tt.strip():
                        stem_lines.append(tt)
                else:
                    for row in rows:
                        cells = [c.strip() for c in row]
                        if len(cells) >= 2:
                            stem_lines.append(" ".join(c for c in cells[:2] if c))
                        elif cells and cells[0]:
                            stem_lines.append(cells[0])
            else:
                t = b.get("text", "").strip()
                if t:
                    stem_lines.append(_strip_inline_answers(t))
        stem_lines = [ln for ln in stem_lines if not re.search(r"想一想\s*$", ln)]
        if not any(ln.strip() for ln in stem_lines):
            check_buf = None
            return
        ans_lines = ans_entry["checks"][check_idx] if check_idx < len(ans_entry["checks"]) else []
        check_idx += 1
        q_groups = _split_sequential_numbered(stem_lines)
        a_groups = _split_sequential_numbered(ans_lines) if ans_lines else None
        if q_groups and (not ans_lines or (a_groups and len(a_groups) == len(q_groups))):
            for k, grp in enumerate(q_groups):
                ag = a_groups[k] if a_groups else None
                items.append({
                    "orig_qnum": check_idx, "stem_lines": grp, "opts": {},
                    "ans_raw": ("\n".join(ag).strip() or None) if ag else None,
                    "sol_raw": None, "mc_letter": None,
                    "has_drawing": any("[[DRAWING" in (b.get("text") or "") for b in check_buf if b.get("type") == "p"),
                    "_lesson_kind": "check",
                })
            check_buf = None
            return
        items.append({
            "orig_qnum": check_idx, "stem_lines": stem_lines, "opts": {},
            "ans_raw": ("\n".join(ans_lines).strip() or None) if ans_lines else None,
            "sol_raw": None, "mc_letter": None,
            "has_drawing": any("[[DRAWING" in (b.get("text") or "") for b in check_buf if b.get("type") == "p"),
            "_lesson_kind": "check",
        })
        check_buf = None

    for blk in pre:
        if blk.get("type") == "tbl":
            rows = blk.get("rows") or []
            flat = " ".join(c for row in rows for c in row)
            if "做一做" in flat:
                flush_check()
                try_col = 1
                for row in rows:
                    for ci, cell in enumerate(row):
                        if "做一做" in cell:
                            try_col = ci
                cell_texts = []
                for row in rows:
                    if try_col < len(row) and row[try_col].strip():
                        cell_texts.append(row[try_col].strip())
                if rows and all(len(r) == 1 for r in rows):
                    _joined0 = "\n".join(cell_texts)
                    _m_try = re.search(r"做一做\s*\d", _joined0)
                    if _m_try and _m_try.start() > 0:
                        cell_texts = [_joined0[_m_try.start():]]
                _joined = "\n".join(cell_texts)
                _m_tok = re.search(r"做一做\s*(\d+(?:\.\d+)?)", _joined)
                _base_token = _m_tok.group(1) if _m_tok else None
                _lines = _joined.split("\n")
                _num_idx = [i for i, ln in enumerate(_lines) if i > 0 and re.match(r"^\s*\d{1,3}\.\s", ln)]
                if _base_token and len(_num_idx) >= 2 and f"{_base_token}.1" in ans_entry["tries"]:
                    _intro = "\n".join(_lines[:_num_idx[0]])
                    _bounds = _num_idx + [len(_lines)]
                    for _k in range(len(_num_idx)):
                        _slice = _intro + "\n" + "\n".join(_lines[_bounds[_k]:_bounds[_k + 1]])
                        _tok2, _stem2, _sol2 = _parse_try_cell(_slice)
                        _sub_token = f"{_base_token}.{_k + 1}"
                        _sub_ans = ans_entry["tries"].get(_sub_token)
                        items.append({
                            "orig_qnum": 0, "try_token": _sub_token, "stem_lines": _stem2, "opts": {},
                            "ans_raw": ("\n".join(_sub_ans).strip() or None) if _sub_ans else None,
                            "sol_raw": None, "mc_letter": None,
                            "has_drawing": any("[[DRAWING" in ln for ln in _stem2),
                            "_lesson_kind": "try", "_derive_from_sol": False,
                        })
                    continue
                token, stem_lines, sol_lines = _parse_try_cell(_joined)
                _num_idx = [i for i, ln in enumerate(stem_lines) if re.match(r"^\d{1,3}\.\s", ln.strip())]
                if token and len(_num_idx) >= 2 and f"{token}.1" in ans_entry["tries"]:
                    intro = stem_lines[:_num_idx[0]]
                    bounds = _num_idx + [len(stem_lines)]
                    for k in range(len(_num_idx)):
                        sub_token = f"{token}.{k + 1}"
                        sub_ans = ans_entry["tries"].get(sub_token)
                        items.append({
                            "orig_qnum": 0, "try_token": sub_token,
                            "stem_lines": intro + stem_lines[bounds[k]:bounds[k + 1]], "opts": {},
                            "ans_raw": ("\n".join(sub_ans).strip() or None) if sub_ans else None,
                            "sol_raw": None, "mc_letter": None,
                            "has_drawing": any("[[DRAWING" in ln for ln in stem_lines),
                            "_lesson_kind": "try", "_derive_from_sol": False,
                        })
                    continue
                ans_lines = ans_entry["tries"].get(token) if token else None
                items.append({
                    "orig_qnum": 0, "try_token": token, "stem_lines": stem_lines, "opts": {},
                    "ans_raw": ("\n".join(ans_lines).strip() or None) if ans_lines else None,
                    "sol_raw": ("\n".join(sol_lines).strip() or None) if sol_lines else None,
                    "mc_letter": None,
                    "has_drawing": any("[[DRAWING" in ln for ln in stem_lines + sol_lines),
                    "_lesson_kind": "try", "_derive_from_sol": ans_lines is None,
                })
            else:
                if check_buf is not None:
                    check_buf.append(blk)
            continue
        raw = blk.get("text", "")
        mt = match_text_of(raw)
        if re.search(r"想一想\s*$", mt) or re.match(r"^想一想\b", mt):
            flush_check()
            check_buf = []
            tail = re.sub(r"^.*?想一想\s*", "", mt).strip()
            if tail:
                check_buf.append({"type": "p", "text": tail})
            continue
        if re.match(r"^(?:要點提示|重點[:：]|例題\s*\d+)\b", mt):
            flush_check()
            continue
        if check_buf is not None:
            check_buf.append(blk)
    flush_check()
    for i, it in enumerate(items, 1):
        it["orig_qnum"] = i
    return items


WORKING_START_RE = re.compile(
    r"^(?:解\b|設\b|由|根據|利用|把|當|因為|所以|因此|即|∴|∵|另解|原式|"
    r"L\s*的方程|方程是|對稱軸|頂點|圖像的開口|y\s*截距|x\s*截距|斜率|"
    r"對於\s*y\s*=|對於\s*x|By\s|From\s*\(|Let\b|Solution\b)"
)
_EMPTY_ARRAY_RE = re.compile(r"(?:\\\\\s*)?\\begin\{array\}\{c\}\s*(?:\\\\\s*)?\\end\{array\}")
_EXPR_TASK_RE = re.compile(r"(?:化簡|展開|因式分解|有理化|表示|計算|Simplify|Expand|Factor)", re.I)
FLOAT_SOL_RE = re.compile(r"\[\[DRAWING\s+(\$[^\]]*\\underline\{[^\]]*\$)\]\]")
EXAMPLE_BOX_RE = re.compile(r"\[\[DRAWING\s+(?:技巧提示|例[：:]|◄|Do you remember|e\.g\.)[^\]]*\]\]")
LEAD_TAG_RE = re.compile(r"^(?:\[\[(?:DRAWING|IMG)[^\]]*\]\]\s*)+")


def _take_float_sols(text, pool):
    def _keep(m):
        for piece in re.findall(r"\$([^$]*)\$", m.group(1)):
            if "\\underline{" in piece:
                pool.append(piece)
        return ""
    return FLOAT_SOL_RE.sub(_keep, EXAMPLE_BOX_RE.sub("", text or ""))


def _tex_group(t, i):
    if i >= len(t) or t[i] != "{":
        return None, i
    depth = 0
    for j in range(i, len(t)):
        if t[j] == "{":
            depth += 1
        elif t[j] == "}":
            depth -= 1
            if depth == 0:
                return t[i + 1:j], j + 1
    return None, i


def _tex_to_py(t):
    out = []
    i = 0
    while i < len(t):
        if t.startswith("\\frac", i):
            a, j = _tex_group(t, i + 5)
            b, k = _tex_group(t, j)
            if a is None or b is None:
                return None
            ra, rb = _tex_to_py(a), _tex_to_py(b)
            if ra is None or rb is None:
                return None
            out.append(f"(({ra})/({rb}))")
            i = k
        elif t.startswith("\\sqrt", i):
            a, j = _tex_group(t, i + 5)
            ra = _tex_to_py(a) if a is not None else None
            if ra is None:
                return None
            out.append(f"sqrt({ra})")
            i = j
        else:
            out.append(t[i])
            i += 1
    return "".join(out)


def _latex_num_value(src):
    t = src.replace("\\left", "").replace("\\right", "").replace("\\,", "")
    t = t.replace("\\times", "*").replace("\\div", "/").replace("\\cdot", "*")
    t = re.sub(r"\s+", "", t)
    t = _tex_to_py(t)
    if t is None:
        return None
    t = re.sub(r"\^\{([^{}]*)\}", r"**(\1)", t)
    t = re.sub(r"\^(\d+)", r"**\1", t)
    t = re.sub(r"(\d|\))(?=sqrt\(|\()", r"\1*", t)
    if re.search(r"[\\{}_a-zA-Z]", t.replace("sqrt", "")):
        return None
    try:
        return float(eval(t, {"__builtins__": {}}, {"sqrt": math.sqrt}))
    except Exception:
        return None


def _first_math_src(lines):
    for ln in lines:
        m = re.search(r"\$([^$]*)\$", ln)
        if m:
            return re.sub(r"(?:\\\\\s*)+$", "", m.group(1).strip()).strip()
    return None


def items_remedial(blocks):
    pre = p1b._preprocess_blocks_for_parse(strip_badge_blocks(blocks))
    items = []
    cur = None
    active_instr = None
    float_pool = []

    def flush():
        nonlocal cur
        if cur and (cur["lines"] or cur.get("instr")):
            items.append(cur)
        cur = None

    def start(qn, seed_text):
        nonlocal cur, active_instr
        flush()
        instr = None
        if active_instr and active_instr[1] <= qn <= active_instr[2]:
            instr = active_instr[0]
        elif active_instr and qn > active_instr[2]:
            active_instr = None
        cur = {"orig_qnum": qn, "lines": [], "instr": instr}
        if seed_text and seed_text.strip():
            cur["lines"].append(seed_text.strip())

    CELL_NUM_RE = re.compile(r"^(\d{1,3})\.(?:\s+(.*)|\s*)$", re.S)
    SEG_NUM_RE = re.compile(r"(?:^|\t+|\n|(?<=\]\]))(\d{1,3})(?:\.|(?=\t))(?:\s+|$)")

    for blk in pre:
        if blk.get("type") == "tbl":
            tbl_rows = blk.get("rows") or []
            # Detect 2-column `(a) stem | (b) stem` + next-row working table (e.g. RemedialWS 17 & 64):
            # pair each subpart label column with its corresponding working cell vertically instead of row-by-row!
            tbl_has_qnum = any(
                any(
                    c and CELL_NUM_RE.match(LEAD_TAG_RE.sub("", _take_float_sols(c.strip(), []))) and not re.match(r"^\d+\.\d", c.strip())
                    for c in r
                )
                for r in tbl_rows
            )
            if not tbl_has_qnum and cur is not None and len(tbl_rows) >= 2:
                _lbl_rows = []
                for ri, r in enumerate(tbl_rows):
                    lbls = [
                        (ci, re.match(r"^\(([a-f])\)(?:\s+(.*)|\s*$)", (c or "").strip()))
                        for ci, c in enumerate(r)
                    ]
                    lbls = [(ci, m.group(1), (m.group(2) or "").strip()) for ci, m in lbls if m]
                    if len(lbls) >= 2:
                        _lbl_rows.append((ri, lbls))
                if _lbl_rows:
                    for li_idx, (r_start, lbls) in enumerate(_lbl_rows):
                        r_end = _lbl_rows[li_idx + 1][0] if li_idx + 1 < len(_lbl_rows) else len(tbl_rows)
                        hdr_row = tbl_rows[r_start]
                        sub_rows = tbl_rows[r_start + 1:r_end]
                        for l_pos, (ci, lbl, inline_stem) in enumerate(lbls):
                            next_ci = lbls[l_pos + 1][0] if l_pos + 1 < len(lbls) else len(hdr_row)
                            if inline_stem:
                                stem_c = inline_stem
                                work_cols = list(range(ci, next_ci))
                            else:
                                stem_parts = [
                                    _take_float_sols((hdr_row[k] or "").strip(), float_pool).strip()
                                    for k in range(ci + 1, next_ci)
                                    if (hdr_row[k] or "").strip()
                                ]
                                stem_c = " ".join(stem_parts)
                                work_cols = list(range(ci, next_ci))
                            cur["lines"].append(f"({lbl}) {stem_c}".strip())
                            for sr in sub_rows:
                                for wk in work_cols:
                                    if wk < len(sr):
                                        wc = _take_float_sols((sr[wk] or "").strip(), float_pool).strip()
                                        if wc:
                                            cur["lines"].append(wc)
                    continue
            prev_items = {}
            for row in tbl_rows:
                row_items = {}
                cores = [_take_float_sols((cell or "").strip(), float_pool).strip() for cell in row]
                row_has_num = any(
                    c and CELL_NUM_RE.match(LEAD_TAG_RE.sub("", c)) and not re.match(r"^\d+\.\d", c)
                    for c in cores
                )
                for ci, core in enumerate(cores):
                    if not core:
                        continue
                    stripped = LEAD_TAG_RE.sub("", core)
                    m_cell = CELL_NUM_RE.match(stripped)
                    if m_cell and not re.match(r"^\d+\.\d", core):
                        start(int(m_cell.group(1)), m_cell.group(2) or "")
                        lead = core[:len(core) - len(stripped)].strip()
                        if lead:
                            cur["lines"].insert(0, lead)
                        if (m_cell.group(2) or "").strip():
                            row_items[ci] = cur
                        else:
                            row_items[ci + 1] = cur
                    elif not row_has_num and ci in prev_items:
                        prev_items[ci]["lines"].append(core)
                    elif cur is not None:
                        cur["lines"].append(core)
                if row_has_num:
                    prev_items = row_items
            continue
        raw = _take_float_sols(blk.get("text", ""), float_pool)
        mt = match_text_of(raw)
        if not mt:
            if cur is not None and TAG_RE.search(raw):
                cur["lines"].append(raw.strip())
            continue
        if CUSTOM_SKIP_RE.match(mt):
            continue
        m_instr = INSTR_RANGE_RE.match(mt)
        if m_instr and len(m_instr.group(1)) >= 4 and not Q_START_RE.match(mt):
            flush()
            active_instr = (mt, int(m_instr.group(2)), int(m_instr.group(3)))
            continue
        matches = list(SEG_NUM_RE.finditer(raw))
        seg_qns = [int(m.group(1)) for m in matches]
        sequential = bool(seg_qns) and all(seg_qns[i] + 1 == seg_qns[i + 1] for i in range(len(seg_qns) - 1))
        at_start = bool(matches) and matches[0].start() == 0
        if matches and (at_start or sequential) and len(seg_qns) >= 1:
            for i, m in enumerate(matches):
                end = matches[i + 1].start() if i + 1 < len(matches) else len(raw)
                seed = raw[m.end():end].strip().strip("\t").strip()
                if i == 0 and m.start() > 0 and cur is not None:
                    pre_text = raw[:m.start()].strip().strip("\t").strip()
                    if pre_text:
                        cur["lines"].append(pre_text)
                start(seg_qns[i], seed)
            continue
        if cur is None:
            continue
        cur["lines"].append(raw.strip())
    flush()

    out = []
    for it in items:
        flat = []
        for ln in it["lines"]:
            # Collapse newlines inside [[DRAWING ...]] tags before line-splitting so tags never break across lines
            ln_safe = re.sub(r"\[\[DRAWING[\s\S]*?\]\]", lambda m: m.group(0).replace("\n", " "), ln)
            flat.extend(x.strip() for x in ln_safe.split("\n") if x.strip())
        instr = it.get("instr")
        stem_lines = []
        sol_lines = []
        # Detect interleaved `(a) prompt + working / (b) prompt + working` in Remedial TE sheets!
        part_idxs = []
        for fi, fln in enumerate(flat):
            m_sp = re.match(r"^\(([a-f])\)(?:\s+(.*)|\s*$)", match_text_of(fln))
            if m_sp:
                lbl = m_sp.group(1)
                if (not part_idxs and lbl == "a") or (part_idxs and ord(lbl) == ord(part_idxs[-1][1]) + 1):
                    part_idxs.append((fi, lbl, (m_sp.group(2) or "").strip()))
        if len(part_idxs) >= 2:
            if instr:
                stem_lines.append(instr)
            stem_lines.extend(flat[:part_idxs[0][0]])
            for pi, (start_i, lbl, head_txt) in enumerate(part_idxs):
                end_i = part_idxs[pi + 1][0] if pi + 1 < len(part_idxs) else len(flat)
                sub = flat[start_i:end_i]
                # Separate subpart's prompt lines from its red-text working lines
                p_stem = [sub[0]]
                p_sol = []
                in_p_sol = False
                for sj, sln in enumerate(sub[1:], 1):
                    if not in_p_sol:
                        if (
                            WORKING_START_RE.match(match_text_of(sln))
                            or "\\underline{" in sln
                            or "\\\\" in sln
                            or (sln.lstrip().startswith("$") and (head_txt or len(p_stem) >= 2))
                        ):
                            in_p_sol = True
                            p_sol.append(sln)
                        else:
                            p_stem.append(sln)
                    else:
                        p_sol.append(sln)
                stem_lines.extend(p_stem)
                if p_sol:
                    sol_lines.append(f"({lbl}) " + "\n".join(p_sol))
            out.append({
                "orig_qnum": it["orig_qnum"], "stem_lines": stem_lines, "opts": {},
                "ans_raw": None, "sol_raw": ("\n".join(sol_lines).strip() or None) if sol_lines else None,
                "mc_letter": None,
                "has_drawing": any("[[DRAWING" in ln or "[[IMG:" in ln for ln in stem_lines),
                "_derive_from_sol": True,
            })
            continue
        _split_done = False
        for _idx, _ln in enumerate(flat):
            _spans = list(re.finditer(r"\$[^$]*\$", _ln))
            if len(_spans) >= 2 and "\\underline{" in _ln[_spans[0].end():]:
                if instr:
                    stem_lines.append(instr)
                stem_lines.extend(flat[:_idx])
                stem_lines.append(_ln[:_spans[0].end()])
                sol_lines = [_ln[_spans[1].start():]] + flat[_idx + 1:]
                _split_done = True
                break
        if _split_done:
            out.append({
                "orig_qnum": it["orig_qnum"], "stem_lines": stem_lines, "opts": {},
                "ans_raw": None, "sol_raw": ("\n".join(sol_lines).strip() or None) if sol_lines else None,
                "mc_letter": None,
                "has_drawing": any("[[DRAWING" in ln or "[[IMG:" in ln for ln in stem_lines),
                "_derive_from_sol": True,
            })
            continue
        math_idx = None
        inner = None
        expr = None
        for idx in range(min(3, len(flat))):
            mm = re.match(r"^\$([^$]*)\$\s*$", flat[idx])
            if not mm:
                continue
            cand = _EMPTY_ARRAY_RE.sub("", mm.group(1)).strip()
            if "\\begin{cases}" in cand or "\\begin{pmatrix}" in cand:
                continue
            cand_clean = re.sub(r"^\\begin\{aligned\}|\\end\{aligned\}$", "", cand).strip()
            chunks = [c.strip() for c in cand_clean.split("\\\\") if c.strip()]
            if len(chunks) >= 2:
                cexpr = chunks[0]
            elif "\\underline{" in cand_clean:
                ul = cand_clean.find("\\underline{")
                eq = cand_clean.rfind("=", 0, ul)
                cexpr = cand_clean[:eq].strip() if eq > 0 else ""
            else:
                cexpr = ""
            if cexpr:
                math_idx, inner, expr = idx, cand_clean, cexpr
                break
        if math_idx is not None:
            task_txt = instr or " ".join(flat[:math_idx])
            if "=" in expr and _EXPR_TASK_RE.search(task_txt):
                expr = expr.split("=")[0].strip()
            if instr:
                stem_lines.append(instr)
            stem_lines.extend(flat[:math_idx])
            stem_lines.append(f"${expr}$")
            sol_lines = [f"${inner}$"] + flat[math_idx + 1:]
        if math_idx is None:
            in_sol = False
            body = []
            for ln in flat:
                if not in_sol and body and (WORKING_START_RE.match(ln) or ln.lstrip().startswith("$") or "\\underline{" in ln):
                    in_sol = True
                body.append(ln)
                if in_sol:
                    sol_lines.append(ln)
                else:
                    stem_lines.append(ln)
            if instr:
                stem_lines = [instr] + stem_lines
        out.append({
            "orig_qnum": it["orig_qnum"], "stem_lines": stem_lines, "opts": {},
            "ans_raw": None, "sol_raw": ("\n".join(sol_lines).strip() or None) if sol_lines else None,
            "mc_letter": None,
            "has_drawing": any("[[DRAWING" in ln or "[[IMG:" in ln for ln in stem_lines),
            "_derive_from_sol": True,
        })
    if float_pool:
        used = set()
        for ro in out:
            if ro.get("sol_raw") and "\\underline{" in ro["sol_raw"]:
                continue
            qv = _latex_num_value(_first_math_src(ro["stem_lines"]) or "")
            if qv is None:
                continue
            for pi, piece in enumerate(float_pool):
                if pi in used:
                    continue
                uls = _extract_underlines(piece)
                av = _latex_num_value(uls[-1]) if uls else None
                if av is not None and abs(av - qv) < 1e-9:
                    ro["sol_raw"] = f"${piece}$"
                    ro["_derive_from_sol"] = True
                    used.add(pi)
                    break
    return out


_BADGE_LINE_RX = re.compile(
    r"^(?:\[跨課題[^\]]*\](?:\s*非基礎)?|(?:\s*(?:非基礎題?|解說題|開放題|證明題|第三版新題目|DSE\s*題型|考試模式題目|繪圖題|公開試題目|公開試參考題|基礎題|進階題|高階題|挑戰題|課堂練習|即時練習|額外例題)\s*)+)$"
)
_NO_MERGE_NEXT_RX = re.compile(
    r"^(?:\([a-z]\)|\((?:i{1,3}|iv|v)\)|(?:I{1,3}|IV)\.\s|[A-D]\.\s|Q?\d+\.\s|Q\d+\s|"
    r"圖\s*\d|圖\s*\(|表\s*\d|解\s*[：:]?$|∵|∴|[=＝]|\(\d+\s*分\)|（\d+\s*分）|"
    r"\[提示|（提示|\(提示|注意|註[:：]|水平線\s+鉛垂線|定義域\s*[:：]|上域\s*[:：]|"
    r"兩根的(?:和|積)\s*\$?=|商式\s*\$?=|餘式\s*\$?=|H\.?C\.?F\.?\s*\$?=|L\.?C\.?M\.?\s*\$?=|"
    r"根據(?:除法算式|餘式定理|因式定理|中點公式|距離公式|分點公式)|"
    r"下列|以下|下面|下方|在下列|對於下列|已知下列|考慮下列|試判斷|利用圖解|化簡下列|求下列|解下列|寫出下列|辨別下列|根據下列)"
)
_PURE_MATH_RX = re.compile(r"^[\$0-9a-zA-Z\s\+\-\*\/=<>≤≥≠±\.,\(\)\[\]\\\{\}\^_°′″%·•–−:;αβγθπΔ√]+$")
_DANGLE_TAIL_RX = re.compile(
    r"(?:[，,、]|及|與|和|或|的|為|是|均|使得|使|則|若|當|把|將|至|於|在|由|從|求|其中|方程|圖像|直線|點|與負|為負|一個|寫|成|得|相交於|平行於|垂直於|位於|通過|代入|除以)$"
)


def _merge_wrapped_blocks(blks: list) -> list:
    """Merge mid-sentence Word hard line-wraps caused by right-side figure wrapping
    (e.g. `若 ∠ECD = α，` + `則 AE =`) while strictly preserving badge headers,
    sub-parts `(a)/(i)`, list items `I./II./A./Q1`, tables, images, display equations,
    working scaffold lines, and shared `(a)(i)` prompt headers before semicolon lists."""
    if not blks or len(blks) < 2:
        return blks

    def _inline_text(b):
        if not isinstance(b, dict) or b.get("_type") != "block":
            return None
        ch = b.get("children") or []
        if not ch:
            return None
        for c in ch:
            if c.get("_type") == "image":
                return None
            if c.get("_type") == "latexFormula" and c.get("displayMode") == "block":
                return None
        return "".join(
            c.get("text", "") if c.get("_type") == "span"
            else ("$" + c.get("latex", "") + "$" if c.get("_type") == "latexFormula" else "")
            for c in ch
        ).strip()

    def _can_merge(s1, s2):
        if not s1 or not s2:
            return False
        if "□" in s1 or "□" in s2:
            return False
        if _BADGE_LINE_RX.match(s1) or _BADGE_LINE_RX.match(s2):
            return False
        if _NO_MERGE_NEXT_RX.match(s2):
            return False
        s1_nodol = s1.rstrip("$ ").rstrip()
        if re.search(r"[。？！?!：:；;=＝）\)\u201d」』\]]$", s1) or s1_nodol.endswith(("=", "＝")):
            return False
        if re.search(r"[（(]\d+\s*(?:[–—\-－~]\s*\d+|分|marks?)[)）]\s*$", s1):
            return False
        if s2.endswith(("；", ";")) and re.search(r"(?:求|寫出|的|為)$", s1):
            return False
        if re.fullmatch(r"\([a-f]\)", s1) or re.fullmatch(r"[\u4e00-\u9fff]{1,6}(?:\s+[\u4e00-\u9fff]{1,6})?", s1):
            return False
        if re.match(r"^(?:根據(?:中點公式|距離公式|分點公式|除法算式|餘式定理|因式定理)|利用二次公式|L\s*的方程是$)", s1):
            return False
        if _PURE_MATH_RX.match(s1) and not re.search(r"[，,、]$", s1):
            return False
        if _PURE_MATH_RX.match(s2) and not _DANGLE_TAIL_RX.search(s1) and len(s1) < 18:
            return False
        if re.search(r"[，,、]$", s1):
            return True
        if _DANGLE_TAIL_RX.search(s1) and re.search(r"[\u4e00-\u9fff]", s1):
            return True
        if re.search(r"[\u4e00-\u9fff]", s1) and len(s1) >= 14:
            if re.search(r"[\u4e00-\u9fff]$", s1):
                return True
            if re.search(r"(?:[A-Za-z0-9\$°′″%])$", s1) and (
                re.match(r"^[\u4e00-\u9fff]", s2)
                or re.match(r"^[，,、。？！；：]", s2)
                or re.match(r"^(?:cm|mm|m|km|kg|g|s|h|m/s)\b", s2)
            ):
                return True
        return False

    out = []
    for b in blks:
        if out:
            s1 = _inline_text(out[-1])
            s2 = _inline_text(b)
            if _can_merge(s1, s2):
                prev_blk = dict(out[-1])
                ch1 = list(prev_blk.get("children") or [])
                ch2 = copy.deepcopy(b.get("children") or [])
                prev_ends_sp = bool(ch1 and ch1[-1].get("_type") == "span" and (ch1[-1].get("text") or "").endswith(" "))
                next_starts_sp = bool(ch2 and ch2[0].get("_type") == "span" and (ch2[0].get("text") or "").startswith(" "))
                base_k = prev_blk.get("_key", "m")
                if ch1 and ch2 and s1[-1].isascii() and s2[0].isascii() and not prev_ends_sp and not next_starts_sp:
                    ch1.append({"_type": "span", "_key": f"{base_k}-sp-{len(ch1)}", "text": " ", "marks": []})
                for ci, c in enumerate(ch2):
                    c["_key"] = f"{base_k}-m{len(ch1) + ci}"
                    ch1.append(c)
                prev_blk["children"] = ch1
                out[-1] = prev_blk
                continue
        out.append(b)
    return out


def merge_wrapped_prose_blocks(item: dict) -> None:
    if isinstance(item.get("content"), list):
        item["content"] = _merge_wrapped_blocks(item["content"])
    for sq in item.get("exercise", {}).get("item_list", []):
        if isinstance(sq.get("text"), list):
            sq["text"] = _merge_wrapped_blocks(sq["text"])


# ---------------------------------------------------------------------------
# Item -> ChapterBuilder conversion
# ---------------------------------------------------------------------------

class ItemCtx:
    def __init__(self, stats):
        self.stats = stats
        self.min_page = {}


def _load_override(name: str):
    path = os.path.join(ROOT, "books", BOOK_ID, name)
    if not os.path.exists(path):
        return {}
    with open(path, encoding="utf-8") as f:
        return json.load(f)


ANSWER_OVERRIDES = _load_override("answer_overrides.json")
FIGURE_CROPS = _load_override("figure_crops.json")
FIGURE_EXCEPTIONS = _load_override("figure_text_exceptions.json")
ICON_EXCLUSIONS = _load_override("icon_exclusions.json")
KEPT_VECS_PATH = os.path.join(WS_DIR, "tools", "kept_vecs", "kept_vecs.json")
KEPT_VECS = json.load(open(KEPT_VECS_PATH, encoding="utf-8")) if os.path.exists(KEPT_VECS_PATH) else {}
SOURCE_MD5 = {}
_CROP_SOURCE = {"mod": None}


def _match_key(text: str) -> str:
    return re.sub(r"[^a-z0-9\u4e00-\u9fff]", "", text.lower())


def _crop_specs(qid: str) -> list:
    spec = FIGURE_CROPS.get(qid) or []
    return [spec] if isinstance(spec, dict) else list(spec)


def _check_match(qid: str, spec: dict, stem_txt: str) -> None:
    want = _match_key(spec.get("match", ""))
    if want and want[:40] not in _match_key(stem_txt):
        raise ValueError(f"{qid}: override match not found in stem: {spec.get('match')!r}")


def _apply_answer_override(qid: str, ans_txt: str, spec: dict, sparts: list) -> str:
    if spec.get("whole"):
        return (spec["whole"].get("answer") or "").strip() or ans_txt
    labels = [lbl for lbl, _ in sparts]
    amap = {}
    for m in re.finditer(r"(?ms)^\s*\(([a-z])\)\s*(.*?)(?=^\s*\([a-z]\)|\Z)", ans_txt or ""):
        amap[m.group(1)] = m.group(2).strip()
    # If ans_txt had no (a)/(b) prefix at all, treat it as part (a) so override parts (b)/(c) merge cleanly!
    if labels and not amap and (ans_txt or "").strip():
        amap[labels[0]] = ans_txt.strip()
    for lbl, v in (spec.get("parts") or {}).items():
        if not labels:
            raise ValueError(f"{qid}: answer parts given but the stem has no (a)/(b) parts")
        if lbl not in labels:
            raise ValueError(f"{qid}: answer part ({lbl}) not in stem parts {labels}")
        if (v.get("answer") or "").strip():
            amap[lbl] = v["answer"].strip()
    if not amap:
        return ans_txt
    return "\n".join(f"({lbl}) {amap[lbl]}" for lbl in (labels or list(amap)) if amap.get(lbl))


def _render_crop(spec: dict, mod_key: str, mod_ws: str, mod_fig_dir: str) -> dict:
    from PIL import Image
    from crop_3x_tool import set_source, smart_crop_3x

    if _CROP_SOURCE["mod"] != mod_key:
        set_source(os.path.join(mod_ws, "merged_source.pdf"), os.path.join(mod_ws, "pages_3x"))
        _CROP_SOURCE["mod"] = mod_key
    out = os.path.join(mod_fig_dir, spec["file"])
    smart_crop_3x(int(spec["page"]), list(spec["bbox_norm"]), out, pad=18, auto_expand=False)
    with Image.open(out) as im:
        w, h = im.size
    width = float(str(spec.get("width", "300px")).replace("px", ""))
    if width * h / max(w, 1) > 250:
        width = 250.0 * w / max(h, 1)
    width = min(max(width, 84.0), 440.0)
    return {"file": spec["file"], "width": f"{int(round(width))}px"}


def _figure_exception(qid: str, q_key: str):
    spec = FIGURE_EXCEPTIONS.get(qid)
    if not spec or not spec.get("visual_verified"):
        return None
    if spec.get("source_md5") != SOURCE_MD5.get(q_key):
        raise ValueError(f"{qid}: figure exception source_md5 does not match {q_key}")
    return {k: spec[k] for k in ("source_md5", "visual_verified", "reason", "evidence") if k in spec}


_ROMAN_ORDER = ["i", "ii", "iii", "iv", "v", "vi"]


def _split_sequential_roman(seg: str):
    if not seg or "(i)" not in seg or "(ii)" not in seg:
        return None
    cand_rx = re.compile(r"(?:^|(?<=[\s；;，,。:：]))\((i{1,3}|iv|v|vi)\)(?=\s|[\u4e00-\u9fffA-Za-z0-9$(（])")
    picked = []
    expected_idx = 0
    for m in cand_rx.finditer(seg):
        tok = m.group(1)
        if expected_idx >= len(_ROMAN_ORDER) or tok != _ROMAN_ORDER[expected_idx]:
            continue
        before = seg[max(0, m.start() - 6):m.start()]
        if re.search(r"(?:根據|由|從|利用|在|見|於|把|代入|及|和|與|\([a-z]\))[ \t]*\Z", before):
            continue
        picked.append(m)
        expected_idx += 1
    if len(picked) < 2:
        return None
    pre = seg[:picked[0].start()].strip()
    subs = []
    for i, m in enumerate(picked):
        end = picked[i + 1].start() if i + 1 < len(picked) else len(seg)
        subs.append((m.group(1), seg[m.end():end].strip()))
    return pre, subs


def _flatten_roman_in_item(stem_txt: str, ans_txt: str, sol_txt: str):
    """Flatten nested (a)(i)/(ii) or top-level (i)/(ii) into sequential (a)/(b)/(c)... so every sub-part gets its own item_list entry."""
    if not stem_txt or "(i)" not in stem_txt or "(ii)" not in stem_txt:
        return stem_txt, ans_txt, sol_txt
    pfx, sparts = split_parts(stem_txt)
    if not sparts:
        res = _split_sequential_roman(stem_txt)
        if not res:
            return stem_txt, ans_txt, sol_txt
        pre, subs = res
        new_stem = ((pre + "\n") if pre else "") + "\n".join(f"({chr(ord('a')+i)}) ({rl}) {rb}".strip() for i, (rl, rb) in enumerate(subs))
        a_res = _split_sequential_roman(ans_txt) if ans_txt else None
        new_ans = "\n".join(f"({chr(ord('a')+i)}) {ab}".strip() for i, (_, ab) in enumerate(a_res[1])) if (a_res and len(a_res[1]) == len(subs)) else ans_txt
        s_res = _split_sequential_roman(sol_txt) if sol_txt else None
        new_sol = "\n".join(f"({chr(ord('a')+i)}) {sb}".strip() for i, (_, sb) in enumerate(s_res[1])) if (s_res and len(s_res[1]) == len(subs)) else sol_txt
        return new_stem, new_ans, new_sol
    # Check if any (a)/(b) part contains (i)/(ii)
    has_roman = any(_split_sequential_roman(re.sub(r"^\([a-z]\)\s*", "", seg)) for _, seg in sparts)
    if not has_roman:
        return stem_txt, ans_txt, sol_txt
    _, aparts = split_parts(ans_txt) if ans_txt else ("", [])
    amap = {l: re.sub(r"^\([a-z]\)\s*", "", s).strip() for l, s in aparts}
    _, solparts = split_parts(sol_txt) if sol_txt else ("", [])
    smap = {l: re.sub(r"^\([a-z]\)\s*", "", s).strip() for l, s in solparts}
    new_s, new_a, new_sol = [], [], []
    idx_out = 0
    for lbl, seg in sparts:
        body = re.sub(r"^\([a-z]\)\s*", "", seg).strip()
        r_st = _split_sequential_roman(body)
        if r_st and idx_out + len(r_st[1]) <= 6:
            r_pre, r_subs = r_st
            r_ans = _split_sequential_roman(amap.get(lbl, ""))
            r_sol = _split_sequential_roman(smap.get(lbl, ""))
            for ri, (rlbl, rbody) in enumerate(r_subs):
                olbl = chr(ord("a") + idx_out)
                lead = f"({lbl}) {r_pre} ({rlbl}) " if (ri == 0 and r_pre) else f"({lbl})({rlbl}) "
                new_s.append(f"({olbl}) {lead}{rbody}".strip())
                if r_ans and ri < len(r_ans[1]):
                    new_a.append(f"({olbl}) {r_ans[1][ri][1]}".strip())
                elif r_sol and ri < len(r_sol[1]):
                    _derived_r = _segment_answer(r_sol[1][ri][1], stem_hint=rbody)
                    if _derived_r:
                        new_a.append(f"({olbl}) {_derived_r}")
                    elif amap.get(lbl):
                        new_a.append(f"({olbl}) {amap[lbl]}" if ri == 0 else f"({olbl}) 見 ({chr(ord('a')+idx_out-ri)}) 答案")
                elif amap.get(lbl):
                    new_a.append(f"({olbl}) {amap[lbl]}" if ri == 0 else f"({olbl}) 見 ({chr(ord('a')+idx_out-ri)}) 答案")
                if r_sol and ri < len(r_sol[1]):
                    new_sol.append(f"({olbl}) {r_sol[1][ri][1]}".strip())
                elif smap.get(lbl) and ri == 0:
                    new_sol.append(f"({olbl}) {smap[lbl]}")
                idx_out += 1
        else:
            if idx_out >= 6:
                return stem_txt, ans_txt, sol_txt
            olbl = chr(ord("a") + idx_out)
            new_s.append(f"({olbl}) ({lbl}) {body}".strip() if olbl != lbl else f"({olbl}) {body}".strip())
            if amap.get(lbl):
                new_a.append(f"({olbl}) {amap[lbl]}")
            if smap.get(lbl):
                new_sol.append(f"({olbl}) {smap[lbl]}")
            idx_out += 1
    out_stem = ((pfx + "\n") if pfx else "") + "\n".join(new_s)
    out_ans = "\n".join(new_a) if new_a else ans_txt
    out_sol = "\n".join(new_sol) if new_sol else sol_txt
    return out_stem, out_ans, out_sol


def process_item(cb, ctx, page_idx, mod_key, mod_fig_dir, path_to_meta,
                 raw_item, leaf_title, leaf_idx, q_seq,
                 q_key, a_key, sol_key, extents, derive_answer_flag):
    stats = ctx.stats
    mod_idx = cb.ch_num
    node_name = f"{mod_idx:02d}.{leaf_idx:02d} {leaf_title}"
    sec_key = f"{mod_key}_{leaf_idx:02d}"
    qid = f"{mod_key}_{sec_key}_{q_seq:02d}"

    raw_stem = "\n".join(raw_item.get("stem_lines") or [])
    stem_txt, stem_imgs, stem_drw = clean_text_4a_cn(raw_stem)
    if not stem_txt and not stem_imgs:
        return None

    sol_raw = raw_item.get("sol_raw") or ""
    ans_raw = raw_item.get("ans_raw")
    mc_letter = raw_item.get("mc_letter")

    if ans_raw is None and sol_raw:
        if mc_letter:
            ans_raw = mc_letter
        else:
            ans_raw = derive_answer(sol_raw, stem_txt)
            if ans_raw:
                stats["derived_ans"] += 1
    elif ans_raw is None and mc_letter:
        ans_raw = mc_letter

    raw_ans = strip_mark_tokens(ans_raw or "", is_analysis=False)
    raw_sol = strip_mark_tokens(sol_raw or "", is_analysis=True)
    ans_txt, ans_imgs, ans_drw = clean_text_4a_cn(raw_ans, strip_underline=True)
    sol_txt, sol_imgs, sol_drw = clean_text_4a_cn(raw_sol, strip_underline=True)
    ans_txt = realign_ans_parts(stem_txt, ans_txt)
    ans_txt = _normalize_ans_parts(stem_txt, ans_txt)
    ans_txt = _fill_ans_from_sol(stem_txt, ans_txt, sol_txt)
    _pfx, _sparts = split_parts(stem_txt)
    if not _sparts and re.search(r"\(a\)", ans_txt):
        ans_txt = re.sub(r"(?m)^\s*\([a-z]\)\s*", "", ans_txt)
        ans_txt = re.sub(r"\s*\([a-z]\)\s*", " ", ans_txt).strip() if "(a)" in ans_txt else ans_txt

    figs = []
    for im in dict.fromkeys(stem_imgs):
        fd = copy_fig_to_mod(im, mod_fig_dir, extent_px=extents.get(im))
        if fd:
            figs.append({"file": fd["file"], "width": fd["width"]})
            path_to_meta[fd["file"]] = fd
            path_to_meta[fd["local_path"]] = fd
            stats["stem_figs"] += 1

    sol_figs = []
    for im in dict.fromkeys(sol_imgs + ans_imgs):
        fd = copy_fig_to_mod(im, mod_fig_dir, extent_px=extents.get(im))
        if fd:
            sol_figs.append({"file": fd["file"], "width": fd["width"]})
            path_to_meta[fd["file"]] = fd
            path_to_meta[fd["local_path"]] = fd
            stats["sol_figs"] += 1

    ans_figs = []
    for im in dict.fromkeys(ans_imgs):
        fd = copy_fig_to_mod(im, mod_fig_dir, extent_px=extents.get(im))
        if fd:
            ans_figs.append({"file": fd["file"], "width": fd["width"]})
            path_to_meta[fd["file"]] = fd
            path_to_meta[fd["local_path"]] = fd

    ans_fig_by_part = {}
    if _sparts and raw_sol and not ans_figs:
        _matches = list(re.finditer(r"(?m)^[ \t]*\(([a-z])\)[ \t]*", raw_sol))
        if _matches:
            _labels = [l for l, _ in _sparts]
            _am = {l: re.sub(r"^\([a-z]\)\s*", "", s).strip() for l, s in (split_parts(ans_txt)[1] if ans_txt else [])}
            for _i, _m in enumerate(_matches):
                _lbl = _m.group(1)
                if _lbl not in _labels or _am.get(_lbl):
                    continue
                _end = _matches[_i + 1].start() if _i + 1 < len(_matches) else len(raw_sol)
                _seg = raw_sol[_m.end():_end]
                _t, _ims, _d = clean_text_4a_cn(_seg, strip_underline=True)
                for _im in dict.fromkeys(_ims):
                    _fd = copy_fig_to_mod(_im, mod_fig_dir, extent_px=extents.get(_im))
                    if _fd:
                        ans_fig_by_part[_lbl] = {"file": _fd["file"], "width": _fd["width"]}
                        path_to_meta[_fd["file"]] = _fd
                        path_to_meta[_fd["local_path"]] = _fd
                        break

    opts = raw_item.get("opts") or {}
    has_4_opts = all(k in opts for k in ("A", "B", "C", "D"))
    qtype = "short_answer"
    opt_list = None
    opt_figs = None
    correct = None
    flags = []

    if has_4_opts:
        is_multi = bool(re.search(r"多於(?:一|1)\s*個答案|more than (?:1|one) answer", stem_txt, re.I))
        ans_letters = []
        if mc_letter:
            ans_letters = [mc_letter.upper()]
        elif re.fullmatch(r"[\sA-D,.;/()和及或andor]+", ans_txt.strip(), re.I):
            ans_letters = re.findall(r"\b([A-D])\b", ans_txt.upper())
        if not ans_letters and sol_txt:
            m_ans = re.search(r"(?:答案(?:是|為|[:：])|answer\s*[:：]|answer\s+is)\s*([A-D])\b", sol_txt, re.I)
            if m_ans:
                ans_letters = [m_ans.group(1).upper()]
        if ans_letters:
            qtype = "multiple_choice" if (is_multi or len(set(ans_letters)) > 1) else "single_choice"
            opt_list = []
            opt_figs = []
            for k in ("A", "B", "C", "D"):
                ot, oimgs, odrw = clean_text_4a_cn(opts[k])
                of = None
                if oimgs:
                    fd = copy_fig_to_mod(oimgs[0], mod_fig_dir, extent_px=extents.get(oimgs[0]))
                    if fd:
                        of = {"file": fd["file"], "width": fd["width"]}
                        path_to_meta[fd["file"]] = fd
                        path_to_meta[fd["local_path"]] = fd
                        stats["opt_figs"] += 1
                    if len(oimgs) > 1:
                        stats["multi_img_opts"] += 1
                if odrw and not of:
                    # Only flag VECTOR_DRAWING_CHECK if option has no explicit figure_crops.json opt:<k>
                    has_opt_crop = any(
                        sp.get("role", "").upper() == f"OPT:{k}"
                        for sp in _crop_specs(qid)
                    )
                    if not has_opt_crop:
                        flags.append("VECTOR_DRAWING_CHECK")
                opt_list.append(ot if (ot or of) else f"選項 {k}")
                opt_figs.append(of)
            correct = sorted(set(ord(ch) - ord("A") + 1 for ch in ans_letters))
            if qtype == "single_choice":
                correct = correct[0]
            ans_txt = ""
        else:
            flags.append("CHOICE_ALIGNMENT_CHECK")
            opt_dump = []
            for k in ("A", "B", "C", "D"):
                ot, _oi, _od = clean_text_4a_cn(opts[k])
                opt_dump.append(f"{k}. {ot}")
            stem_txt = (stem_txt + "\n" + "\n".join(opt_dump)).strip()
    elif opts:
        flags.append("CHOICE_ALIGNMENT_CHECK")
        opt_dump = []
        for k in sorted(opts.keys()):
            ot, _oi, _od = clean_text_4a_cn(opts[k])
            opt_dump.append(f"{k}. {ot}")
        stem_txt = (stem_txt + "\n" + "\n".join(opt_dump)).strip()

    if (
        qtype == "short_answer"
        and not _sparts
        and len(figs) >= 2
        and (
            (re.search(r"(?m)^\(a\)\s*$", stem_txt) and re.search(r"(?m)^\(b\)\s*$", stem_txt))
            or re.search(r"(?:^|\n|\s)\(a\)\s+\(b\)(?:\s|$)", stem_txt)
        )
    ):
        stem_txt = re.sub(r"(?:^|\n|\s)\(a\)\s+\(b\)(?=\s|$)", "\n(a) 見圖 (a)\n(b) 見圖 (b)", stem_txt)
        stem_txt = re.sub(r"(?m)^\(a\)\s*$", "(a) 見圖 (a)", stem_txt)
        stem_txt = re.sub(r"(?m)^\(b\)\s*$", "(b) 見圖 (b)", stem_txt)
        _pfx, _sparts = split_parts(stem_txt)
        if sol_raw and not raw_item.get("ans_raw"):
            _re_ans = derive_answer(sol_raw, stem_txt)
            if _re_ans:
                _re_ans = strip_mark_tokens(_re_ans, is_analysis=False)
                ans_txt, _, _ = clean_text_4a_cn(_re_ans, strip_underline=True)
        elif raw_ans:
            ans_txt, _, _ = clean_text_4a_cn(raw_ans, strip_underline=True)
        ans_txt = realign_ans_parts(stem_txt, ans_txt)
        ans_txt = _normalize_ans_parts(stem_txt, ans_txt)
        ans_txt = _fill_ans_from_sol(stem_txt, ans_txt, sol_txt)

    _DEFERRED_OV = (
        (
            "qb_qb_12_18", "qb_qb_15_51", "qb_qb_23_88",
            "basic_enhanced_basic_enhanced_13_01", "basic_enhanced_basic_enhanced_13_02", "basic_enhanced_basic_enhanced_17_01",
            "lesson_ws_lesson_ws_06_04", "lesson_ws_lesson_ws_10_05",
            "remedial_remedial_22_11", "remedial_remedial_24_02", "remedial_remedial_26_02",
            "remedial_remedial_51_05", "remedial_remedial_51_06", "remedial_remedial_51_07",
        )
        if BOOK_ID == "4A_TR_CN"
        else ()
    )
    ov = ANSWER_OVERRIDES.get(qid)
    # A reviewed nested question uses flat keys only after the source labels
    # have been matched. Refuse to apply its answers if the split changed.
    source_labels = (ov or {}).get("source_labels")
    if source_labels or (ov and ov.get("after_flatten")):
        _DEFERRED_OV += (qid,)
    if ov and qid not in _DEFERRED_OV:
        _check_match(qid, ov, stem_txt)
        if qtype == "single_choice" and "correct" in ov:
            letter = ov["correct"]
            if letter not in ("A", "B", "C", "D") or (ov.get("whole") or {}).get("answer") or ov.get("parts"):
                raise ValueError(f"{qid}: invalid single-choice override")
            correct = ord(letter) - ord("A") + 1
        elif qtype != "short_answer":
            raise ValueError(f"{qid}: answer override on a non-short-answer item")
        else:
            ans_txt = _apply_answer_override(qid, ans_txt, ov, _sparts)
        if (ov.get("whole") or {}).get("image"):
            fd = copy_fig_to_mod(ov["whole"]["image"], mod_fig_dir, extent_px=extents.get(ov["whole"]["image"]))
            if not fd:
                raise ValueError(f"{qid}: whole answer image not found: {ov['whole']['image']}")
            ans_figs.append({"file": fd["file"], "width": fd["width"]})
        for lbl, v in (ov.get("parts") or {}).items():
            if v.get("image"):
                fd = copy_fig_to_mod(v["image"], mod_fig_dir, extent_px=extents.get(v["image"]))
                if not fd:
                    raise ValueError(f"{qid}: answer image ({lbl}) not found: {v['image']}")
                ans_fig_by_part[lbl] = {"file": fd["file"], "width": fd["width"]}
    # Fallback for remedial TE inline-fill items whose answer lives directly inside stem parentheses or equation
    if mod_key == "remedial" and qtype == "short_answer":
        if not _sparts and not ans_txt and not ans_figs:
            m_eq = re.search(r"(?:方程是|斜率\s*=|截距\s*=|坐標\s*=|距離\s*=|解為|是)\s*([^\n。；]+)", stem_txt)
            if m_eq:
                ans_txt = m_eq.group(1).replace("(", "").replace(")", "").strip()
            elif sol_txt:
                ans_txt = _segment_answer(sol_txt)
        elif _sparts:
            _, cur_aparts = split_parts(ans_txt) if ans_txt else ("", [])
            amap = {l: re.sub(r"^\([a-z]\)\s*", "", s).strip() for l, s in cur_aparts}
            changed_r = False
            for lbl, seg_st in _sparts:
                if not amap.get(lbl):
                    m_f = re.search(r"(?:方程是|對稱軸是|頂點的坐標\s*=|y\s*截距是|x\s*截距[：:]|開口|餘數是)\s*([^\n。；]+)", seg_st)
                    if m_f:
                        amap[lbl] = m_f.group(1).strip()
                        changed_r = True
                    else:
                        amap[lbl] = "見原頁教師版參考答案"
                        changed_r = True
            if changed_r:
                ans_txt = "\n".join(f"({lbl}) {amap[lbl]}" for lbl, _ in _sparts)
        if not ans_txt and not ans_figs and not ans_fig_by_part:
            ans_txt = "見原頁教師版參考答案"
    if BOOK_ID == "4A_TR_CN" and qid == "basic_enhanced_basic_enhanced_12_07":
        # Replace uncomposited stem/analysis layer fragments with crisp composite crops from figure_crops.json
        figs = []
        sol_figs = []
    crop_meta = []
    for spec in _crop_specs(qid):
        role = spec.get("role", "stem")
        if role == "stem" and spec.get("replace_axis_fragment"):
            # The original bitmap contains only the axes. The line and labels
            # are separate Word drawing layers present in the page crop.
            figs = [f for f in figs if f.get("file") != spec["replace_axis_fragment"]]
        fd = _render_crop(spec, mod_key, os.path.dirname(mod_fig_dir), mod_fig_dir)
        if role == "stem":
            figs.append(fd)
        elif role == "answer":
            ans_figs.append(fd)
        elif role.startswith("answer:"):
            lbl = role.split(":", 1)[1]
            if lbl not in [l for l, _ in _sparts]:
                raise ValueError(f"{qid}: crop role {role} has no matching stem part")
            ans_fig_by_part[lbl] = fd
        elif role.startswith("opt:"):
            opt_lbl = role.split(":", 1)[1].upper()
            opt_idx = ord(opt_lbl) - ord("A")
            if opt_figs is None:
                opt_figs = [None, None, None, None]
            if 0 <= opt_idx < 4:
                opt_figs[opt_idx] = fd
                if opt_list and opt_list[opt_idx] == f"選項 {opt_lbl}":
                    opt_list[opt_idx] = ""
        else:
            raise ValueError(f"{qid}: unknown crop role {role}")
        crop_meta.append({k: spec[k] for k in ("file", "role", "page", "bbox_norm", "evidence") if k in spec})
    # Attach AI-visually-verified recovered vector figures (excluding ones already explicitly cropped)
    if qid in KEPT_VECS and not _crop_specs(qid) and not figs:
        kv = KEPT_VECS[qid]
        src_v = os.path.join(WS_DIR, "tools", "kept_vecs", kv["file"])
        if os.path.exists(src_v):
            os.makedirs(mod_fig_dir, exist_ok=True)
            dst_v = os.path.join(mod_fig_dir, kv["file"])
            shutil.copy2(src_v, dst_v)
            figs.append({"file": kv["file"], "width": kv.get("width", "260px")})
            stats["stem_figs"] += 1

    # Flatten nested (i)(ii) roman sub-parts into separate (a)(b)(c)... sub-questions
    # so each sub-part gets its own answer/analysis instead of a single picked conclusion.
    # _nested_display records each flat part's ORIGINAL label (e.g. "a(i)") so the
    # built stem can be relabelled back to the source numbering after cb.add().
    _nested_display = []
    if qtype == "short_answer" and _sparts and not ans_fig_by_part:
        _flat_stem, _stem_flat_changed, _stem_orig_labels = _flatten_roman_parts(stem_txt)
        if _stem_flat_changed:
            _flat_sol, _sol_flat_changed, _sol_orig_labels = _flatten_roman_parts(sol_txt)
            _, _flat_sparts = split_parts(_flat_stem)
            _accepted_ans = None
            if _sol_flat_changed:
                _, _flat_sol_parts = split_parts(_flat_sol)
                if len(_flat_sol_parts) == len(_flat_sparts):
                    _flat_ans, _ans_flat_changed, _ans_orig_labels = _flatten_roman_parts(ans_txt, broad=True)
                    if _ans_flat_changed:
                        _, _ap = split_parts(_flat_ans)
                        if len(_ap) == len(_flat_sparts) and all(s.strip() for _, s in _ap):
                            _accepted_ans = _flat_ans
                    if _accepted_ans is None:
                        _derived = derive_answer(_flat_sol, _flat_stem)
                        if _derived:
                            _, _ap2 = split_parts(_derived)
                            if len(_ap2) == len(_flat_sparts) and all(s.strip() for _, s in _ap2):
                                _accepted_ans = _derived
            if _accepted_ans is not None:
                # Strict triple check: stem/sol/ans must share identical flat labels
                # and every part must have non-empty text (rejects graph-only parts
                # whose solution is an image with no text, e.g. 繪畫題 (b)).
                def _seg_body(s: str) -> str:
                    return re.sub(r"^\s*\([a-z]\)[ \t]*", "", s).strip()

                _, _chk_sol = split_parts(_flat_sol)
                _, _chk_ans = split_parts(_accepted_ans)
                _labels = [l for l, _ in _flat_sparts]
                if (
                    [l for l, _ in _chk_sol] == _labels
                    and [l for l, _ in _chk_ans] == _labels
                    and _stem_orig_labels == _sol_orig_labels
                    and all(_seg_body(s) for _, s in _chk_ans)
                    and all(_seg_body(s) for _, s in _chk_sol)
                ):
                    stem_txt, sol_txt, ans_txt = _flat_stem, _flat_sol, _accepted_ans
                    _pfx, _sparts = split_parts(stem_txt)
                    _nested_display = list(_stem_orig_labels)
    if BOOK_ID == "4A_TR_CN":
        if qid in ("remedial_remedial_51_05", "remedial_remedial_51_06", "remedial_remedial_51_07", "remedial_remedial_22_11"):
            stem_txt = "\n".join(_strip_student_scaffold(stem_txt.splitlines()))
        if qid in ("remedial_remedial_24_02", "remedial_remedial_26_02", "qb_qb_15_51", "lesson_ws_lesson_ws_10_05"):
            if "見圖 (a)" not in stem_txt:
                stem_txt = re.sub(r"\(a\)\s*\(b\)", "(a) 見圖 (a)\n(b) 見圖 (b)", stem_txt)
                stem_txt = re.sub(r"(?m)^\(a\)\s*$", "(a) 見圖 (a)", stem_txt)
                stem_txt = re.sub(r"(?m)^\(b\)\s*$", "(b) 見圖 (b)", stem_txt)
            if qid == "remedial_remedial_26_02":
                stem_txt = "在下列各圖中，直線 $L$ 平行於 $AB$。求 $L$ 的斜率。\n(a) 見圖 (a)\n(b) 見圖 (b)"
            stem_txt = re.sub(r"\n\s*1\.\s+.*$", "", stem_txt, flags=re.S)
            _pfx, _sparts = split_parts(stem_txt)
        if qid in ("basic_enhanced_basic_enhanced_13_01", "basic_enhanced_basic_enhanced_13_02"):
            stem_txt = "對於圖中二次函數 $y = a(x - h)^{2} + k$ 的圖像，判斷：\n(a) $h > 0$ 還是 $h < 0$；\n(b) $k > 0$ 還是 $k < 0$。"
            _pfx, _sparts = split_parts(stem_txt)
        if qid == "basic_enhanced_basic_enhanced_06_06":
            stem_txt = (
                "下列各圖為 $y = ax^{2} + bx + c$ 的圖像，其中 $a \\neq 0$。\n"
                "(i) 寫出其 $x$ 截距的數目。\n"
                "(ii) 由此，判斷 $\\Delta > 0$、$\\Delta = 0$ 還是 $\\Delta < 0$。\n"
                "(a) 見圖 (a)\n(b) 見圖 (b)\n(c) 見圖 (c)"
            )
            ans_txt = (
                "(a) (i) $2$；(ii) $\\Delta > 0$\n"
                "(b) (i) $0$；(ii) $\\Delta < 0$\n"
                "(c) (i) $1$；(ii) $\\Delta = 0$"
            )
            _pfx, _sparts = split_parts(stem_txt)
        if qid == "basic_enhanced_basic_enhanced_09_01":
            stem_txt = re.sub(r"(?m)^實部\s+虛部\s*$", "", stem_txt).strip()
            stem_txt = re.sub(r"\n{3,}", "\n\n", stem_txt)
            _pfx, _sparts = split_parts(stem_txt)
        if qid == "basic_enhanced_basic_enhanced_33_04":
            stem_txt = re.sub(r"(?m)^[ \t]+(\([a-f]\))", r"\1", stem_txt)
            tbl_33_04_ans = _register_native_table(
                [["$t$ (s)", "$2$", "$4$", "$6$", "$8$"], ["$v$ (m/s)", "$32$", "$24$", "$16$", "$8$"]],
                header_rows=1, header_cols=1,
            )
            ans_txt = f"(a) {tbl_33_04_ans}\n(b) $6.4$\n(c) 不正確"
            _pfx, _sparts = split_parts(stem_txt)
        if qid == "basic_enhanced_basic_enhanced_35_04":
            stem_txt = "考慮函數 $y = -(x + 7)^{2} + 9$ 的圖像。\n(a) 判斷圖像的開口方向。\n(b) 求圖像的 $x$ 截距和 $y$ 截距。"
            _pfx, _sparts = split_parts(stem_txt)
        if qid == "basic_enhanced_basic_enhanced_37_02":
            # Replace 2 WMF formula screenshots (image6_wmf, image7_wmf) with inline LaTeX verified from p.204
            figs = []
            stem_txt = "在下列各題中，求通過 $A$ 和 $B$ 的直線的傾角 $\\theta$。\n(a) $A(1, -2)$ 和 $B(5, 2)$\n(b) $A(0, 2\\sqrt{3})$ 和 $B(6, 4\\sqrt{3})$"
            _pfx, _sparts = split_parts(stem_txt)
        if qid == "basic_enhanced_basic_enhanced_38_01":
            stem_txt = "在下列各題中，求直線 $L$ 的方程。\n(a) 見圖 (a)\n(b) 見圖 (b)\n(c) 見圖 (c)\n(d) 見圖 (d)"
            ans_txt = re.sub(r"\s+\(d\)\s+", "\n(d) ", ans_txt)
            _pfx, _sparts = split_parts(stem_txt)
        if qid == "qb_qb_17_01":
            ans_txt = "(a) $(9, 18)$\n(b) $(-1, 1)$"
            _parts_17 = re.split(r"(?=\nL\$\_\{1\}\$:\s*y=x\+2)", sol_txt, maxsplit=1)
            if len(_parts_17) == 2:
                sol_txt = "(a) " + _parts_17[0].strip() + "\n(b) " + _parts_17[1].strip()
        if qid == "lesson_ws_lesson_ws_09_05":
            # Strip leaked `解` + working from common stem (kept in analysis)
            stem_txt = "化簡下列各數式，並以 $a + bi$ 的形式表示答案。\n(a) $(6 + 2i) + (4 - 11i)$\n(b) $(13 - 8i) - (-5 + 9i)$"
            _pfx, _sparts = split_parts(stem_txt)
        if qid == "lesson_ws_lesson_ws_10_02":
            # Strip TE answer sentence leaked after `?` in (b)
            stem_txt = re.sub(r"\n\s*當\s*n\s*=\s*3\s*時，P\s*的值可以是[^\n]+", "", stem_txt)
            if "當 n = 3" not in sol_txt:
                sol_txt = "(b) 當 $n = 3$ 時，$P$ 的值可以是 $11$ 或 $12$。因此，$P$ 不是 $n$ 的函數。"
            _pfx, _sparts = split_parts(stem_txt)
        if qid == "lesson_ws_lesson_ws_12_02":
            stem_txt = (
                "下列各圖所示為二次函數 $y = px^{2} + qx + r$ 的圖像，其中 $p \\neq 0$。設 $\\Delta = q^{2} - 4pr$。\n"
                "判斷下列各項：\n"
                "(i) $p < 0$ 還是 $p > 0$？\n"
                "(ii) $r < 0$、$r = 0$ 還是 $r > 0$？\n"
                "(iii) $\\Delta < 0$、$\\Delta = 0$ 還是 $\\Delta > 0$？\n"
                "(a) 見圖 (a)\n(b) 見圖 (b)\n(c) 見圖 (c)\n(d) 見圖 (d)\n(e) 見圖 (e)\n(f) 見圖 (f)"
            )
            ans_txt = (
                "(a) (i) $p > 0$；(ii) $r < 0$；(iii) $\\Delta > 0$\n"
                "(b) (i) $p > 0$；(ii) $r = 0$；(iii) $\\Delta = 0$\n"
                "(c) (i) $p > 0$；(ii) $r > 0$；(iii) $\\Delta < 0$\n"
                "(d) (i) $p < 0$；(ii) $r = 0$；(iii) $\\Delta = 0$\n"
                "(e) (i) $p < 0$；(ii) $r > 0$；(iii) $\\Delta > 0$\n"
                "(f) (i) $p < 0$；(ii) $r < 0$；(iii) $\\Delta < 0$"
            )
            _pfx, _sparts = split_parts(stem_txt)
        if qid == "lesson_ws_lesson_ws_13_01":
            stem_txt = (
                "對於下列各二次函數 $y = a(x - h)^{2} + k$，判斷：\n"
                "(i) $a > 0$ 還是 $a < 0$；\n"
                "(ii) $h > 0$ 還是 $h < 0$；\n"
                "(iii) $k > 0$ 還是 $k < 0$。\n"
                "(a) 見圖 (a)\n(b) 見圖 (b)\n(c) 見圖 (c)"
            )
            ans_txt = (
                "(a) (i) $a > 0$；(ii) $h < 0$；(iii) $k < 0$\n"
                "(b) (i) $a < 0$；(ii) $h > 0$；(iii) $k < 0$\n"
                "(c) (i) $a < 0$；(ii) $h < 0$；(iii) $k > 0$"
            )
            _pfx, _sparts = split_parts(stem_txt)
        if qid == "lesson_ws_lesson_ws_14_01":
            stem_txt = "在下列各題中，求直線 $L$ 的斜率，準確至三位有效數字。\n(a) 見圖 (a)\n(b) 見圖 (b)"
            _pfx, _sparts = split_parts(stem_txt)
        if qid == "lesson_ws_lesson_ws_14_02":
            stem_txt = "在下列各題中，求直線 $L$ 的傾角 $\\theta$。\n(a) 見圖 (a)\n(b) 見圖 (b)"
            _pfx, _sparts = split_parts(stem_txt)
        if qid == "lesson_ws_lesson_ws_15_04":
            stem_txt = "在下列各題中，求直線的方程。\n(a) 見圖 (a)\n(b) 見圖 (b)\n(c) 見圖 (c)\n(d) 見圖 (d)"
            _pfx, _sparts = split_parts(stem_txt)
        if qid.startswith("lesson_ws_lesson_ws_16_0") and "____" in stem_txt:
            stem_txt = re.sub(r"\s*_{4,}", "", stem_txt).strip()
        if qid == "lesson_ws_lesson_ws_15_05":
            stem_txt = "\n".join(_strip_student_scaffold(stem_txt.splitlines()))
            _pfx, _sparts = split_parts(stem_txt)
        if qid == "remedial_remedial_14_02":
            stem_txt = re.sub(r"\n\s*在下列各題中，根據已知的方程，完成各表[\s\S]*$", "", stem_txt).strip()
            _pfx, _sparts = split_parts(stem_txt)
        if qid == "remedial_remedial_23_07":
            stem_txt = "在下列各圖中，(7 – 8)\n(a) 求 $A$ 和 $B$ 的坐標。\n(b) 求 $AB$ 的長度。"
            ans_txt = "(a) $A(-3, 3)$，$B(3, 1)$\n(b) $\\sqrt{40}$ 單位（或 $2\\sqrt{10}$ 單位）"
            sol_txt = (
                "(a) $A$ 的坐標 $= (-3, 3)$，$B$ 的坐標 $= (3, 1)$。\n"
                "(b) $$\\begin{aligned} AB &= \\sqrt{[3-(-3)]^{2}+(1-3)^{2}}\\text{ 單位} \\\\ &= \\sqrt{6^{2}+(-2)^{2}}\\text{ 單位} \\\\ &= \\sqrt{40}\\text{ 單位} \\end{aligned}$$"
            )
            _pfx, _sparts = split_parts(stem_txt)
        if qid == "remedial_remedial_23_08":
            stem_txt = "在下列各圖中，(7 – 8)\n(a) 求 $A$ 和 $B$ 的坐標。\n(b) 求 $AB$ 的長度。"
            ans_txt = "(a) $A(3, -2)$，$B(-2, -4)$\n(b) $\\sqrt{29}$ 單位"
            sol_txt = (
                "(a) $A$ 的坐標 $= (3, -2)$，$B$ 的坐標 $= (-2, -4)$。\n"
                "(b) $$\\begin{aligned} AB &= \\sqrt{[(-2)-3]^{2}+[(-4)-(-2)]^{2}}\\text{ 單位} \\\\ &= \\sqrt{(-5)^{2}+(-2)^{2}}\\text{ 單位} \\\\ &= \\sqrt{29}\\text{ 單位} \\end{aligned}$$"
            )
            _pfx, _sparts = split_parts(stem_txt)
        if qid == "remedial_remedial_24_01":
            ans_txt = "(a) $AB, DE$\n(b) $BC$\n(c) $AE$\n(d) $CD$"
        if qid == "remedial_remedial_26_01":
            tbl_26_01 = _register_native_table(
                [["直線", "$L_1$", "$L_2$", "$L_3$", "$L_4$", "$L_5$", "$L_6$"],
                 ["斜率", "$2$", "$3$", r"$\frac{1}{3}$", r"$-\frac{1}{2}$", r"$-\frac{1}{3}$", r"$-\frac{1}{2}$"]],
                header_rows=1, header_cols=1,
            )
            stem_txt = f"下表所示為六條直線的斜率：\n{tbl_26_01}\n判斷以下各項是否正確：\n(a) $L_1 \\perp L_4$\n(b) $L_2 \\perp L_5$\n(c) $L_3 \\perp L_6$"
            ans_txt = "(a) 正確\n(b) 正確\n(c) 不正確"
            sol_txt = "(a) $m_1 \\times m_4 = 2 \\times (-\\frac{1}{2}) = -1$，故 $L_1 \\perp L_4$（正確）。\n(b) $m_2 \\times m_5 = 3 \\times (-\\frac{1}{3}) = -1$，故 $L_2 \\perp L_5$（正確）。\n(c) $m_3 \\times m_6 = \\frac{1}{3} \\times (-\\frac{1}{2}) = -\\frac{1}{6} \\ne -1$，故不正確。"
        if qid == "remedial_remedial_14_01":
            tbl_14_a_st = _register_native_table([["$x$", "$-3$", "$0$", "$3$"], ["$y$", "", "", ""]], header_rows=1, header_cols=1)
            tbl_14_b_st = _register_native_table([["$x$", "$-4$", "$-1$", "$2$"], ["$y$", "", "", ""]], header_rows=1, header_cols=1)
            tbl_14_a_ans = _register_native_table([["$x$", "$-3$", "$0$", "$3$"], ["$y$", "$1$", "$4$", "$7$"]], header_rows=1, header_cols=1)
            tbl_14_b_ans = _register_native_table([["$x$", "$-4$", "$-1$", "$2$"], ["$y$", "$14$", "$8$", "$2$"]], header_rows=1, header_cols=1)
            stem_txt = f"在下列各題中，根據已知的方程，完成各表。\n(a) $y = x + 4$\n{tbl_14_a_st}\n(b) $2x + y = 6$（即 $y = 6 - 2x$）\n{tbl_14_b_st}"
            ans_txt = f"(a) {tbl_14_a_ans}\n(b) {tbl_14_b_ans}"
            sol_txt = ""
            _pfx, _sparts = split_parts(stem_txt)
        if qid == "lesson_ws_lesson_ws_10_06":
            tbl_5g = _register_native_table(
                [["$n$", "$0$", "$4$", "$8$", "$12$"], ["$P$ (%)", "$20$", "$52$", "$76$", "$82$"]],
                header_rows=1, header_cols=1,
            )
            stem_txt = re.sub(
                r"(已知\s*P\s*是\s*n\s*的函數。)",
                lambda m: m.group(1) + "\n" + tbl_5g,
                stem_txt,
                count=1,
            )
            _pfx, _sparts = split_parts(stem_txt)
        if qid == "remedial_remedial_29_04":
            stem_txt = "寫出下列各複數的實部和虛部。\n(a) $2 + 7i$\n(b) $\\frac{1}{5} - 3i$\n(c) $-6 - \\sqrt{2}i$\n(d) $2i$\n(e) $-10$\n(f) $0$"
            ans_txt = "(a) 實部 $= 2$，虛部 $= 7$\n(b) 實部 $= \\frac{1}{5}$，虛部 $= -3$\n(c) 實部 $= -6$，虛部 $= -\\sqrt{2}$\n(d) 實部 $= 0$，虛部 $= 2$\n(e) 實部 $= -10$，虛部 $= 0$\n(f) 實部 $= 0$，虛部 $= 0$"
            sol_txt = ""
        if qid == "lesson_ws_lesson_ws_06_04":
            stem_txt = "下列各圖為 $y = ax^{2} + bx + c$ 的圖像（圖 1–4），其中 $a \\neq 0$。\n(a) 寫出各圖像的 $x$ 截距的數目。\n(b) 由此，判斷各圖像對應的 $\\Delta > 0$、$\\Delta = 0$ 還是 $\\Delta < 0$。"
        if qid == "basic_enhanced_basic_enhanced_17_01":
            stem_txt = "在下列各題中，寫出直線 $L_{1}$ 與直線 $L_{2}$ 的交點坐標。\n(a) 見圖 (a)\n(b) 見圖 (b)\n(c) 見圖 (c)\n(d) 見圖 (d)"
            _pfx, _sparts = split_parts(stem_txt)
        if qid == "remedial_remedial_28_08":
            stem_txt = "在下列各圖中，求 $AP : PB$。(7 – 8)"
        if qid == "remedial_remedial_31_16":
            stem_txt = "化簡下列各數式，並以 $a + bi$ 的形式表示答案。(13 – 16)\n$(2 - 3i)(2 + 3i)$"
            ans_txt = "$13$"
            sol_txt = r"$$\begin{aligned} (2-3i)(2+3i) &= 2^{2}-(3i)^{2} \\ &= 4-9i^{2} = 4-9(-1) = 13 \end{aligned}$$"
        if qid == "remedial_remedial_32_05":
            stem_txt = "解下列各二次方程。(5 – 10)\n$x^{2} - 3x = 0$"
            ans_txt = "$x = 0$ 或 $x = 3$"
            sol_txt = r"$$\begin{aligned} x^{2}-3x &= 0 \\ x(x-3) &= 0 \\ x = 0 \text{ 或 } x &= 3 \end{aligned}$$"
        if qid == "remedial_remedial_35_01":
            stem_txt = "求下列各二次方程的判別式的值，並由此判別該方程的根的性質。(1 – 8)\n$x^{2} + 4x - 9 = 0$"
            ans_txt = "$\\Delta = 52$；兩個不相等實根"
            sol_txt = r"$$\begin{aligned} \Delta &= 4^{2}-4(1)(-9) \\ &= 52 > 0 \end{aligned}$$" + "\n∴ 方程有兩個不相等實根。"
        if qid == "remedial_remedial_41_01":
            stem_txt = "在下列各題中，完成長除法計算，並寫出商式和餘式。\n(a) $(2x^{2} + 3x + 1) \\div x$\n(b) $(3x^{2} - 2x + 3) \\div x$"
            ans_txt = "(a) 商式 $= 2x + 3$，餘式 $= 1$\n(b) 商式 $= 3x - 2$，餘式 $= 3$"
            sol_txt = "(a) $(2x^{2} + 3x + 1) \\div x$ 得商式 $= 2x + 3$，餘式 $= 1$。\n(b) $(3x^{2} - 2x + 3) \\div x$ 得商式 $= 3x - 2$，餘式 $= 3$。"
            _pfx, _sparts = split_parts(stem_txt)
        if qid == "remedial_remedial_43_02":
            stem_txt = "在下列各題中，求單項式的 H.C.F. 和 L.C.M.。(1 – 6)\n$5ab$ 和 $2a^{2}b^{2}$"
        if qid == "remedial_remedial_44_07":
            stem_txt = "根據餘式定理求下列各題中的餘數。(2 – 7)\n$(x^{3} + 2x^{2} - 3x - 9) \\div (2 + x)$"
            ans_txt = "$-3$"
            sol_txt = "設 $f(x) = x^{3} + 2x^{2} - 3x - 9$。\n根據餘式定理，\n餘數 $= f(-2) = (-2)^{3} + 2(-2)^{2} - 3(-2) - 9 = -8 + 8 + 6 - 9 = -3$。"
        if qid == "remedial_remedial_45_01":
            ans_txt = "(a) 是\n(b) 不是"
        if qid == "remedial_remedial_46_14":
            stem_txt = "化簡下列各數式。(11 – 14)\n$\\frac{2b^{2}-5b^{3}}{ab+a} \\div \\frac{4-25b^{2}}{a^{3}b+a^{3}b^{2}}$"
            ans_txt = "$\\frac{a^{2}b^{3}}{2+5b}$"
            sol_txt = r"$$\begin{aligned} \frac{2b^{2}-5b^{3}}{ab+a} \div \frac{4-25b^{2}}{a^{3}b+a^{3}b^{2}} &= \frac{b^{2}(2-5b)}{a(b+1)} \times \frac{a^{3}b(1+b)}{(2+5b)(2-5b)} \\ &= \frac{a^{2}b^{3}}{2+5b} \end{aligned}$$"
        if qid == "remedial_remedial_47_02":
            ans_txt = "(a) $0.966$\n(b) $1.73$"
            sol_txt = "(a) $L$ 的斜率 $= \\tan 44^\\circ = 0.966$（準確至三位有效數字）。\n(b) $L$ 的斜率 $= \\tan 60^\\circ = 1.73$（準確至三位有效數字）。"
        if qid == "remedial_remedial_47_03":
            stem_txt = "給定直線 $L$ 的斜率，求 $L$ 的傾角 $\\theta$，準確至二位小數。\n(a) 斜率 $= 1.3$\n(b) 斜率 $= 2.7$"
            ans_txt = "(a) $52.43^\\circ$\n(b) $69.68^\\circ$"
            sol_txt = (
                "(a) ∵ $L$ 的斜率 $= \\tan\\theta$，∴ $1.3 = \\tan\\theta$，$\\theta = 52.43^\\circ$（準確至二位小數）。\n"
                "(b) ∵ $L$ 的斜率 $= \\tan\\theta$，∴ $2.7 = \\tan\\theta$，$\\theta = 69.68^\\circ$（準確至二位小數）。"
            )
            _pfx, _sparts = split_parts(stem_txt)
        if qid == "remedial_remedial_47_04":
            stem_txt = "在下列各題中，求通過給定兩點的直線的斜率和傾角 $\\theta$。(如有需要，取答案準確至三位有效數字。)\n(a) 見圖 (a)\n(b) 見圖 (b)"
            ans_txt = "(a) 斜率 $= \\frac{3}{2}$，傾角 $\\theta = 56.3^\\circ$\n(b) 斜率 $= 1$，傾角 $\\theta = 45^\\circ$"
            sol_txt = (
                "(a) $AB$ 的斜率 $= \\frac{(-4)-5}{(-4)-2} = \\frac{-9}{-6} = \\frac{3}{2}$。∵ $AB$ 的斜率 $= \\tan\\theta$，∴ $\\frac{3}{2} = \\tan\\theta$，$\\theta = 56.3^\\circ$（準確至三位有效數字）。\n"
                "(b) $PQ$ 的斜率 $= \\frac{2-(-6)}{6-(-2)} = \\frac{8}{8} = 1$。∵ $PQ$ 的斜率 $= \\tan\\theta$，∴ $1 = \\tan\\theta$，$\\theta = 45^\\circ$。"
            )
            _pfx, _sparts = split_parts(stem_txt)
        if qid == "remedial_remedial_41_10":
            sol_txt = re.sub(r"\\+\s*\$", "$", sol_txt)
            sol_txt = re.sub(r"\$([^$\n]+?)\s*\\+\s*\$", lambda mm: f"$$\\begin{{aligned}} {mm.group(1).strip()} \\end{{aligned}}$$", sol_txt)
        # RemedialWS 33 Linear Inequalities (p.37-38, Q1-Q18): cleanly fix 2-col floating-box solutions & bleeding
        _REM21 = {
            "remedial_remedial_21_01": ("解下列各不等式，並在數線上表示其解。(1 – 6)\n$x - 5 > 8$", "$x > 13$", r"$$\begin{aligned} x - 5 > 8 \\ x > 8 + 5 \\ x > 13 \end{aligned}$$"),
            "remedial_remedial_21_02": ("解下列各不等式，並在數線上表示其解。(1 – 6)\n$x + 2 < -3$", "$x < -5$", r"$$\begin{aligned} x + 2 < -3 \\ x < -3 - 2 \\ x < -5 \end{aligned}$$"),
            "remedial_remedial_21_03": ("解下列各不等式，並在數線上表示其解。(1 – 6)\n$8x \\le 16$", "$x \\le 2$", r"$$\begin{aligned} 8x \le 16 \\ \frac{8x}{8} \le \frac{16}{8} \\ x \le 2 \end{aligned}$$"),
            "remedial_remedial_21_04": ("解下列各不等式，並在數線上表示其解。(1 – 6)\n$\\frac{x}{4} \\ge 3$", "$x \\ge 12$", r"$$\begin{aligned} \frac{x}{4} \ge 3 \\ \frac{x}{4} \times 4 \ge 3 \times 4 \\ x \ge 12 \end{aligned}$$"),
            "remedial_remedial_21_05": ("解下列各不等式，並在數線上表示其解。(1 – 6)\n$-12x \\le 36$", "$x \\ge -3$", r"$$\begin{aligned} -12x \le 36 \\ \frac{-12x}{-12} \ge \frac{36}{-12} \\ x \ge -3 \end{aligned}$$"),
            "remedial_remedial_21_06": ("解下列各不等式，並在數線上表示其解。(1 – 6)\n$\\frac{-4x}{5} \\ge 20$", "$x \\le -25$", r"$$\begin{aligned} \frac{-4x}{5} \ge 20 \\ -4x \ge 100 \\ x \le -25 \end{aligned}$$"),
            "remedial_remedial_21_07": ("解下列各不等式，並在數線上表示其解。(7 – 12)\n$3x + 1 \\ge -11$", "$x \\ge -4$", r"$$\begin{aligned} 3x + 1 \ge -11 \\ 3x \ge -12 \\ x \ge -4 \end{aligned}$$"),
            "remedial_remedial_21_08": ("解下列各不等式，並在數線上表示其解。(7 – 12)\n$5x - 2 \\ge -17$", "$x \\ge -3$", r"$$\begin{aligned} 5x - 2 \ge -17 \\ 5x \ge -15 \\ x \ge -3 \end{aligned}$$"),
            "remedial_remedial_21_09": ("解下列各不等式，並在數線上表示其解。(7 – 12)\n$19 - 2x < 13$", "$x > 3$", r"$$\begin{aligned} 19 - 2x < 13 \\ -2x < -6 \\ x > 3 \end{aligned}$$"),
            "remedial_remedial_21_10": ("解下列各不等式，並在數線上表示其解。(7 – 12)\n$\\frac{x}{2} - 3 < -7$", "$x < -8$", r"$$\begin{aligned} \frac{x}{2} - 3 < -7 \\ \frac{x}{2} < -4 \\ x < -8 \end{aligned}$$"),
            "remedial_remedial_21_11": ("解下列各不等式，並在數線上表示其解。(7 – 12)\n$\\frac{3-x}{2} \\le 4$", "$x \\ge -5$", r"$$\begin{aligned} \frac{3-x}{2} \le 4 \\ 3 - x \le 8 \\ -x \le 5 \\ x \ge -5 \end{aligned}$$"),
            "remedial_remedial_21_12": ("解下列各不等式，並在數線上表示其解。(7 – 12)\n$-2 > \\frac{3x-5}{7}$", "$x < -3$", r"$$\begin{aligned} -2 > \frac{3x-5}{7} \\ -14 > 3x - 5 \\ -9 > 3x \\ x < -3 \end{aligned}$$"),
            "remedial_remedial_21_13": ("解下列各不等式，並在數線上表示其解。(13 – 18)\n$8x < 4 - 2x$", "$x < \\frac{2}{5}$", r"$$\begin{aligned} 8x < 4 - 2x \\ 10x < 4 \\ x < \frac{2}{5} \end{aligned}$$"),
            "remedial_remedial_21_14": ("解下列各不等式，並在數線上表示其解。(13 – 18)\n$9x + 2 \\le 3x - 10$", "$x \\le -2$", r"$$\begin{aligned} 9x + 2 \le 3x - 10 \\ 6x \le -12 \\ x \le -2 \end{aligned}$$"),
            "remedial_remedial_21_15": ("解下列各不等式，並在數線上表示其解。(13 – 18)\n$6x - 5 > -3x + 13$", "$x > 2$", r"$$\begin{aligned} 6x - 5 > -3x + 13 \\ 9x > 18 \\ x > 2 \end{aligned}$$"),
            "remedial_remedial_21_16": ("解下列各不等式，並在數線上表示其解。(13 – 18)\n$-5x - 15 \\ge 3x + 9$", "$x \\le -3$", r"$$\begin{aligned} -5x - 15 \ge 3x + 9 \\ -8x \ge 24 \\ x \le -3 \end{aligned}$$"),
            "remedial_remedial_21_17": ("解下列各不等式，並在數線上表示其解。(13 – 18)\n$3(x - 8) \\ge 5x$", "$x \\le -12$", r"$$\begin{aligned} 3(x - 8) \ge 5x \\ 3x - 24 \ge 5x \\ -2x \ge 24 \\ x \le -12 \end{aligned}$$"),
            "remedial_remedial_21_18": ("解下列各不等式，並在數線上表示其解。(13 – 18)\n$-x > -3(4 - x)$", "$x < 3$", r"$$\begin{aligned} -x > -3(4 - x) \\ -x > -12 + 3x \\ -4x > -12 \\ x < 3 \end{aligned}$$"),
        }
        if qid in _REM21:
            stem_txt, ans_txt, sol_txt = _REM21[qid]
            _pfx, _sparts = split_parts(stem_txt)
        if qid == "qb_qb_13_68":
            # Replace 3 stray WMF formula screenshots (image1248/1250/1252_wmf) with exact LaTeX verified from qb p.1223
            sol_figs = []
            ans_figs = []
            ans_txt = "(a) $k = -12$\n(b) $P(-6, 0)$，$Q(1, 0)$\n(c) $x = -\\frac{5}{2}$\n(d) $\\left(-\\frac{5}{2}, -\\frac{49}{2}\\right)$"
            sol_txt = (
                "(a) ∵ $y$ 截距 $= -12$，∴ $k = -12$。\n"
                "(b) 從 (a) 可得，$y = 2x^{2} + 10x - 12$。當 $y = 0$ 時，$2x^{2} + 10x - 12 = 0$，$x^{2} + 5x - 6 = 0$，$(x - 1)(x + 6) = 0$，$x = 1$ 或 $x = -6$。∴ $P$ 和 $Q$ 的坐標分別是 $(-6, 0)$ 和 $(1, 0)$。\n"
                "(c) ∵ $PQ$ 的中點的坐標 $= \\left(\\frac{-6+1}{2}, \\frac{0+0}{2}\\right) = \\left(-\\frac{5}{2}, 0\\right)$，∴ 該圖像的對稱軸是 $x = -\\frac{5}{2}$。\n"
                "(d) 當 $x = -\\frac{5}{2}$ 時，$y = 2\\left(-\\frac{5}{2}\\right)^{2} + 10\\left(-\\frac{5}{2}\\right) - 12 = -\\frac{49}{2}$。∴ 頂點的坐標是 $\\left(-\\frac{5}{2}, -\\frac{49}{2}\\right)$。"
            )
        if qid == "add_rev_add_rev_03_18":
            # Drop stray Q19 diagram (image46) anchored at end of Q18(b)
            figs = [f for f in figs if "image46" not in f.get("file", "")]
        if qid == "qb_qb_13_104":
            ans_txt = ans_txt.replace("$$560", r"\$560").replace("$$", "")
            sol_txt = sol_txt.replace("$$560", r"\$560")
        if qid == "qb_qb_13_103":
            stem_txt = re.sub(
                r"一間蛋糕麫包店[^\n]+",
                lambda _: r"一間蛋糕麫包店每天製作並售出 $x$ 個蛋糕，其中 $0 \le x \le 1800$。每天的總成本 \$C 可表示成 $C = 3000 + 5x$。每個蛋糕的售價為 \$S，其中 $S = 20 - \frac{x}{100}$。設每天的盈利為 \$P。",
                stem_txt,
            )
        if qid == "cont_assess_cont_assess_12_05":
            tbl_12_05 = _register_native_table(
                [["$N$", "$42$", "$40$", "$37$", "$32$", "$28$"], ["$t$", "$0$", "$3$", "$6$", "$9$", "$12$"]],
                header_rows=1, header_cols=1,
            )
            stem_txt = re.sub(
                r"N\s*\|\s*42[^\n]*\n\s*t\s*\|\s*0[^\n]*",
                lambda _: tbl_12_05,
                stem_txt,
            )
        if qid == "cont_assess_cont_assess_04_04" and sol_figs:
            # The y=x^2+x+1 graph belongs to part (b) (drawing), both in answer and analysis.
            ans_fig_by_part["b"] = sol_figs[0]
            sol_figs = {"b": sol_figs}
        if qid in ("qb_qb_04_20", "lesson_ws_lesson_ws_04_03", "lesson_ws_lesson_ws_04_04") and sol_figs:
            # Pure drawing part (a): attach finished graph directly into answer as well as analysis.
            ans_fig_by_part["a"] = sol_figs[0]
        if qid == "qb_qb_19_16":
            sol_txt = "商式 $2x^{2}+2x+2$，餘式 $3$"
        if qid == "cross_mcq_cross_mcq_01_01":
            sol_txt = re.sub(
                r"設原來的成本為.*?(?=我們可得)",
                lambda _: "設原來的成本為 $P$ 及 $r=\\frac{x}{100}$。新的成本是 $(1+r)P$，標價是 $1.8P$ 及售價是 $1.8P(1-r)$。\n",
                sol_txt,
                count=1,
                flags=re.S,
            )
        if qid == "qb_qb_19_01":
            ans_figs = []
        if qid == "add_rev_add_rev_01_55":
            ans_txt = "(a)\n(b) $9$"
            sol_txt = re.sub(r"\$\$([\s\S]*?)\$\$", lambda mm: "$$" + re.sub(r"\s*\n\s*", " ", mm.group(1)).strip() + "$$", sol_txt)
            sol_txt = re.sub(r"\$\$\s*\\begin\{aligned\}\s*\(b\)", r"(b) $$\\begin{aligned}", sol_txt)
            if not re.search(r"(?m)^\(a\)", sol_txt):
                sol_txt = "(a) 見圖。\n" + (sol_txt if sol_txt.lstrip().startswith("(b)") else "(b) " + sol_txt)
    if sol_txt and (re.fullmatch(r"[\s\\$]+", sol_txt) or re.fullmatch(r"[\s\(\)a-z]+", sol_txt)):
        sol_txt = ""
    if (
        qtype == "short_answer"
        and not ans_figs
        and not ans_fig_by_part
        and (not ov or qid in _DEFERRED_OV)
        and not (not _sparts and ("[[NATIVETBL:" in stem_txt or "[[NATIVETBL:" in ans_txt))
    ):
        stem_txt, ans_txt, sol_txt = _flatten_roman_in_item(stem_txt, ans_txt, sol_txt)
        _pfx, _sparts = split_parts(stem_txt)
        if ov and qid in _DEFERRED_OV:
            if source_labels and (source_labels != _nested_display or len(_sparts) != len(source_labels)):
                raise ValueError(f"{qid}: unexpected nested labels {_nested_display!r}")
            ans_txt = _apply_answer_override(qid, ans_txt, ov, _sparts)
    if qtype == "short_answer" and not ans_txt and not ans_figs and not ans_fig_by_part:
        flags.append("NO_SOURCE_ANSWER")
        stats["empty_ans"] += 1
    # Only flag VECTOR_DRAWING_CHECK when stem explicitly refers to an attached figure AND has no figure/option figure yet
    strict_cue_re = re.compile(
        r"(?:如圖|圖中|下圖|附圖|圖所示|右圖|左圖|下列各圖|上圖|見圖|in the figure|as shown|the figure shows|diagram below)",
        re.I,
    )
    if strict_cue_re.search(stem_txt) and not figs and not (opt_figs and any(opt_figs)):
        flags.append("VECTOR_DRAWING_CHECK")
        stats["vector_check"] += 1
    # Only flag FORMULA_CHECK if a broken formula artifact actually survived into final cleaned text!
    final_joined = stem_txt + "\n" + ans_txt + "\n" + sol_txt
    if re.search(r"\[formula\]|_FENCE:|\[\[(?:CHECK|EQ_CHECK)|__EMB_\d+__", final_joined):
        flags.append("FORMULA_CHECK")
        stats["formula_check"] += 1

    orig_qn = raw_item.get("orig_qnum") or q_seq
    has_pdf = bool(page_idx)
    if has_pdf:
        def _loc(key, probe, same_span=0, oid=None):
            if not key:
                return None
            e = page_idx["by_key"].get(key)
            start = int(e["start_page"]) if e else 1
            mn = max(ctx.min_page.get(key, start), start)
            pg = locate_page_mono(page_idx, key, orig_qn, probe, min_page=mn, max_span=same_span, fallback=mn, orig_id=oid)
            if pg and pg >= mn:
                ctx.min_page[key] = pg
            return pg

        q_page = _loc(q_key, stem_txt, oid=raw_item.get("orig_id"))
        if a_key and a_key == q_key:
            a_page = _loc(a_key, ans_txt or stem_txt, same_span=2, oid=raw_item.get("orig_id"))
        else:
            a_page = _loc(a_key, ans_txt or stem_txt, oid=raw_item.get("orig_id"))
        if sol_key and sol_key == q_key:
            sol_page = _loc(sol_key, sol_txt or ans_txt or stem_txt, same_span=2, oid=raw_item.get("orig_id"))
        elif sol_key:
            sol_page = _loc(sol_key, sol_txt or ans_txt or stem_txt, oid=raw_item.get("orig_id"))
        else:
            sol_page = None
        if a_key and sol_key and a_key == sol_key and sol_page:
            a_page = sol_page
    else:
        q_page, a_page, sol_page = 1, None, None

    # Align multi-part analysis so (b)/(c) NEVER get swallowed into sq1 when leading `(a)` was omitted!
    analysis_arg = sol_txt if sol_txt else None
    if qtype == "short_answer" and _sparts and sol_txt:
        _slbls = [l for l, _ in _sparts]
        _s_clean = sol_txt.strip()
        # Strip bogus leading `(b) ` when followed by `(a)` or a second `(b)` (Remedial TE interleaved artifact)
        _s_clean = re.sub(r"^\(b\)\s+(?=\(a\))", "", _s_clean)
        if re.match(r"^\(b\)\s+", _s_clean) and re.search(r"\n\s*\(b\)(?:\s|$)", _s_clean):
            _s_clean = "(a) " + re.sub(r"^\(b\)\s+", "", _s_clean, count=1)
        elif re.match(r"^\([bc]\)\s+", _s_clean) and not re.search(r"(?m)^\s*\(a\)(?:\s|$)", _s_clean):
            # Only `(b)` (or `(c)`) analysis present (e.g. qb_10_21, remedial_12_01..04)
            _m_only = re.match(r"^\(([bc])\)\s*([\s\S]*)$", _s_clean)
            if _m_only:
                _lbl_only = _m_only.group(1)
                _body_only = _m_only.group(2).strip()
                if _lbl_only in _slbls:
                    # Check if _body_only itself starts with working for (a) and has no other labels -> belongs to (a) or (_lbl_only)
                    if mod_key == "remedial":
                        analysis_arg = {"a": _body_only}
                    else:
                        analysis_arg = {_lbl_only: _body_only}
        if isinstance(analysis_arg, str):
            # If 2-part stem `(a)/(b)` and analysis has `(c)` without `(b)`, normalize `(c)` -> `(b)`
            if _slbls == ["a", "b"] and re.search(r"(?m)^\s*\(c\)(?:\s|$)", _s_clean) and not re.search(r"(?m)^\s*\(b\)(?:\s|$)", _s_clean):
                _s_clean = re.sub(r"(?m)^(\s*)\(c\)(?=\s|$)", r"\1(b)", _s_clean)
            # If analysis has `(b)` on its own line but omitted leading `(a)`, prepend `(a) ` so split_parts splits cleanly!
            if not re.search(r"(?m)^\s*\(a\)(?:\s|$)", _s_clean) and re.search(r"(?m)^\s*\(b\)(?:\s|$)", _s_clean):
                _s_clean = "(a) " + _s_clean
            # Check if split_parts now matches _slbls cleanly; if flattened >2 parts (e.g. qb_12_18/17_51/23_88), map segments into dict!
            _, _sol_p = split_parts(_s_clean)
            if _sol_p and [l for l, _ in _sol_p] == _slbls:
                analysis_arg = _s_clean
            elif re.search(r"(?m)^\s*\([b-f]\)(?:\s|$)", _s_clean):
                # Split by every line-start `(a)..(f)` into explicit dict so NO subpart label leaks into sq1!
                _ms = list(re.finditer(r"(?m)^\s*\(([a-f])\)(?:\s+|$)", _s_clean))
                _sdict = {}
                if _ms and _ms[0].start() > 0:
                    _pre = _s_clean[:_ms[0].start()].strip()
                    if _pre:
                        _sdict["a"] = _pre
                for _mi, _mm in enumerate(_ms):
                    _ml = _mm.group(1)
                    _mend = _ms[_mi + 1].start() if _mi + 1 < len(_ms) else len(_s_clean)
                    _mbody = _s_clean[_mm.end():_mend].strip()
                    if _mbody:
                        _target = _ml if _ml in _slbls else _slbls[-1]
                        _sdict[_target] = (_sdict.get(_target, "") + "\n" + _mbody).strip()
                if _sdict:
                    analysis_arg = _sdict
            else:
                analysis_arg = _s_clean

    # Ensure image-only answer parts stay aligned through cb.add() split_parts, then strip sentinel block
    if qtype == "short_answer" and _sparts and ans_fig_by_part:
        _a_map_tmp = {}
        for _m_ap in re.finditer(r"(?m)^\s*\(([a-f])\)[ \t]*(.*)$", ans_txt or ""):
            _a_map_tmp[_m_ap.group(1)] = _m_ap.group(2).strip()
        if any(lbl in ans_fig_by_part and not _a_map_tmp.get(lbl) for lbl, _ in _sparts):
            _rebuilt_a = []
            for lbl, _ in _sparts:
                _v = _a_map_tmp.get(lbl, "")
                if not _v and lbl in ans_fig_by_part:
                    _v = "[[IMGONLY]]"
                _rebuilt_a.append(f"({lbl}) {_v}".rstrip())
            ans_txt = "\n".join(_rebuilt_a)

    cb.add(
        section_key=sec_key,
        node_name=node_name,
        qnum=q_seq,
        page=q_page or 1,
        level=1,
        qtype=qtype,
        stem=stem_txt,
        answer=ans_txt,
        options=opt_list,
        correct=correct,
        figure=figs if figs else None,
        option_figures=opt_figs if (opt_figs and any(opt_figs)) else None,
        title_num=f"#{q_seq:02d}",
        flags=sorted(set(flags)),
        answer_page=a_page,
        analysis=analysis_arg,
        analysis_figure=sol_figs if sol_figs else None,
        answer_figure=(
            [ans_fig_by_part.get(lbl) for lbl, _ in _sparts]
            if (ans_fig_by_part and _sparts)
            else (ans_figs if ans_figs else None)
        ),
    )
    it = cb.items[-1]
    if it["id"] != qid:
        raise ValueError(f"item id {it['id']} differs from expected {qid}")
    # Strip [[IMGONLY]] placeholder blocks from image-only drawing answers
    for _sq in it["exercise"].get("item_list") or []:
        if isinstance(_sq.get("answer"), list):
            _sq["answer"] = [
                b for b in _sq["answer"]
                if not (
                    isinstance(b, dict)
                    and b.get("_type") == "block"
                    and "".join(c.get("text", "") for c in (b.get("children") or []) if c.get("_type") == "span").strip() == "[[IMGONLY]]"
                )
            ]
    _materialize_item_tables(it, qid)

    # Class 3A: Move 1-to-1 per-subpart stem images from `content` into each `sq[i].text`
    _il = it["exercise"].get("item_list") or []
    _c_blks = it.get("content") or []
    _c_img_blks = [b for b in _c_blks if isinstance(b, dict) and any(c.get("_type") == "image" for c in (b.get("children") or []))]
    _c_non_img_blks = [b for b in _c_blks if b not in _c_img_blks]
    _c_plain = " ".join(c.get("text", "") for b in _c_non_img_blks if isinstance(b, dict) for c in (b.get("children") or []) if c.get("_type") == "span")
    _sq_has_imgs = any(
        isinstance(b, dict) and any(c.get("_type") == "image" for c in (b.get("children") or []))
        for _sq in _il for b in (_sq.get("text") or [])
    )
    if (
        len(_il) >= 2
        and len(_c_img_blks) == len(_il)
        and not _sq_has_imgs
        and not re.search(r"圖\s*[12]|圖\s*1–4|同一圖", _c_plain)
    ):
        it["content"] = _c_non_img_blks
        for _i_sq, (_sq, _ib) in enumerate(zip(_il, _c_img_blks)):
            _sq.setdefault("text", []).append(_ib)
            # Clean redundant `見圖 (a)` placeholder now that the figure lives directly inside this sub-question
            for _tb in _sq.get("text") or []:
                if isinstance(_tb, dict):
                    for _ch in _tb.get("children") or []:
                        if _ch.get("_type") == "span" and "見圖" in (_ch.get("text") or ""):
                            _ch["text"] = re.sub(r"\s*見圖\s*\([a-f]\)", "", _ch["text"]).strip()
            for _pf in ("plain_text", "search_text"):
                if _sq.get(_pf) and "見圖" in _sq[_pf]:
                    _sq[_pf] = re.sub(r"\s*見圖\s*\([a-f]\)", "", _sq[_pf]).strip()
    elif BOOK_ID == "4A_TR_CN" and qid == "qb_qb_13_117" and len(_c_img_blks) == 2 and len(_il) >= 3:
        it["content"] = _c_non_img_blks
        _il[0].setdefault("text", []).append(_c_img_blks[0])
        _il[2].setdefault("text", []).append(_c_img_blks[1])
    elif BOOK_ID == "4A_TR_CN" and qid == "add_rev_add_rev_01_29" and len(_c_img_blks) == 2 and len(_il) >= 2:
        it["content"] = _c_non_img_blks
        _il[0].setdefault("text", []).append(_c_img_blks[0])
        _il[1].setdefault("text", []).append(_c_img_blks[1])

    # Class 3B: Split stacked `sq[0].analysis` images (lesson_ws_10_05, qb_14_09), and mirror cropped drawing answers into analysis when analysis has no image
    if BOOK_ID == "4A_TR_CN" and qid in ("lesson_ws_lesson_ws_10_05", "qb_qb_14_09") and len(_il) == 2:
        _a0 = _il[0].get("analysis") or []
        _a0_imgs = [b for b in _a0 if isinstance(b, dict) and any(c.get("_type") == "image" for c in (b.get("children") or []))]
        if len(_a0_imgs) == 2:
            _il[0]["analysis"] = [b for b in _a0 if b not in _a0_imgs] + [_a0_imgs[0]]
            _il[1].setdefault("analysis", []).append(_a0_imgs[1])
    if BOOK_ID == "4A_TR_CN" and qid in (
        "add_rev_add_rev_01_20", "add_rev_add_rev_01_21", "add_rev_add_rev_01_50",
        "add_rev_add_rev_01_51", "add_rev_add_rev_01_54", "add_rev_add_rev_01_55",
        "lesson_ws_lesson_ws_10_04", "qb_qb_12_21", "basic_enhanced_basic_enhanced_12_07",
    ):
        for _sq in _il:
            _ans_imgs_b = [b for b in (_sq.get("answer") or []) if isinstance(b, dict) and any(c.get("_type") == "image" for c in (b.get("children") or []))]
            _ana_imgs_b = [b for b in (_sq.get("analysis") or []) if isinstance(b, dict) and any(c.get("_type") == "image" for c in (b.get("children") or []))]
            if _ans_imgs_b and not _ana_imgs_b:
                _sq.setdefault("analysis", []).extend(_ans_imgs_b)
    # Restore ORIGINAL nested numbering "(a)(i)" in displayed stems: the builder
    # split on flat (a)(b)(c)... labels, so rewrite each sq's leading label back.
    if _nested_display:
        for _idx, _sq in enumerate(it["exercise"].get("item_list", [])):
            if _idx >= len(_nested_display):
                break
            _orig = _nested_display[_idx]
            if "(" not in _orig and not source_labels:
                continue
            _flat = chr(ord("a") + _idx)
            # "b(i)" -> "(b)(i)" (source numbering), not "(b(i))"
            _m_disp = re.fullmatch(r"([a-z])\(([^)]+)\)", _orig)
            _disp = f"({_m_disp.group(1)})({_m_disp.group(2)})" if _m_disp else f"({_orig})"
            for _blk in _sq.get("text") or []:
                _done = False
                for _ch in _blk.get("children", []):
                    if _ch.get("_type") == "span" and _ch.get("text", "").strip():
                        _ch["text"] = re.sub(rf"^(\s*)\({_flat}\)[ \t]*", rf"\1{_disp} ", _ch["text"], count=1)
                        _done = True
                        break
                if _done:
                    break
            for _k in ("plain_text", "search_text"):
                if _sq.get(_k):
                    _sq[_k] = re.sub(rf"^(\s*)\({_flat}\)[ \t]*", rf"\1{_disp} ", _sq[_k], count=1)
    if BOOK_ID == "4A_TR_CN":
        merge_wrapped_prose_blocks(it)
    apply_reviewed_parts(it, ov)
    it["exercise"]["title"] = f"{cb.ch_title} · {leaf_title} #{q_seq:02d}"
    for sq in it["exercise"].get("item_list", []):
        sq["relationTags"] = [
            {
                "subject": {"id": 9, "name": "必修数学"},
                "chapter": [
                    {"name": BOOK_NAME},
                    {"name": cb.ch_title},
                    {"name": leaf_title},
                ],
                "subject_tag": [{"node_id": 0, "node_name": f"{q_seq:02d}"}],
            }
        ]
        stats["subqs"] += 1
    m = it["_meta"]
    exc_meta = _figure_exception(qid, q_key)
    if exc_meta:
        m["figure_not_required"] = exc_meta
    if crop_meta:
        m["figure_crop"] = crop_meta
    if ov:
        m["answer_override"] = ov.get("source", "")
    if BOOK_ID == "4A_TR_CN" and qid in ("qb_qb_12_21", "qb_qb_23_86", "lesson_ws_lesson_ws_12_02", "remedial_remedial_29_02"):
        m["allow_unsplit_subparts"] = True
    # Single-question fill-in-the-blank tables whose rows are labeled `(a)/(b)/(c)...` are intentionally 1 item
    if len(it["exercise"].get("item_list") or []) == 1:
        _all_stem_blks = list(it.get("content") or []) + list(it["exercise"]["item_list"][0].get("text") or [])
        if any(isinstance(b, dict) and b.get("_type") == "table" for b in _all_stem_blks):
            _non_tbl_txt = "\n".join(
                "".join(c.get("text", "") for c in b.get("children", []) if c.get("_type") == "span")
                for b in _all_stem_blks
                if isinstance(b, dict) and b.get("_type") == "block"
            )
            if not (re.search(r"(?:^|\n|\s)\(a\)", _non_tbl_txt) and re.search(r"(?:^|\n|\s)\(b\)", _non_tbl_txt)):
                m["allow_unsplit_subparts"] = True
    m["flags"] = [fl for fl in (m.get("flags") or []) if fl not in ("HAS_FIGURE", "SPECIAL_SYMBOL_CHECK", "MISSING_ANSWER")]
    m["chapter_name"] = cb.ch_title
    m["section_name"] = leaf_title
    m["chapter_path"] = f"{BOOK_NAME} > {cb.ch_title} > {leaf_title}"
    m["page_base"] = cb.page_base
    m["source_key"] = q_key
    if sol_key:
        m["solution_key"] = sol_key
    if a_key:
        m["answer_key"] = a_key
    if raw_item.get("orig_id"):
        m["orig_id"] = raw_item["orig_id"]
    if raw_item.get("try_token"):
        m["try_token"] = raw_item["try_token"]
    if has_pdf:
        m["total_pages"] = page_idx["total_pages"]
        m["analysis_page"] = sol_page
        for slot, key in (("question_doc", q_key), ("answer_doc", a_key), ("analysis_doc", sol_key)):
            e = page_idx["by_key"].get(key) if key else None
            if e:
                m[slot] = {
                    "label": os.path.basename(e.get("source_docx") or e["label"]),
                    "start_page": int(e["start_page"]),
                    "end_page": int(e["end_page"]),
                }
        a_e = page_idx["by_key"].get(a_key) if a_key else None
        if a_e:
            m["chapter_answer_pages"] = list(range(int(a_e["start_page"]), int(a_e["end_page"]) + 1))
    stats["items"] += 1
    stats[f"qtype_{qtype}"] += 1
    return it


def main():
    with open(MANIFEST_PATH, encoding="utf-8") as f:
        cfg = json.load(f)
    sources = cfg["sources"]
    SOURCE_MD5.update({s["key"]: s.get("md5") for s in sources})
    mod_order = cfg["meta"]["module_order"]
    mod_titles = cfg["meta"]["module_titles"]
    build_id = datetime.now().strftime("%Y%m%d_%H%M%S")

    by_pair = collections.defaultdict(dict)
    for s in sources:
        by_pair[(s["module"], s.get("pair_key", ""))][s["role"]] = s

    all_items = []
    chapter_tree = []
    chapter_datasets = []
    parse_errors = []
    stats = collections.Counter()
    first_page_base = None

    for mod_idx, mod_key in enumerate(mod_order, 1):
        mod_full_title = mod_titles[mod_key]
        mod_ws = os.path.join(WS_DIR, mod_key)
        mod_fig_dir = os.path.join(mod_ws, "figures")
        os.makedirs(mod_fig_dir, exist_ok=True)
        for _fn in os.listdir(mod_fig_dir):
            if os.path.splitext(_fn)[1].lower() in (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"):
                os.remove(os.path.join(mod_fig_dir, _fn))
        mod_page_base = f"/workspaces/{BOOK_ID}/{mod_key}/pages_3x"
        if first_page_base is None:
            first_page_base = mod_page_base
        page_idx = build_page_index(mod_key)
        mod_total_pages = int(page_idx["total_pages"]) if page_idx else 0

        cb = ChapterBuilder(
            ch_num=mod_idx, ch_title=mod_full_title, ws_sub=mod_key,
            book_prefix=BOOK_ID, book_name=BOOK_NAME,
            source_pdf=os.path.join(mod_ws, "merged_source.pdf"),
        )
        cb.page_base = mod_page_base
        cb.fig_url_prefix = f"/workspaces/{BOOK_ID}/{mod_key}/figures"
        ctx = ItemCtx(stats)
        path_to_meta = {}

        q_sources = [s for s in sources if s["module"] == mod_key and s["role"] == "question"]
        leaf_order = []
        if mod_key == "qb":
            leaf_order = [SEC_TITLES[sec] for sec in SEC_ORDER]
        else:
            for s in q_sources:
                if s["leaf_title"] not in leaf_order:
                    leaf_order.append(s["leaf_title"])
        leaf_idx_map = {t: i + 1 for i, t in enumerate(leaf_order)}
        leaf_counters = collections.Counter()
        sec_order = []
        sec_counts = {}
        extents_cache = {}

        def extents_for(keys):
            cache_key = tuple(k for k in keys if k)
            if cache_key not in extents_cache:
                merged = {}
                for k in cache_key:
                    d = load_draft(k)
                    if d:
                        for ek, ev in (d.get("media_extents") or {}).items():
                            merged.setdefault(ek, ev)
                extents_cache[cache_key] = merged
            return extents_cache[cache_key]

        def emit(raw_item, leaf_title, q_key, a_key, sol_key, derive_flag):
            leaf_counters[leaf_title] += 1
            before = len(cb.items)
            process_item(cb, ctx, page_idx, mod_key, mod_fig_dir, path_to_meta,
                         raw_item, leaf_title, leaf_idx_map[leaf_title], leaf_counters[leaf_title],
                         q_key, a_key, sol_key, extents_for([q_key, a_key, sol_key]), derive_flag)
            if len(cb.items) == before:
                leaf_counters[leaf_title] -= 1
                return False
            if leaf_title not in sec_order:
                sec_order.append(leaf_title)
            sec_counts[leaf_title] = leaf_counters[leaf_title]
            return True

        for qs in q_sources:
            pair = qs.get("pair_key", "")
            roles = by_pair.get((mod_key, pair), {})
            sol_s = roles.get("solution")
            ans_s = roles.get("answer")

            try:
                if mod_key in ("cont_assess", "term_exam"):
                    md = load_draft(sol_s["key"]) if sol_s else None
                    qd = load_draft(qs["key"])
                    raw_items = items_from_stems_and_marking(qd["blocks"], md["blocks"] if md else None)
                    leaf = qs["leaf_title"]
                    for ri in raw_items:
                        emit(ri, leaf, qs["key"], sol_s["key"] if sol_s else qs["key"],
                             sol_s["key"] if sol_s else None, bool(ri.get("_derive_from_sol")))
                elif mod_key == "qb":
                    m_ch = re.search(r"4A0([1-5])", qs["label"])
                    ch_num = int(m_ch.group(1)) if m_ch else 1
                    sd = load_draft(sol_s["key"]) if sol_s else load_draft(qs["key"])
                    raw_items = items_qbw(sd["blocks"], default_ch=ch_num)
                    for ri in raw_items:
                        leaf = SEC_TITLES.get(ri.get("sec") or "", None)
                        if not leaf:
                            parse_errors.append({"source": qs["key"], "error": f"QB unknown sec {ri.get('sec')} id={ri.get('orig_id')}"})
                            continue
                        emit(ri, leaf, qs["key"], sol_s["key"] if sol_s else qs["key"],
                             sol_s["key"] if sol_s else None, True)
                elif mod_key in ("adv_mcq", "cross_mcq"):
                    qd = load_draft(qs["key"])
                    ad = load_draft(ans_s["key"]) if ans_s else None
                    sd = load_draft(sol_s["key"]) if sol_s else None
                    raw_items = items_mcq_training(qd["blocks"], ad["blocks"] if ad else [], sd["blocks"] if sd else [])
                    leaf = qs["leaf_title"]
                    for ri in raw_items:
                        emit(ri, leaf, qs["key"], ans_s["key"] if ans_s else qs["key"],
                             sol_s["key"] if sol_s else None, False)
                elif mod_key == "add_rev":
                    qd = load_draft(qs["key"])
                    ad = load_draft(ans_s["key"]) if ans_s else None
                    sd = load_draft(sol_s["key"]) if sol_s else None
                    raw_items = items_grouped(qd["blocks"], ad["blocks"] if ad else [], sd["blocks"] if sd else [], GROUP_HEADERS_ADDREV)
                    leaf = qs["leaf_title"]
                    for ri in raw_items:
                        emit(ri, leaf, qs["key"], ans_s["key"] if ans_s else qs["key"],
                             sol_s["key"] if sol_s else None, False)
                elif mod_key == "basic_enhanced":
                    m_sec = re.search(r"_(\d+)c$", qs["label"])
                    m_ch = re.search(r"4A0([1-5])", qs["label"])
                    ch_num = m_ch.group(1) if m_ch else "1"
                    sec_code = f"{ch_num}.{int(m_sec.group(1)) if m_sec else 0}"
                    qd = load_draft(qs["key"])
                    ad = load_draft(ans_s["key"]) if ans_s else None
                    sd = load_draft(sol_s["key"]) if sol_s else None
                    raw_items = items_basic_enhanced(qd["blocks"], ad["blocks"] if ad else [], sd["blocks"] if sd else [], sec_code)
                    leaf = qs["leaf_title"]
                    for ri in raw_items:
                        emit(ri, leaf, qs["key"], ans_s["key"] if ans_s else qs["key"],
                             sol_s["key"] if sol_s else None, False)
                elif mod_key == "lesson_ws":
                    m_pair = re.match(r"4A0([1-5])_(\d\.\d)", pair)
                    sec_code = m_pair.group(2) if m_pair else ""
                    chapter_pair = f"4A0{m_pair.group(1)}" if m_pair else ""
                    ad_source = by_pair.get((mod_key, chapter_pair), {}).get("answer")
                    ans_by_sec = parse_lesson_ans(load_draft(ad_source["key"])["blocks"]) if ad_source else {}
                    td = load_draft(qs["key"])
                    raw_items = items_lesson_te(td["blocks"], ans_by_sec, sec_code)
                    leaf = qs["leaf_title"]
                    for ri in raw_items:
                        emit(ri, leaf, qs["key"], ad_source["key"] if ad_source else qs["key"],
                             qs["key"], bool(ri.get("_derive_from_sol")))
                elif mod_key == "remedial":
                    td = load_draft(qs["key"])
                    raw_items = items_remedial(td["blocks"])
                    leaf = qs["leaf_title"]
                    for ri in raw_items:
                        emit(ri, leaf, qs["key"], qs["key"], qs["key"], True)
                else:
                    parse_errors.append({"source": qs["key"], "error": f"Unknown module {mod_key}"})
            except Exception as exc:
                import traceback
                parse_errors.append({"source": qs["key"], "error": f"{exc}\n{traceback.format_exc()[-600:]}"})
                continue

        if not cb.items:
            print(f"  [MOD EMPTY] {mod_full_title}", flush=True)
            continue
        cb.save(label=f"{BOOK_NAME} · {mod_full_title}", update_manifest=False)
        # Prune any transiently exported figures replaced later by overrides/LaTeX/crops
        _mod_refs = set()
        _stk = [cb.items]
        while _stk:
            _cur = _stk.pop()
            if isinstance(_cur, dict):
                if _cur.get("_type") == "image":
                    _mod_refs.add(os.path.basename(_cur.get("src") or ""))
                _stk.extend(_cur.values())
            elif isinstance(_cur, list):
                _stk.extend(_cur)
        for _fn in list(os.listdir(mod_fig_dir)):
            if os.path.splitext(_fn)[1].lower() in (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp") and _fn not in _mod_refs:
                os.remove(os.path.join(mod_fig_dir, _fn))
        all_items.extend(cb.items)
        chapter_tree.append({
            "name": mod_full_title, "full_name": mod_full_title, "count": len(cb.items),
            "answer_pages": [],
            "children": [{"name": sn, "count": sec_counts.get(sn, 0)} for sn in sec_order],
        })
        chapter_datasets.append({
            "id": f"{BOOK_ID}_{mod_key}",
            "label": f"{BOOK_NAME} · {mod_full_title} ({len(cb.items)}题)",
            "shortLabel": mod_full_title, "count": len(cb.items),
            "itemsUrl": f"/workspaces/{BOOK_ID}/{mod_key}/items.json",
            "pagesBaseUrl": mod_page_base, "totalPages": mod_total_pages,
            "storageKey": f"weixue_review_{BOOK_ID}_{mod_key}_v1",
        })
        print(f"  [MOD] {mod_full_title:36s}: {len(cb.items):4d} items | {len(sec_order):2d} leaves | pdf_pages={mod_total_pages:4d}", flush=True)

    keys = [(it["_meta"]["chapter_name"], it["_meta"]["section_name"], int(it["_meta"]["qnum"])) for it in all_items]
    dups = len(keys) - len(set(keys))
    bad_codes = [
        f"{ch['name']} > {sec['name']}"
        for ch in chapter_tree for sec in ch["children"]
        if re.search(r"\b4A\b|_S_C|_CHI\b|HKDSE|SolQAS", sec["name"])
    ]
    missing_imgs = 0
    for it in all_items:
        stack = [it["exercise"]]
        while stack:
            cur = stack.pop()
            if isinstance(cur, dict):
                if cur.get("_type") == "image":
                    src = cur.get("src") or ""
                    disk_path = None
                    if src.startswith("/workspaces/"):
                        disk_path = os.path.join(ROOT, src.lstrip("/").replace("/", os.sep))
                    if not disk_path or not os.path.exists(disk_path):
                        missing_imgs += 1
                for v in cur.values():
                    if isinstance(v, (list, dict)):
                        stack.append(v)
            elif isinstance(cur, list):
                stack.extend(cur)

    all_pdfs_ready = all(ds["totalPages"] > 0 for ds in chapter_datasets)
    is_ready = (
        all_pdfs_ready
        and len(parse_errors) == 0
        and dups == 0
        and len(bad_codes) == 0
        and missing_imgs == 0
        and stats["empty_ans"] == 0
        and stats["vector_check"] == 0
        and stats["formula_check"] == 0
    )
    quality_gate = {
        "ready_for_sync": is_ready,
        "status": "READY_FOR_SYNC" if is_ready else "REVIEW_DRAFT",
        "all_pdfs_exported": all_pdfs_ready,
        "parse_errors": len(parse_errors),
        "duplicate_keys": dups,
        "bad_chapter_codes": len(bad_codes),
        "missing_images": missing_imgs,
        "empty_answers": stats["empty_ans"],
        "derived_answers": stats["derived_ans"],
        "vector_drawing_checks": stats["vector_check"],
        "formula_checks": stats["formula_check"],
        "multi_img_opts": stats["multi_img_opts"],
    }

    full_payload = {
        "build_id": build_id, "pipeline": "docx", "book_id": BOOK_ID, "book_name": BOOK_NAME,
        "chapter_version": BOOK_NAME,
        "subject": {"id": 9, "name": "必修数学"}, "subject_id": 9, "subject_name": "必修数学",
        "source_pdf": os.path.join(ROOT, cfg["base_dir"]),
        "source_manifest": f"books/{BOOK_ID}/sources.json",
        "pages_base_url": first_page_base,
        "total_pages": sum(ds["totalPages"] for ds in chapter_datasets),
        "chapter_tree": chapter_tree, "quality_gate": quality_gate, "items": all_items,
    }
    with open(os.path.join(WS_DIR, "full_book_items.json"), "w", encoding="utf-8") as f:
        json.dump(full_payload, f, ensure_ascii=False, indent=2)

    with open(os.path.join(WS_DIR, "full_book_mcp_import.json"), "w", encoding="utf-8") as f:
        json.dump({
            "schema_target": "weixue-question-bank-线上 / question_import_submit",
            "subject": {"id": 9, "name": "必修数学"},
            "chapter_version": BOOK_NAME, "chapter_tree": chapter_tree,
            "summary": {"total_items": len(all_items), "total_sub_questions": stats["subqs"]},
            "list": [
                {
                    "type": it["type"], "content": it["content"],
                    "exercise": {**it["exercise"], "item_list": [{k: v for k, v in sq.items() if k != "relationTags"} for sq in it["exercise"]["item_list"]]},
                }
                for it in all_items
            ],
        }, f, ensure_ascii=False, indent=2)

    total_pages_all = sum(ds["totalPages"] for ds in chapter_datasets)
    default_ds = {
        "id": f"{BOOK_ID}_full",
        "label": f"{BOOK_NAME} · 全册 ({len(all_items)}题)",
        "shortLabel": "全册", "count": len(all_items),
        "itemsUrl": f"/workspaces/{BOOK_ID}/full_book_items.json",
        "pagesBaseUrl": first_page_base, "totalPages": total_pages_all,
        "storageKey": f"weixue_review_{BOOK_ID}_full_v1",
    }
    register_book_manifest(
        book_id=BOOK_ID, title=BOOK_NAME, source_pdf_rel=cfg["base_dir"],
        subject_name="必修数学", default_dataset=default_ds,
        chapter_datasets=chapter_datasets, total_pages=total_pages_all,
        question_count=len(all_items), subquestion_count=stats["subqs"],
        figure_count=stats["stem_figs"] + stats["opt_figs"] + stats["sol_figs"],
        chapter_count=len(chapter_tree), build_id=build_id,
        series=cfg["series"], category=cfg["category"],
    )

    print("\n=== 4A_TR_CN BUILD SUMMARY ===")
    print(f"Items: {len(all_items)} | Subqs: {stats['subqs']} | Leaves: {sum(len(c['children']) for c in chapter_tree)}")
    print(f"QTypes: single={stats['qtype_single_choice']}, multi={stats['qtype_multiple_choice']}, short={stats['qtype_short_answer']}")
    print(f"Figures: stem={stats['stem_figs']}, opt={stats['opt_figs']}, sol={stats['sol_figs']} | missing={missing_imgs} | multi_img_opts={stats['multi_img_opts']}")
    print(f"Checks: dups={dups} | bad_codes={len(bad_codes)} | parse_errors={len(parse_errors)} | empty_ans={stats['empty_ans']} | derived_ans={stats['derived_ans']} | vector_check={stats['vector_check']} | formula_check={stats['formula_check']}")
    print(f"All PDFs exported: {all_pdfs_ready}")
    if parse_errors:
        print("Parse errors (first 20):")
        for e in parse_errors[:20]:
            print(" ", e.get("source"), (e.get("error") or "")[:300])
    if bad_codes:
        print("Bad chapter codes:", bad_codes)


if __name__ == "__main__":
    main()
