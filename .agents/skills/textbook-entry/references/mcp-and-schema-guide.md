# MCP, Catalog, Authoring & Schema Reference (Zero-Context Guide)

Everything discovered and verified against live Weixue MCP servers in this workspace is documented here so future agents never repeat trial-and-error calls.

---

## 1. Active MCP Servers & Python Client

`scripts/mcp_client.py` resolves MCP config in priority order: `WEIXUE_MCP_CONFIG` env -> `.agents/mcp/weixue-textbook-entry.json` (project-local) -> `~/.gemini/config/mcp_config.json` (global), and exposes `call_tool(server_name, tool_name, arguments)`:

| Server Name | Purpose |
| :--- | :--- |
| `weixue-question-catalog-线上` | Read/create subjects, chapter versions, chapter trees (`chapter_import_tree`), business tag trees (`tag_tree`, `tag_node_save`) |
| `weixue-question-authoring-线上` | Upload image binaries to OSS (`question_asset_upload_image`), inspect/edit single items (`question_edit_get`, `question_get`) |
| `weixue-question-bank-线上` | Batch import (`question_import_submit`, `question_import_status`), native HTTP bridge (`question_bank_api_list`, `question_bank_api_request`) |
| `weixue-question-query-线上` | Read-only search (`question_search`, `question_get`) |

---

## 2. Verified Online Catalog IDs (`必修数学`)

Confirmed from live `weixue-question-catalog-线上`:
- **Subject**: `subject_id = 9`, `name = "必修数学"` (displayed as `DSE > 必修数学`)
- **Business Tag Tree** (`tag_tree(subject_id=9)`):
  - `category_id = 17` (`DSE业务标签`)
  - `group_id = 60` (`必修数学`)
  - `tag_parent_id = 2138` (`题目序号`), containing `第1题`..`第62题` (`mark = "01".."62"`). If a future book has a section with >62 questions, `--ensure-catalog` in `sync_to_online.py` automatically creates `第63题..第N题`.
- **Chapter Versions (`chapter_version_list(subject_id=9)`)**:
  - `id = 261`: `教图 创新数学【教材 英文版】 1A` (76 leaf section nodes, `1529` online exercises)
- **Question Types**:
  - `"short_answer"` -> `type_id = 12`
  - `"single_choice"` -> `type_id = 7`
  - `"multiple_choice"` -> `type_id = 8`

---

## 3. Strict Authoring & Update API Contracts (Hard-Won Lessons)

### A. Image Uploads (`question_asset_upload_image`)
- Max base64 length in schema: `5,592,408` chars (`mimeType`: `image/png`, `image/jpeg`, `image/webp`, `image/gif`).
- Returns `{"operationId": "...", "state": "succeeded", "data": {"url": "https://weixue-public.oss-cn-shenzhen.aliyuncs.com/resource_center/temp/....png", "objectKey": "..."}}`.
- **CRITICAL**: If a concurrent burst or transient error leaves `res["data"] == None` for an `idempotencyKey`, retrying with the **same** `idempotencyKey` can return the cached `None` response! Always validate `res["data"]["url"]` and vary the attempt suffix (`_r1`, `_r2`) on retry (already implemented in `scripts/sync_to_online.py`).
- Once submitted via `update-exercise` or `question_import_submit`, the backend automatically ingests `temp/...png` into `production/resource/exercise/...png` with `status: "success"`. Clear `"asset": None` and remove `_local_file` before submission.

### B. Updating Existing Exercises (`POST admin/resource/exercise/update-exercise`)
Via `question_bank_api_request` (requires `"idempotencyKey"` on all `write=True` POSTs!):
- **Supported**:
  - Updating `content`, `title`, `item_list` stems/answers/analysis, image `src` URLs
  - Growing OR shrinking `item_list` subquestion count (`1 -> 2`, `2 -> 1`, `6 -> 8`, etc.)
  - Growing OR shrinking `options` count on `single_choice`/`multiple_choice` (keep existing `option.id` positionally; omit `id` for newly added options)
  - Moving `tag[0].chapter_id`, `tag[0].tag_node_ids`, and `business_title_map` (including moving between chapters!)
