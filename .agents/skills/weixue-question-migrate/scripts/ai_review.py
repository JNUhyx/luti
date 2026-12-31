"""Prepare side-by-side evidence and validate decisions made by the reviewing AI."""
import argparse
import hashlib
import json
from pathlib import Path
from compare import load, leaves, compare, inspect_structure, visible


def digest(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False,
                                     separators=(',', ':')).encode()).hexdigest()


def review_content(q):
    fields = ('sort', 'type_code', 'item_key', 'parent_key', 'label', 'material_keys', 'blanks')
    return visible(q), [[row.get(k) for k in fields] for row in q['exercise']['item_list']]


def cases(before, after):
    for old, new in zip(before['items'], after['items']):
        if new['type'] != 'structured':
            continue
        items = new['exercise']['item_list']
        if old['type'] == 'structured' and review_content(old) == review_content(new):
            continue
        mode = 'split' if len(leaves(old)) != len(leaves(new)) else 'group'
        yield dict(id=new['id'], mode=mode, fingerprint=digest([old, new]),
                   paths=inspect_structure(items)[0],
                   before=old, after=new)


def check(tasks, records):
    by_id = {r['id']: r for r in records}
    if len(by_id) != len(records) or set(by_id) != {t['id'] for t in tasks}:
        raise ValueError('复核记录重复、缺题或含多余 ID，请重新核对清单')
    blocked = []
    for task in tasks:
        r = by_id[task['id']]
        fields = ['evidence']
        if task['mode'] == 'split':
            fields += ['answer_mapping', 'second_check']
        if (r.get('fingerprint') != task['fingerprint'] or r.get('decision') != 'pass'
                or any(not isinstance(r.get(k), str) or not r[k].strip() for k in fields)):
            blocked.append(task['id'])
    return blocked


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('mode', choices=['prepare', 'check'])
    for name in ('book', 'before', 'after', 'folder'):
        p.add_argument(name)
    args = p.parse_args()
    old, new = load(args.before), load(args.after)
    _, _, errors = compare(old, new, args.book)
    tasks = list(cases(old, new))
    folder = Path(args.folder)
    records = folder / 'decisions.json'
    print('需审大题', len(tasks), '其中作答数变化', sum(t['mode']=='split' for t in tasks))
    if args.mode == 'prepare':
        folder.mkdir(parents=True, exist_ok=False)
        with (folder / 'pairs.jsonl').open('x', encoding='utf8') as f:
            for t in tasks:
                print(json.dumps(t, ensure_ascii=False), file=f)
        rows = [dict(id=t['id'], fingerprint=t['fingerprint'], mode=t['mode'],
                     decision='pending', evidence='', answer_mapping='', second_check='') for t in tasks]
        records.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding='utf8')
        print('只生成待审材料，未判定通过')
        return 0
    blocked = check(tasks, load(records))
    print('未通过或内容已变化', len(blocked), blocked)
    print('静态差异', len(errors), errors)
    return int(bool(errors or blocked))


if __name__ == '__main__':
    raise SystemExit(main())
