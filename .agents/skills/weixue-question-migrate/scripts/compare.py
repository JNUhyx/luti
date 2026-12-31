"""Read-only migration comparison and local review links for Weixue full books."""
import argparse
import json
from collections import Counter
from pathlib import Path
from urllib.parse import urlencode
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[4] / 'scripts'))
from structured_items import inspect_structure


def load(path):
    return json.loads(Path(path).read_text(encoding='utf-8-sig'))


def leaves(q):
    return [i for i in q['exercise']['item_list']
            if i['type_code'] not in ('question_stem', 'material')]


def normalized(x):
    if isinstance(x, list):
        return [normalized(i) for i in x]
    if isinstance(x, dict):
        return {k: normalized(v) for k, v in x.items()
                if k != 'displayMode' or x.get('_type') != 'latexFormula'}
    return x


def assets(x):
    if isinstance(x, list):
        for i in x:
            yield from assets(i)
    elif isinstance(x, dict):
        kind = x.get('_type')
        if kind in ('image', 'latexFormula', 'table'):
            yield (kind, x.get('src', x.get('latex', '')))
        for v in x.values():
            yield from assets(v)


def visible(q):
    return [q.get('content', []), [
        [i.get('text'), i.get('answer'), i.get('analysis'),
         [o.get('text') for o in i.get('options', [])]]
        for i in q['exercise']['item_list']]]


def compare(old, new, book):
    for data in (old, new):
        if data.get('book_id') and data['book_id'] != book:
            raise ValueError('Book ID mismatch')
    a, b = old['items'], new['items']
    ids = [q['id'] for q in a]
    if not ids or len(set(ids)) != len(ids) or ids != [q['id'] for q in b]:
        raise ValueError('Empty book, duplicate IDs, or changed ID order')
    counts, rows, errors = Counter(), [], []
    for before, after in zip(a, b):
        qid = before['id']
        x, y = leaves(before), leaves(after)
        c, d = before.get('content', []), after.get('content', [])
        problems = []
        if before['type'] == 'structured' and after['type'] != 'structured':
            problems.append('结构题意外降级')
        if Counter(assets(visible(before))) != Counter(assets(visible(after))):
            problems.append('图片、公式或表格数量变动')
        if c and normalized(c) != normalized(d):
            problems.append('原公共素材变动')
        if after['type'] == 'short_answer' and not d:
            problems.append('简答题题面为空')
        if not c and d and after['type'] == 'short_answer':
            expected = [block for i in x for block in i['text']]
            if normalized(d) != normalized(expected) or any(i['text'] for i in y):
                problems.append('题面移动不一致')
            if len(x) > 1:
                problems.append('无公共素材多问简答未转结构题')
                action = '多问题面移入 content'
            else:
                action = '单问题面移入 content'
        elif after['type'] == 'structured':
            items = after['exercise']['item_list']
            _, issues = inspect_structure(items)
            problems.extend(issues)
            all_flat_sa = all(i['type_code'] == 'short_answer' for i in items)
            if len(x) != len(y):
                action = '结构题分拆'
            elif before['type'] == 'short_answer' and not c and len(x) >= 2 and all_flat_sa:
                action = '无公共素材多问转结构题'
                if d:
                    problems.append('无公共素材多问结构题 content 非空')
            else:
                action = '结构题分组'
                if before['type'] == 'short_answer' and all_flat_sa:
                    problems.append('无分组或素材的单层简答题')
            if after['exercise'].get('type') != 'structured':
                problems.append('结构题内外类型不一致')
        else:
            action = '保留公共材料' if c else '其他'
        if len(x) == len(y):
            for i, j in zip(x, y):
                if any(normalized(i.get(k)) != normalized(j.get(k)) for k in ('answer', 'analysis')):
                    problems.append('答案或解析变动')
                if [o.get('is_right') for o in i.get('options', [])] != [o.get('is_right') for o in j.get('options', [])]:
                    problems.append('选项正误变动')
        elif len(y) < len(x) or after['type'] != 'structured':
            problems.append('作答数异常')
        if problems:
            errors.append((qid, sorted(set(problems))))
        counts[action] += 1
        title = before['exercise'].get('title') or before.get('_meta', {}).get('review_title') or qid
        url = 'http://127.0.0.1:5501/?' + urlencode({'doc': book + '_full', 'q': qid})
        rows.append((action, f"- [{qid}]({url}) · {title} · 作答 {len(x)} → {len(y)}"))
    return counts, rows, errors


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for k in ('book', 'before', 'after', 'report'):
        p.add_argument(k)
    args = p.parse_args()
    counts, rows, errors = compare(load(args.before), load(args.after), args.book)
    lines = ['# ' + args.book + ' 迁移对照', '', '链接打开当前核对台。分组题干不计作答。分拆后的答案需逐问核实。', '']
    for action, n in counts.items():
        lines.append(f'- {action} · {n} 题')
    lines += ['', '## 需排查的字段差异', '']
    lines += [f"- {k} · {'、'.join(v)}" for k, v in errors] or ['未发现脚本检查范围内的异常。']
    for action in sorted(counts, key=lambda k: (not k.startswith('结构题'), counts[k])):
        lines += ['', '## ' + action, '']
        lines += [s for k, s in rows if k == action]
    with Path(args.report).open('x', encoding='utf-8') as f:
        f.write('\n'.join(lines) + '\n')
    print(dict(counts), 'flags', len(errors), errors[:5])
    return int(bool(errors))


if __name__ == '__main__':
    raise SystemExit(main())