- **NOT Supported (`code = 100025: "更新题目不允许切换组织结构"`)**:
  - You **cannot** change `exercise.type` / `type_id` on an existing `exercise.id` (e.g., `single_choice` <-> `multiple_choice` <-> `short_answer`).
  - Handle rebuild type shifts by **same-type slot matching**: keep existing online IDs strictly matched to local items of the **same `type`** (repurposing spare same-type old IDs cleanly to uncreated same-type slots, and batch-importing the new type items). `scripts/sync_to_online.py` handles this automatically.
- Notice `delete-exercise` is **not** exposed via `question_bank_api_list`; therefore never leave orphaned duplicates in a section—repurpose same-type excess IDs cleanly or keep counts matched.

### C. Batch Creation (`question_import_submit`)
- `exercise.tag[0]` must carry:
  ```json
  {
    "subject_id": 9,
    "chapter_id": [6777],
    "knowledge_point_id": [],
    "tag_node_ids": [2139]
  }
  ```
- `exercise.business_title_map[0]` must carry `{"subject_id": 9, "title": "01"}` (two-digit zero-padded string matching `seq`).
- Submit at most `50` items per batch and poll `question_import_status` until `status not in (None, "pending", "processing")`.

---

## 4. Strict `@weixue/weixue-editor` Portable Text Format

`scripts/weixue_builder.py` produces valid Portable Text automatically from Markdown + `$...$` (inline LaTeX) + `$$...$$` (block LaTeX) + `*...*` (italic) + `\$` (literal `$`):
- **Text blocks**: `_type: "block"`, `style: "normal"`, `markDefs: []`, `children`:
  - Plain text -> `{"_type": "span", "_key": "...", "text": "...", "marks": []}`
  - Inline math -> `{"_type": "latexFormula", "_key": "...", "latex": "...", "displayMode": "inline", "subject": "math", "title": "", "source": "markdown", "styles": {}}`
- **Image blocks**:
  ```json
  {
    "_key": "<ikey>-blk",
    "_type": "block",
    "style": "normal",
    "children": [
      {
        "_type": "image",
        "_key": "<ikey>",
        "src": "/workspaces/<book>/<ch>/figures/<file>.png",
        "asset": null,
        "status": "success",
        "caption": "",
        "styles": {
          "display": "block",
          "alignment": "center",
          "verticalAlign": "baseline",
          "width": "auto",
          "height": "auto"
        },
        "display": "block",
        "alignment": "center",
        "width": "auto",
        "height": "auto"
      }
    ],
    "markDefs": []
  }
  ```
- **Multi-part `short_answer`**: Put shared background text/figure in top-level `content`, and split `(a)`, `(b)`, ... cleanly into `exercise.item_list[idx]`, pairing each subquestion `text` with its matching `answer` and non-empty `plain_text` / `search_text`.
- **Choice questions (`single_choice` / `multiple_choice`)**: Keep top-level `content: []`, put stem + optional diagram in `item_list[0].text`, and populate each option with `text`, `text_json`, `text_is_rich: true`, `search_text`, and `is_right: true/false`.

<a id="native-tables"></a>

## 5. 原生表格契约与故障定位

### 从原页到富文本

