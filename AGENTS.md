---
summary: Project rules, directory layout, and zero-context textbook question-entry invariants for this workspace.
---

# 威学题库录题工程工作区规范

## 英文 4B 的版本选择

用户指定 `4B_TR` 时，只使用已提升到 `workspaces/4B_TR/` 根目录的重建审核版。源构建为 `20261225_162718-rebuild-6041-print2`，共 4191 题、6041 小问、10 个模块。按 `workspaces/manifest.json` 的 `4B_TR_full` 核对。禁止使用 4175 题旧版、旧上传缓存或运行旧配方覆盖审核成果。`rebuild/candidate` 保留为切换来源及图片资源，不另作日常写入入口。此约定不适用于 `4B_TR_CN`。

上线时只允许使用从这份重建审核版派生且已审核注册的结构版。若尚未转换，先按结构题迁移流程生成并核验，不得给源版直接补结构标签或回退旧版。

本仓库用于将 `docs/` 下的教材/试卷 PDF（扫描件或电子版）以及教师资源 `.docx` 文档包通过 **PDF / DOCX 双分支标准化流水线** 解析、精修配图、核对台验收并幂等同步至威学线上题库。

## 一、核心目录约定
- **受 Git 追踪**：`AGENTS.md`、`.agents/skills/`、`.agents/mcp/weixue-textbook-entry.example.json`、`08-教材录题与章节标签规范.md`、`README.md`、`WORKFLOW.md`、`scripts/`、`review-app/`，以及目录占位说明 `books/README.md`、`docs/README.md`、`workspaces/README.md`
- **Git 忽略（严禁提交到版本库）**：`books/*`（各本教材专属解析配方/目录/补丁，仅保留 `books/README.md` 占位）、`docs/*`（原文档及附件，仅保留 `docs/README.md` 占位）、`workspaces/*`（`pages_3x/`、`grid_pages/`、`figures/`、`verify_sheets/`、`docx_pdfs/`、`docx_draft/`、生成 JSON、`sync/` 同步缓存，仅保留 `workspaces/README.md` 占位）、`.agents/mcp/weixue-textbook-entry.json`（含本地鉴权 Token）、`_archive/`、`node_modules/`

## 二、录题铁律（任何新对话必须遵守）

上线、续传、核验回写与补登 Excel 时，使用 [.agents/skills/weixue-structured-publish/SKILL.md](.agents/skills/weixue-structured-publish/SKILL.md)。仅发布已审核的结构转换版。下述同步脚本的干跑与正式提交由该技能统一调用。核验通过后自动更新现有上线台账，不得另建空表或覆盖历史。
1. **激活工作流技能与分支选择**：收到「开始录题 `docs/...`」「重建某书/某章」「精修切图」或「同步线上」等请求时，**必须先读取** [.agents/skills/textbook-entry/SKILL.md](.agents/skills/textbook-entry/SKILL.md) 与 [08-教材录题与章节标签规范.md](08-教材录题与章节标签规范.md)，再按源文档类型选择 **PDF 分支**（参考 `books/1A/`）或 **DOCX 分支**（参考 `books/1A_TR/`、`books/1A_WB/`、`scripts/parse_1a_tr.py`）。
2. **PDF 答案反查 / DOCX 结构化去重**：
   - **PDF 分支**：禁止盲信空白 OCR 或盲猜题干；必须先渲染 3x 页面，人工/视觉逐页核对答案页列出的全部题号，按一题一记录、`(a)/(b)` 小问独立拆入 `item_list`，禁止 `[CC9 #1-3]` 类合并占位或 `? (check ...)` 未决标记。
   - **DOCX 分支**：自动跳过已有解压目录的 `.zip`、已有同名 `.docx` 的 `.pdf`、双语重复稿 `_S_B.docx`、临时锁文件与 `Contents`/`Appendix` 非习题文件；按 `(module, md5, role)` 对共用 `Answers` 去重；章节/小节标题必须直接从真实 `.docx` 提取核实；**凡存在内联 `Answer:/Solution:` 且会按小节重置题号的 `_Sol.docx` 模块（如 `Workbook`、`Lesson Worksheets`），必须以 `_Sol.docx` 作为权威单列解析源（杜绝双栏漏拆、漏共用导语与跨节答案拼接错乱）**；通过 `docx_to_pdf.py`（按模块 Word COM 矢量导出，内置超重矢量文档 `<w:body>` XML 分块导出兜底 `export_docx_chunked_word_com`）+ `docx_extract.py`（MTEF v5/v3 + OMML 三引擎公式解码 + `<wp:extent>` 排版尺寸采集）产出结构化草稿，并额外无损提取 Word 内嵌 `.bmp/.tif/.webp` 位图（转 PNG 存入 `raw_media/`）；解析前必须先做排版预处理（移除行首空 `[[DRAWING]]`、前置浮动图后置防 0 题文档、双栏题拆分、`A\t` 漏点补全、非吞噬多列选项拆分），处理小节重置题号与 `Exam Pack` `(sub_code, qnum)` 1-to-1 配对，剔除 `Useful Tools / Key Concepts / Calculator Programs` 假题、`Refer to HKDSE/HKCEE` 页眉横幅与 `Wrong Answer Feedback` 泄露；复用 `scripts/weixue_builder.py` 的 `clean_pua_chars()`、`escape_hkd_currency_safe()`、`strip_leaked_exam_headers()` 与 `sync_book_outputs()`（严禁用朴素 `\b` 货币正则破坏 `$9.3\times 10^{7}$`/`$5(2^{k})+...$`/`$133\frac{1}{3}\%$`，防止 `*...*` 吞并 `$...$`，自动补齐 `\circ ` 空格、公式内下划线 `\underline{\qquad}`、`% -> \%` 与多行 `aligned`）；自动回填 `question_doc`/`answer_doc`/`analysis_doc` 实现核对台单页对照与三向联动。
