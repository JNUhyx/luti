"""Offline field migration. Never writes into a source dataset."""
import argparse
import copy
import hashlib
import json
from collections import Counter
from pathlib import Path

SA = 'short_answer'


def require(ok, message):
    if not ok:
        raise ValueError(message)


def read(path):
    return json.loads(path.read_bytes())


def save(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('x', encoding='utf8') as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)


def digest(path):
    with path.open('rb') as f:
        return hashlib.file_digest(f, 'sha256').hexdigest()


def parts(q):
    return q['exercise']['item_list']


def core(q):
    return (q['type'], q['content'], [
        (i['type_code'], i.get('sort'), i['text'], i.get('answer'), i.get('analysis'))
        for i in parts(q)
    ])


def migrate(q, local, key):
    if q.get('type') != SA:
        return q, None
    ex = q['exercise']
    rows = parts(q)
    require(ex.get('type', SA) == SA and rows and all(
        i['type_code'] == SA and isinstance(i['text'], list) for i in rows
    ) and isinstance(q['content'], list), key + ' 简答题字段或题型混杂')
    moved = not q['content']
    new = copy.deepcopy(q)
    target = new['exercise']
    title = ex.get('title', '')
    if local and title:
        meta = new.setdefault('_meta', {})
        require(meta.get('review_title', title) == title, key + ' 原标题冲突')
        meta['review_title'] = title
    target['title'] = ''
    if moved:
        require(all(i['text'] for i in rows), key + ' 缺小问题面，不能自动移动')
        new['content'] = [b for i in parts(new) for b in i['text']]
        keys = [b['_key'] for b in new['content'] if b.get('_key')]
        require(len(set(keys)) == len(keys), key + ' 题面块键重复')
    for i in parts(new):
        i.pop('text_is_rich', None)
        if moved:
            i['text'] = []
            for field in ('plain_text', 'search_text'):
                i.pop(field, None)
    return new, ('move' if moved else 'keep')


def verify(old, new, local, key):
    # Reconstruct the input using only permitted differences. Compare all other fields.
    if old['type'] != SA:
        require(old == new, key + ' 非简答题发生变化')
        return
    require(new['exercise']['title'] == '' and new['content'], key)
    check = copy.deepcopy(new)
    before = parts(old)
    require(len(before) == len(parts(check)), key)
    if local and old['exercise'].get('title'):
        require(check['_meta']['review_title'] == old['exercise']['title'], key)
        if 'review_title' not in old.get('_meta', {}):
            del check['_meta']['review_title']
        if '_meta' not in old and not check['_meta']:
            del check['_meta']
    if 'title' in old['exercise']:
        check['exercise']['title'] = old['exercise']['title']
    else:
        del check['exercise']['title']
    offset = 0
    for a, b in zip(before, parts(check)):
        fields = ['text_is_rich']
        if not old['content']:
            require(b['text'] == [], key)
            end = offset + len(a['text'])
            b['text'] = check['content'][offset:end]
            offset = end
            fields += ['plain_text', 'search_text']
        for f in fields:
            require(f not in b, key)
            if f in a:
                b[f] = a[f]
    if not old['content']:
        require(offset == len(check['content']), key)
        check['content'] = []
    require(old == check, key + ' 出现超出允许范围的差异')


def process(src, out, file, index, seen, changes):
    obj = read(src/file)
    pkg = file.with_name(file.name.replace('items.json', 'mcp_import.json'))
    pack = read(src/pkg) if (src/pkg).exists() else None
    rows = obj['items']
    if pack is not None:
        require(len(rows) == len(pack['list']), str(pkg))
    full = file.name == 'full_book_items.json'
    stats = Counter()
    for n, q in enumerate(rows):
        key = q['id']
        sig = hashlib.sha256(json.dumps(core(q), sort_keys=True).encode()).hexdigest()
        if full:
            require(key not in index, key)
            index[key] = sig
        else:
            require(index.get(key) == sig and key not in seen, key + ' 模块与全册不一致')
            seen.add(key)
        dest, mode = migrate(q, True, key)
        verify(q, dest, True, key)
        if pack is not None:
            rec = pack['list'][n]
            require(core(rec) == core(q) and rec.get('id', key) == key, key + ' 导入包不对应')
            result, _ = migrate(rec, False, key)
            verify(rec, result, False, key)
            require(core(result) == core(dest), key)
            pack['list'][n] = result
        if mode:
            stats[mode] += 1
            stats['parts'] += len(parts(q))
            stats['changed'] += int(q != dest)
            stats['titles'] += int(bool(q['exercise'].get('title')))
            stats['flags'] += sum('text_is_rich' in i for i in parts(q))
            if mode == 'move':
                stats['multi' if len(parts(q)) > 1 else 'single'] += 1
                stats['cached'] += sum('plain_text' in i or 'search_text' in i for i in parts(q))
            if full:
                changes.append(dict(id=key, action=mode, blocks=[len(i['text']) for i in parts(q)],
                                    changed=q != dest))
        else:
            stats['untouched'] += 1
        rows[n] = dest
    for path, value in [(file, obj), (pkg, pack)]:
        if value is not None:
            save(out/path, value)
            require(read(out/path) == value, str(path))
    return dict(stats, total=len(rows), package=pack is not None)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    src, out = args.source.resolve(), args.output.resolve()
    files = [Path('full_book_items.json')] + sorted(f.relative_to(src) for f in src.glob('*/items.json'))
    inputs = files + [f.with_name(f.name.replace('items.json', 'mcp_import.json')) for f in files]
    hashes = {str(f): digest(src/f) for f in inputs if (src/f).is_file()}
    out.mkdir(parents=True, exist_ok=False)
    index, seen, changes, summary = {}, set(), [], {}
    for f in files:
        summary[f.as_posix()] = process(src, out, f, index, seen, changes)
    require(len(files) == 1 or seen == set(index), '模块覆盖不完整')
    require(all(digest(src/f) == h for f,h in hashes.items()), '运行中源文件变化')
    save(out/'changes.json', changes)
    report = dict(source=str(src), source_sha256=hashes, datasets=summary,
                  output_sha256={f:digest(out/f) for f in hashes}, verified=True)
    save(out/'verification.json', report)
    print(summary['full_book_items.json'], 'modules', len(files)-1)


if __name__ == '__main__':
    main()