1. 按题号、小问、字段和出现顺序记录源表的行列数、表头、合并范围、待填格及原页。DOCX 先检查草稿的 `{"type":"tbl","rows":[...]}`。抽取可能忽略整行空格，也没有完整保存 `w:gridSpan`、`w:vMerge`，遇到不等长行须回查 Word XML 和 3x 原页。PDF 按原页逐格还原。过滤页眉、评分栏、双栏排版等布局表。
2. 数据表、填空表、符号表均生成可编辑的 `_type: "table"`。表和段落同级，依次包含 `rows[]`（`tableRow`）、`cells[]`（`tableCell`）、`content[]`（富文本块）。表头用 `type: "header"`，普通格用 `"cell"`。公式保留为 `latexFormula`，空格保留空段落。禁止整表转成普通文本、截图、HTML 或 LaTeX 数组。数学矩阵、行列式、绝对值、条件概率和独立作图网格按各自含义处理。
   - **幹葉圖（茎叶图）补充**：原 Word 若用制表符＋浮动竖线排版导致提取后竖线丢失成纯文本（如 `幹 (1 kg) 葉 (0.1 kg)` 后接 `2 9`、`3 0 0 1 2 ...`），一律转为 2 列原生 `_type: "table"`（`header_rows=1, header_cols=1`，左列「幹」、右列「葉」），确保幹葉清晰分离且全书风格统一。
3. 公共表放顶层 `content`，小问及选择题题干表放相应 `exercise.item_list[i].text`。选项表同时写入 `options[j].text` 和 `text_json`。答案表和推导表分别放 `answer`、`analysis`。保留原文前后顺序，不能把填好的答案提前放入题干。只有检索字段可另存纯文本。

### 可直接复用的构造示例

在项目根目录运行。第一个示例复现 5A 中文教师资源 `cross_mcq_s03_01`，第二个示例演示跨列与跨行表头。

```python
from scripts.weixue_builder import table_to_pt, text_to_pt

qid = "cross_mcq_s03_01"
rows = [
    ["", "小測 1", "小測 2", "小測 3"],
    ["分數", "50", "65", "90"],
    ["權", "1", "$a$", "6"],
]
blocks = text_to_pt("下表所示為大文在 3 次小測所得的分數，其中 $a$ 是一個正實數。", qid + "_intro")
blocks.append(table_to_pt(rows, qid + "_sq1_text_t1"))
blocks.extend(text_to_pt("已知大文所得的加權平均分是 $m$。", qid + "_after"))

merged = table_to_pt(
    [["組別", "測量值", ""], ["", "第一次", "第二次"], ["甲", "3", ""]],
    "example_sq1_text_t1", header_rows=2, header_cols=1,
    spans={(0, 0): (2, 1), (0, 1): (1, 2)},
)
```

- `table_to_pt` 返回单个表格块，使用 `append`。输入矩形字符串网格。每张表的键种子要包含题号、字段和表序号。按原页指定 `header_rows`、`header_cols`，默认均为 1，无表头的方向填 0。需要自定义富文本解析时传 `cell_builder(value, seed)`，返回块列表。
- `spans` 用从 0 开始的 `(行, 列): (跨行数, 跨列数)`。合并覆盖位置输入空字符串，构造器会跳过这些位置。左上角、行末及中间的真实留白也输入空字符串，保留独立单元格。不要用 `filter(None, ...)`、`strip("|")` 或盲目补齐短行。
- 参考旧配方时，检查是否曾用半角或全角竖线把行拼成字符串。优先从源网格重建，只有确认边界后才恢复旧文本。勿全局按竖线切分，勿把整表交给 `text_to_pt`。同一份数据同时出现在表格和矢量截图时，目视核实后保留原生表；另有作图网格等互补内容则保留两者。

### 看见竖线或错位时如何定位

留意两种没有竖线的漏表。连续的 `x 1 3 4`、`y ___ ___ ___` 可能用普通空格、全角空格或制表符排版，`flat_table` 会提示这类坐标行。若题干写了「完成各表」或「完成所給的表」，却只有一串数、改写成「分別為何」或只剩作图图片，也要回查学生版。按原页恢复已有提示值和待填格，完成表放在本小问答案中。

**图位与图层**。Word 浮动图片锚点可能落在句子中间。对照原页检查 `image_in_sentence` 提示和图片前后文字。先接回同一句话，再将配图放在对应的完整题干、公共说明或解析步骤之后。勿跨小问移动，勿挪动有意夹在步骤间的图。无真实图注时 `caption` 留空，文件名仅用于资源路径和追踪。网格底图还要核对轴线、刻度、负号、已给直线等叠加元素。如只取到了位图背景，按学生版完整页面用 0–1000 网格重裁并逐张目视，防止将教师答案画入题干。

