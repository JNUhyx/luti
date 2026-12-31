"""Openpyxl fallback for ledger.mjs (inspect & update) when @oai/artifact-tool is unavailable."""
import json
import sys
from pathlib import Path
import openpyxl
from openpyxl.styles import Font, PatternFill

TITLES = [
    ["上线日期", "书号", "教材", "版本", "学科", "章节版本 ID", "本地题数", "线上题数", "已回写", "状态"],
    ["模块", "本地题数", "单选题", "简答题", "结构题", "线上题数", "已回写"],
    ["本地 ID", "线上 ID", "题型", "模块", "小节", "题号", "线上章节 ID", "导入任务 ID"],
]
LABELS = {
    "single_choice": "单选题",
    "multiple_choice": "多选题",
    "short_answer": "简答题",
    "structured": "结构题",
}


def row_vals(ws, row, ncols, start_col=2):
    return [ws.cell(row=row, column=start_col + c).value for c in range(ncols)]


def last_non_empty_row(ws):
    for r in range(ws.max_row, 0, -1):
        if any(ws.cell(row=r, column=c).value not in (None, "") for c in range(1, ws.max_column + 1)):
            return r
    return 1


def style_header(ws, row, values, start_col=2):
    fill = PatternFill("solid", fgColor="166D73")
    font = Font(bold=True, color="FFFFFF")
    ws.row_dimensions[row].height = 25
    for idx, val in enumerate(values):
        cell = ws.cell(row=row, column=start_col + idx, value=val)
        cell.fill = fill
        cell.font = font


def write_rows(ws, start_row, rows, start_col=2):
    font = Font(color="1A3F55", size=10)
    for r_off, vals in enumerate(rows):
        r = start_row + r_off
        ws.row_dimensions[r].height = 22
        for c_off, val in enumerate(vals):
            cell = ws.cell(row=r, column=start_col + c_off, value=val)
            cell.font = font


def main():
    mode = sys.argv[1]
    input_path = Path(sys.argv[2])
    wb = openpyxl.load_workbook(input_path)
    sheets = [wb[name] for name in ("上线台账", "模块核验", "题目映射")]
    log, mod, mp = sheets

    for idx, s in enumerate(sheets):
        got = row_vals(s, 3, len(TITLES[idx]))
        assert got == TITLES[idx], f"台账列已变更: {s.title} got={got}"
    assert log["C4"].value == "5A_TR", "原始台账记录缺失"

    if mode == "inspect":
        print("台账结构通过", [last_non_empty_row(s) for s in sheets])
        return

    assert mode == "update"
    data_path = Path(sys.argv[3])
    target_path = Path(sys.argv[4])
    r = json.loads(data_path.read_text(encoding="utf-8"))
    n = len(r["detail"])
    detail = []
    for item in r["detail"]:
        key, oid, qtype, *rest = item
        assert qtype in LABELS, f"Unknown type {qtype}"
        detail.append([key, oid, LABELS[qtype], *rest, r["book"], r["cv"]])

    summary = [
        r["date"],
        r["book"],
        r["title"],
        "结构转换版",
        "必修数学",
        r["cv"],
        n,
        n,
        n,
        "已上线并回写",
        r["build"],
        r["package"],
    ]

    log_last = last_non_empty_row(log)
    entries = [row_vals(log, row, 12) for row in range(4, log_last + 1)]
    existing = [row for row in entries if row[1] == r["book"] and row[5] == r["cv"]]
    original = r["book"] == "5A_TR" and r["cv"] == 409

    map_last = last_non_empty_row(mp)
    old = [row_vals(mp, row, 10) for row in range(4, map_last + 1)]

    if existing:
        assert len(existing) == 1, "重复台账记录"
        saved = existing[0]
        assert saved[6:10] == summary[6:10], "已有台账计数与本次不一致"
        if original:
            assert log["D9"].value == r["build"]
            assert log["D13"].value == r["package"]
        else:
            assert saved[10:] == summary[10:], "已有台账构建标识或哈希不一致"
        rows = [x for x in old if (not x[8] if original else (x[8] == r["book"] and x[9] == r["cv"]))]
        assert [x[:8] for x in rows] == [x[:8] for x in detail], "历史 ID 明细不一致"
        print("同一构建已登记，保持原文件不变")
        return

    assert not any(x[5] == r["cv"] for x in entries), "章节版本已属于其他书号"
    used = {str(x[1]) for x in old if x[1] is not None}
    assert not any(str(x[1]) in used for x in detail), "线上 ID 与历史台账重复"

    # Append below notes block (row 18 header if first appended book)
    if log_last == 16:
        style_header(log, 18, [*TITLES[0], "构建标识", "导入包 SHA-256"])
        log_last = 18
    assert row_vals(log, 18, 12) == [*TITLES[0], "构建标识", "导入包 SHA-256"]
    pos = log_last + 1
    write_rows(log, pos, [summary])
    log[f"K{pos}"].fill = PatternFill("solid", fgColor="C9F0DE")
    log.column_dimensions["L"].width = 67
    log.column_dimensions["M"].width = 67

    counts = {}
    col_map = {"单选题": 2, "简答题": 3, "结构题": 4, "多选题": 7}
    for x in detail:
        vals = counts.setdefault(x[3], [x[3], 0, 0, 0, 0, 0, 0, 0])
        vals[1] += 1
        vals[5] += 1
        vals[6] += 1
        vals[col_map[x[2]]] += 1

    mod_last = last_non_empty_row(mod)
    start = mod_last + 3
    end = start + len(counts)
    style_header(mod, start - 1, [*TITLES[1], "多选题", "书号", "章节版本 ID"])
    mod_rows = [[*vals[:7], vals[7], r["book"], r["cv"]] for vals in counts.values()]
    write_rows(mod, start, mod_rows)
    for col_letter in ("I", "J", "K"):
        mod.column_dimensions[col_letter].width = 18
    mod[f"B{end}"] = "合计"
    for c in "CDEFGHI":
        mod[f"{c}{end}"] = f"=SUM({c}{start}:{c}{end - 1})"
    tot_fill = PatternFill("solid", fgColor="D1EAE5")
    tot_font = Font(bold=True, color="124942")
    mod.row_dimensions[end].height = 26
    for col_idx in range(2, 12):
        cell = mod.cell(row=end, column=col_idx)
        cell.fill = tot_fill
        cell.font = tot_font

    if not mp["J3"].value:
        style_header(mp, 3, ["书号", "章节版本 ID"], start_col=10)
        mp.column_dimensions["J"].width = 18
        mp.column_dimensions["K"].width = 18

    first = map_last + 1
    write_rows(mp, first, detail)
    wb.save(target_path)

    # Re-open and verify saved workbook integrity
    wb2 = openpyxl.load_workbook(target_path, data_only=False)
    assert row_vals(wb2["上线台账"], pos, 12) == summary
    all_rows = [row_vals(wb2["题目映射"], row, 10) for row in range(4, first + n)]
    assert all_rows[: len(old)] == old, "历史数据发生变化"
    assert all_rows[len(old) :] == detail, "明细保存后不一致"
    assert wb2["模块核验"][f"C{end}"].value == f"=SUM(C{start}:C{end - 1})"
    print(f"台账更新并回读校验通过：新增 {r['book']} (cv={r['cv']}, {n} 题)")


if __name__ == "__main__":
    main()