3. **高清配图、全量矢量目视（题干/选项/解析三类图）、表格去重与拼板门禁**：
   - **全量 AI 目视覆盖（禁止仅看单张抽样图）**：Word 纯矢量题干图（`w:drawing` / `v:group`）经 `scripts/recover_vector_figures.py` 3x 补裁后，**必须拼成全覆盖画廊逐张目视**，对任何截断/串题/混裁坏图走「0–1000 标尺网格纯 AI 读坐标 + 3x 精裁 + 复验画廊」闭环；
   - **选择题矢量选项图（`opt_placeholder=0`）**：严禁保留 `Option A/B/C/D` 占位文本，必须从原卷标尺网格 3x 精裁 `opt_<qid>_<A..D>.png` 同时写入 `opt["text"]` 与 `opt["text_json"]` 并目视复验画廊；
   - **解析矢量图补裁（`skip_no_sol=0`）**：凡答案为 `(The answer is skipped.)` 且 `_Sol.docx` 为纯矢量作图/统计图的题目，必须从 `_Sol` 标尺网格 3x 补裁 `sol_<qid>_sq<sort>.png` 注入 `analysis` 并校准 `_meta.analysis_page`；
   - **原生表格契约（PDF / DOCX 共用）**。公共题干、小问、选项、答案和解析中的数据表、填空表、符号表必须按[表格契约与复核步骤](.agents/skills/textbook-entry/references/mcp-and-schema-guide.md#native-tables)使用 `scripts/weixue_builder.py::table_to_pt` 生成可编辑的 `_type: table`。保留空格、合并关系、行列表头和公式。禁止把表格转成竖线文本、截图或仅靠预览样式还原。发现异常先逐层比对原页、草稿、题目 JSON、MCP 导入包和两种预览。局部修表时用 `--qids` / `--sections ... --skip-full-book` 验改动题，整册收口时再逐模块及合册运行 `audit_dataset.py --strict-deep`，要求 `flat_table=0`、`invalid_table=0`、`table_mismatch=0`，再核对原页与实际显示。
   - **表格与配图去重**。表格与 `vec_` 图并存时生成画廊目视核实。重复数据保留原生表，互补的作图网格与数据表可并存并标 `_meta.allow_pipe_plus_vec=True`。茎叶图按原页恢复分行和图例。删除 `unused_figs` 前必须目视确认，防止误删漏挂的原生解析统计图。
   - **漏表与图位**。查空格对齐的 x、y 数值行和「完成下表」却无表的题。核对浮动图锚点，避免插图打断句子或割裂小问编号。逐图对照学生版的坐标轴、刻度与已知线，图注不得暴露文件名。
   - 图片节点按原排版 `<wp:extent>` 或 3x 比例写入逻辑 `width`（宽 `84px–440px`、高 `≤ 250px`），兼顾高清像素与正常阅读比例；
   - 解析/合册完毕后**固定执行** `scripts/enhance_figures.py` 高清化修复（**透明底 `RGBA`/`LA`/Palette PNG 必须先白底 `alpha_composite`，严禁直接 `.convert("RGB")` 变黑方块！** PDF 扫描/裁图用默认参数，DOCX 原生位图用 `--target-min-edge 360 --max-scale 2.0 --force`）；并生成高频重复图联系表由 AI 目视剔除卡通头像/感叹号/图钉/QR 框等装饰图标。
4. **先审目录与核对台、14 维硬门禁 + 真实 KaTeX 引擎校验、问题必须主动显式提示，再干跑后入库**：
   - **题型/答案契约与强制 AI 语义复核铁律（严禁纯靠规则提取答案！）**：多小问 `(a)/(b)` 与嵌套 `(i)/(ii)`（含同行内联写法）必须 1-to-1 拆入 `exercise.item_list[]`（公共题干放 `content`），严禁捆绑或被吞进 `analysis`（尤其教师版多栏交错工作纸需对照 3x PDF 核对真实题数与小问数，杜绝漏题/串答/空 `$$`）；简答题 `answer` 只能放该小问干净完整、无前导 `=`、无推导过程、无 `設.../∵...` 前提句、无 `評分標準/1A/(5)` 评分泄露的最终结果，`analysis` 保留完整推导；**凡从 `Marking`/`TE`/`Sol` 推导的简答题答案，必须在规则初提后导出 `(stem, answer, analysis)` 由 AI 模型逐条语义复核**（重点检查多值设问如 `求 a 及 b`、多句结论、漏项与截断）并写入 `books/<book_id>/answer_overrides.json`；全书 `olepreview`/`.wmf.png` 必须画廊目视，凡公式截图一律替换为原位行内 LaTeX。
   - **证明题与理由题**按[分小问答案契约](.agents/skills/textbook-entry/references/mcp-and-schema-guide.md#proof-answers)复核。纯证明在同一小问有完整证明时写「證明見解析。」。混合题保留所求结果，判断题保留结论并在需要时加「理由見解析。」。禁止指向空白、占位、仅复述结论或别的小问。
   - **两级校对门禁与主动提示铁律（区分小批增量修复与整册收口，严禁静默遗留）**：
     - **小批增量修复阶段（如单批修复 10–30 题）**：将每轮验收收缩到改动题与受影响模块——先逐题核原卷，再用 `scripts/audit_dataset.py --workspace workspaces/<book_id> --qids <id1,id2,...> --strict-deep`（或 `--qids-file` / `--sections <mod> --skip-full-book`，自动只编译改动题的 KaTeX）与核对台抽检改动题；同册多批先合并落盘，**不要为了十几道题反复跑全册数千题的全量审计**。
     - **整册初建完成 / 多批收口 / 同步线上前（最终门禁）**：必须自行对全部模块与合册跑一次完整校对（`scripts/audit_dataset.py --strict-deep` 20 维门禁 + `scripts/check_katex.js` 真实 KaTeX 引擎全量编译 + 核对台/浏览器跨模块真实抽检题干、导语、选项、参考答案、解析、配图 6 要素对齐原页）。
     - 无论增量还是全量验收，遇到的**任何异常或未决问题**（`unsplit_2col`、`unsplit_subparts`、`swallowed_subpart_ana`、`leading_equals_ans`、`mark_or_rubric_ans`、`literal_empty_dollar`、`olepreview_imgs`、`ans_collisions`、缺图/`cue_no_fig`、`opt_placeholder`、`skip_no_sol`、`pipe_table_plus_vec`、`pua`、`broken_$`、`katex_errors`、原卷缺答案 `NO_SOURCE_ANSWER`、`VECTOR_DRAWING_CHECK`、黑图/`dark_figs`、装饰图标、跨页重复裁图、`Wrong Answer Feedback` 泄露、多选比例异常等），**必须在当次汇报中主动显式列出数量、受影响 ID/模块、根因与处理状态**，坚决反对藏着掖着等用户截图发现！
   - 全新章节版本入库前必须先向用户输出「学科 + 完整章节目录」确认（顶层版本名已含册次时，下级章节严禁再重复 `1A`/`1B`/`2B`/`_E`/`_S_E` 或套娃目录名）；
   - 必须在 `review-app` 三栏联动核对台（`http://127.0.0.1:5501/`）与 `scripts/audit_dataset.py` 全量硬门禁（`gaps=0`、`stubs=0`、`bad_markers=0`、`empty_sq=0`、`missing_files=0`、`unused_figs=0`、`dark_figs=0`、`waf_leaks=0`、`bare_pct_latex=0`、`unsplit_2col=0`、`ans_collisions=0`、`opt_placeholder=0`、`skip_no_sol=0`、`pua=0`、`broken_$=0`、`em_$=0`、`pipe_latex=0`、`hdr_leaks=0`、`flat_stem_leaf=0`、`katex_errors=0`、`mcp_import` 数量一致）通过后，先不带 `--execute` 干跑 `scripts/sync_to_online.py` 核对计划，再执行 `--execute` 正式写入线上 MCP 并确认 `online == local, missing_map == 0`。
5. **代码复用与统一步落盘**：复用 `scripts/` 公共工具（`weixue_builder.sync_book_outputs`、`audit_dataset.py`、`check_katex.js`）与 `books/1A/`、`books/2B_TR/` 参考配方；不将一次性调试脚本留在仓库根目录，临时产物与同步状态统一写入 `workspaces/<book_id>/`。