|逐层对照|处理|
|---|---|
|原页与草稿的数字、空位或合并关系不同|修抽取或按原页校正源网格。|
|草稿有行列，题目 JSON 对应字段只有带竖线的 `span`|修配方的富文本转换。5A 的三次小测题曾在此处丢失结构，正确结果为 3 行 4 列，左上格为空。|
|题目 JSON 有表，MCP 的 `list` 中同一题同一字段缺表或内容不同|检查导出映射，修复后调用 `sync_book_outputs(ws_dir, raw_full)`，同步重建模块和合册。|
|两份数据均正确，界面仍缺列或变成文本|刷新确认加载的批次和本地编辑状态，分别检查核对台与「正式录题效果」的渲染、滚动和编辑器读写。保留用户未保存的修改。|

### 验收

局部批量修表时先用增量命令只验改动题：`python scripts/audit_dataset.py --workspace "workspaces/<book_id>" --qids <id1,id2,...> --strict-deep`（自动仅对改动题跑 `check_katex.js` 及同位置 MCP 表格比对）；同册多批合并或正式交付前，再运行全量 `python scripts/audit_dataset.py --workspace "workspaces/<book_id>" --strict-deep` 和 `node scripts/check_katex.js "workspaces/<book_id>/full_book_items.json"`，逐模块和合册查看 `table_qa`。连续竖线文本候选 `flat_table`、网格或单元格错误 `invalid_table`、同位置导出差异 `table_mismatch` 和公式错误均须清零。以原页为准复查候选，不要批量自动替换竖线。修改公共构造器或审核逻辑时，在仓库根目录运行 `python -m unittest scripts.test_table_contract` 复测。

静态检查无法发现两份 JSON 同时漏掉的表或同样错填的值。对照源表清单逐表核实核对台和「正式录题效果」的行列、合并、空位、文字及公式，窄栏可滚动至最后一列。检查题干未泄露答案，答案和解析表能独占所需宽度。记录受影响模块、题号、字段、根因、修复与复测结果。

<a id="proof-answers"></a>
## 6. 证明题与理由题的答案契约（PDF / DOCX）

先读公共导语和小问上下文，包括「證明 (i)… (ii)…」的后续小问。以实际设问为准，排除题干中仅引用已证结果、假设或提示的情况。以下例子用繁体，录入时沿用原卷语言。

| 设问 | 同一小问的 answer |
| --- | --- |
| 纯证明，例如证明四点共圆 | 證明見解析。 |
| 求值并证明，或先选出对象再证明 | VC = 17 cm。證明見解析。 / △ABC ≅ △WUV。證明見解析。 |
| 判断、求值或描述变化且要求解释 | 否。理由見解析。 / x = 4。理由見解析。 |
| 只在肯定时要求理由，实际答案是否定 | 否。 |
| 只求结果、填空或作图 | 保留完整结果、原生表格或成图。 |

1. 核实同一 item_list 元素的 analysis 有对应推导、依据及结论。检查图中字母、角度和单位，尤其关注跨栏、跨页和相邻小问串答。证明过程只存一份。不得用待证命题充当答案。
2. 缺失或只有占位时回查原页，补齐并复核后再引用。若原卷无可核实依据，保留可用信息并标记待核，报告题号。禁止指向别的小问、循环引用或把空白模板当作证明。
3. 按题号和小问序号保存复核覆写。局部批次先用 `python scripts/audit_dataset.py --workspace workspaces/<book_id> --qids <id1,id2,...> --strict-deep` 验改动题；同册多批合并重建后再比对题目 JSON、MCP 包和预览，并跑全量 `audit_dataset.py --strict-deep` 检查 `invalid_analysis_ref=0`。自动检查只覆盖常见空引用和重复结论，不能判定证明在数学上是否成立，仍需逐条语义复核。
