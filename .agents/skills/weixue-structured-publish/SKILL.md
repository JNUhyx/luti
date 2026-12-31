---
name: weixue-structured-publish
description: 上线威学已审核的结构转换版教材，支持干跑、断点续传、核验线上 ID 回写和补登现有 Excel 上线台账。适用于“上线某册”“续传结构版”“核验回写并更新台账”。不负责录题、转换、覆盖已有题或仅字段版上传。
---

# 威学结构版上线

仅处理用户指定的已审核教材。承接本仓库必修数学（学科 9）的结构转换版。用户只要说明或核查时不提交，干跑也会上传图片。只指定干跑就停在计划。用户已授权上线且目录已确认、检查通过时，继续完成正式导入、核验与台账登记。

## 确认版本

1. 在仓库根目录读取 AGENTS.md、录题技能、08-教材录题与章节标签规范.md、录题技能的 references/mcp-and-schema-guide.md 和 [上线问题及恢复步骤](references/recovery.md)。保留其他正在审核的书、原版、仅字段版及浏览器缓存。
2. 从 workspaces/manifest.json 按书号、sourceBookId、defaultDatasetId 和 itemsUrl 定位唯一「简答题字段调整＋结构题分组」卡片。书号根目录或独立副本均可能是结构版。核对卡片与数据集标签、buildId、实际目录、全册、模块、MCP 包及题号。未转换、审核中、含未决项或无法唯一匹配时停止并报告。不要仅凭书名、目录名、结构题数量判定。缺少转换时另走 $weixue-question-migrate。
3. 检查分组与拆分复核记录。打开 http://127.0.0.1:5501/?doc=实际数据集ID 跨模块抽检题干、导语、选项、参考答案、解析及配图，核对原页和完整编号。只对转换涉及的结构题做 AI 复核，不为补分重读教材。新章节版本先展示学科和完整目录，取得用户确认后才可建目录。

## 执行

加载工作区依赖并将本次返回的捆绑 Node 可执行文件绝对路径写入 PowerShell 环境变量 WEIXUE_NODE。若依赖目录不在其上一级的 node_modules，另设 WEIXUE_NODE_MODULES。使用仓库 review-app 的 Ajv 8 校验线上格式。使用 Python 3.11 以上。把 BOOK 替换为用户指定书号。通过下列入口调用 scripts/sync_to_online.py，不单独重复执行底层命令。

```powershell
$publish = '.agents/skills/weixue-structured-publish/scripts/publish.py'
py -3 -X utf8 $publish --book BOOK
```

干跑执行全模块和合册严格审计、真实 KaTeX、目录核对、图片上传、线上实时题型与导入 schema 校验。只有目录确需创建且已确认时才在干跑追加 `--ensure-catalog`。核对学科、章节版本、结构版构建标识、目录、图片、首题、保留数和新增数。底层 updates 是匹配数，本流程跳过已有题，只新增。重分配必须为零。任何异常按数量、模块、ID、根因和处理状态报告，修正后重新干跑。

```powershell
py -3 -X utf8 $publish --book BOOK --execute
```

执行前检查干跑成功及审核状态未变化。不同教材可在多个会话同时干跑、上传和核验。同一教材按 sourceBookId（缺省用卡片 ID）独立加锁，书号与结构版别名共用锁，禁止重复启动。同册结构版注册也使用此锁。创建共享目录标签、写入 manifest 和更新 Excel 时各自短暂排队，进程结束自动释放，无需删除锁文件。自动核对计划和文件指纹，优先用一题结构题验证线上类型、章节、标号和父子关系，再每批最多 50 题。保留任务回执。不得跨版本复用缓存或改写旧题 ID。

## 核验与登记

正常执行会自动完成以下步骤。仅当题目已入库且需要重验或补登时使用下列命令。它只读取线上，验证通过后可能更新本地台账。

```powershell
py -3 -X utf8 $publish --book BOOK --verify-only
```

- 验证任务回执与线上 ID 逐题一致，online == local、missing_map == 0、无重复。检查结构版 sync/online_id_map.json、全册、所有模块的 online_id / online_cv_id / online_chapter_id 和卡片计数。回读全部结构题层级及各模块详情样例。
- 只更新仓库现有 outputs/5A_TR_409/威学题库上线台账.xlsx。该路径是跨册共用台账。保留原记录，追加上线台账、模块核验、题目映射。相同书号、章节版本及构建重复运行不重复登记。历史冲突、缺文件或占用时保留原件，说明入库和台账各自状态。禁止另建同名空账。
- 回报实际书号、构建、章节版本 ID、首题、批次、总数、回写与异常，附台账绝对路径和结构版映射文件。未核验通过不宣称完成。
