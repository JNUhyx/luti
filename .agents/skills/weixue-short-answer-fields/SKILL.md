---
name: weixue-short-answer-fields
description: 仅对已录题库中的普通简答题做本地字段调整，保留本地题型、小问数量、编号、合并关系、答案和解析。用于用户要求简答题仍为简答题、只改 content 和 text 存放方式、不要转结构题或不要按外部小题规则拆分的场景。
---

# 仅调整简答题字段

此模式固定保留题型。需要恢复分组时另选「简答题字段调整＋结构题分组」并使用 $weixue-question-migrate。

从工程根目录工作。使用本技能自带的 scripts/convert.py，Python 3.11 及以上，仅依赖标准库。只输出独立本地副本。禁止调用线上题库、同步脚本、后台编号、外部判题、自动重拆或结构题迁移脚本。外部模板只用于核实字段含义。

## 选择输入

查 workspaces/manifest.json 中对应的全册 itemsUrl 和各模块，使用原版数据。若有两个版本，以没有 versionLabel 的原版为准。5A_TR 已迁移，原版在 workspaces/5A_TR/review_0115_v2/original。分组版的 structured 不会反转成简答题。原版不明确时检查备份、题型分布和构建号，避免以新版代替原版。确认同目录下全册及直接子目录模块和本地导入包对应。忽略 _online、sync 和线上缓存。

## 执行

将 ORIGINAL 替换为包含 full_book_items.json 的原版目录，OUTPUT 替换成 workspaces 下一个全新目录。副本共用原图片和原页路径，保留原工作区。

~~~powershell
python .agents/skills/weixue-short-answer-fields/scripts/convert.py ORIGINAL OUTPUT
python scripts/audit_dataset.py --workspace OUTPUT --strict-deep
~~~

- 以本地 item_list 为准，简答题保持 short_answer。保留每条小问的顺序、sort、ID、原始编号和原有合并方式。含多级编号也不拆，不建容器，不补编号和评分字段。所有其他题型完整保留。
- 已有 content 时保留它和每条 text，图片、公式和原生表格也算素材。content 为 [] 时，把全部 text 的富文本块按小问顺序原样移至 content，逐条 text 置 []。不合成文本，不改原图、表格和公式。
- exercise.title 置空，原标题保存在本地 _meta.review_title。去除简答小问 text_is_rich，移动题面时去除随旧 text 失效的 plain_text 和 search_text。若依赖这些字段搜索，需另核对搜索结果。保持答案、解析、标签和全部其他业务字段。同步调整已有的本地导入包副本，禁止上传。
- 源文件只读，转换时不改清单、浏览器缓存、原配方或备份。已有目录拒绝覆盖。若混合题型、标题冲突、空小问题面无法搬移、块键冲突或数据不对应，先报告题号并检查源记录。失败目录不作为成品。

## 验收

核实 verification.json 的 verified 为 true，检查各模块、导入包是否齐全。脚本对每题反向复原并深比较，按 ID 验证模块与全册，记录输入输出 SHA-256。changes.json 记录每道简答题的动作及原始小问块数。无导入包时只生成已有文件的副本并报告缺项。

抽查单问、无公共素材多问、有公共图表及保留合并的小问。检查所有搬移的多问题是否有清楚的原编号，缺失时列出 ID，保留原文。区分存储内容一致、页面呈现变化和原数据质量问题。列出严格检查异常，不通过改答案或重新拆题来消除告警。交付副本、变更统计、报告和限制。此模式不做线上兼容性承诺。

## 按需添加网页入口

用户要求网页对照时，验证通过后运行 python .agents/skills/weixue-short-answer-fields/scripts/register_fields.py BOOK OUTPUT。使用原书号及已验证的输出目录。只在本地清单追加「仅调整简答题字段」入口，保留原版和分组版。验证筛选与同题切换。
