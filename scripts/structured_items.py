"""Local flat structured items. Online response IDs are only used for matching."""
from collections import Counter

CONTAINERS = {'question_stem', 'material'}
FORBIDDEN = {'answer', 'analysis', 'options', 'blanks', 'instruction',
             'full_score', 'marking_points'}


def inspect_structure(items):
    """Return complete label paths and issues, walking open stems in print order."""
    paths, errors, stack = [], [], []
    seen, labels, materials = set(), set(), set()
    descendants, users = Counter(), Counter()
    inherited = {None: set()}
    prefixes = {None: ''}
    for pos, item in enumerate(items, 1):
        def flag(message):
            errors.append(f'#{pos} {message}')

        kind = item.get('type_code')
        key = item.get('item_key')
        parent = item.get('parent_key') or None
        label = item.get('label', '')
        if not isinstance(label, str) or len(label) > 10:
            flag('标号无效')
            label = ''
        label = label.strip()
        if item.get('sort') != pos:
            flag('sort 不连续')
        if 'parent_id' in item or 'material_item_ids' in item:
            flag('本地条目混入线上关联 ID')
        if parent and parent not in stack:
            flag('父级缺失或分组不连续')
            parent = None
        while stack and stack[-1] != parent:
            stack.pop()
        if len(stack) > 2 or (kind == 'question_stem' and len(stack) >= 2):
            flag('超过三级标号或两层容器')
        path = prefixes[parent] + label
        paths.append(path)
        if label:
            if (prefixes[parent], label) in labels:
                flag('同级标号重复')
            labels.add((prefixes[parent], label))
        refs = item.get('material_keys', [])
        if not isinstance(refs, list) or not all(isinstance(r, str) for r in refs):
            flag('素材引用格式错误')
            refs = []
        if not set(refs) <= materials or len(set(refs)) != len(refs):
            flag('素材引用重复或未指向前置素材')
        effective = inherited[parent].union(refs)
        text = item.get('text')
        if not isinstance(text, list) or (not text and not (kind == 'question_stem' and label)):
            flag('正文缺失')
        if kind in CONTAINERS:
            if FORBIDDEN.intersection(item):
                flag('容器含作答字段')
            if not isinstance(key, str) or not key.strip() or key in seen:
                flag('容器键为空或重复')
                continue
            seen.add(key)
            if kind == 'material':
                if parent or 'label' in item or 'material_keys' in item:
                    flag('中间素材必须无标号且独立于分组')
                materials.add(key)
            else:
                prefixes[key] = path
                inherited[key] = effective
                stack.append(key)
        else:
            if kind not in {'short_answer', 'single_choice', 'multiple_choice', 'fill_blank'}:
                flag('未知作答类型')
            descendants.update(stack)
            users.update(effective)
    for key in sorted(seen - materials):
        if not descendants[key]:
            errors.append(f'{key} 缺少后代作答问')
    for key in sorted(materials):
        if users[key] < 2:
            errors.append(f'{key} 共享素材不足两问使用')
    return paths, errors


def match_existing(items, online):
    """Only reuse IDs when labels, types and direct parent positions agree."""
    _, errors = inspect_structure(items)
    if errors or len(items) != len(online) or len({s.get('id') for s in online}) != len(online):
        raise ValueError(f'结构题条目不匹配，禁止按位置复用 ID: {errors}')
    ids = {}
    for item, old in zip(items, online):
        parent = item.get('parent_key')
        if (not old.get('id') or old.get('type_code') != item['type_code']
                or (old.get('label') or '') != (item.get('label') or '')
                or (old.get('parent_id') or 0) != (ids[parent] if parent else 0)):
            raise ValueError(f"结构题第 {item['sort']} 项的类型、标号或父级不匹配")
        if item['type_code'] in CONTAINERS:
            ids[item['item_key']] = old['id']
        if {ids[k] for k in item.get('material_keys', [])} != set(old.get('material_item_ids') or []):
            raise ValueError(f"结构题第 {item['sort']} 项素材引用不匹配")
