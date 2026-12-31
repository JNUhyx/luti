"""Offline regression cases. No catalog, upload, or sync calls."""
import unittest
from copy import deepcopy

from ai_review import cases
from compare import compare, inspect_structure
from sync_to_online import build_update_payload, business_number


def question(*rows):
    items = []
    for index, (label, parent, key) in enumerate(rows, 1):
        part = dict(sort=index, label=label, type_code='short_answer', text=[{'text': 'x'}])
        if key:
            part.update(type_code='question_stem', item_key=key, text=[])
        if parent:
            part['parent_key'] = parent
        items.append(part)
    return dict(id='Q', type='structured', exercise=dict(
        type='structured', item_list=items, title='', tag=[dict(subject_id=9, tag_node_ids=[2140])],
        business_title_map=[dict(subject_id=9, title='02')]))


class StructureTest(unittest.TestCase):
    def setUp(self):
        self.q = question(('(a)', None, 'A'), ('(i)', 'A', 'B'), ('(1)', 'B', None),
                          ('(ii)', 'A', 'C'), ('(1)', 'C', None), ('(b)', None, None))
        self.items = self.q['exercise']['item_list']

    def test_restart_and_single_descendant(self):
        paths, errors = inspect_structure(self.items)
        self.assertFalse(errors)
        self.assertEqual(paths[2:5], ['(a)(i)(1)', '(a)(ii)', '(a)(ii)(1)'])

    def test_invalid(self):
        for index, change in [(5, dict(parent_key='B')), (0, dict(parent_key='A')),
                              (0, dict(label='')), (1, dict(answer=[])),
                              (2, dict(type_code='question_stem', item_key='D')),
                              (3, dict(label='(i)')), (2, dict(material_keys=['missing'])),
                              (4, dict(sort=9)), (3, dict(item_key='B'))]:
            with self.subTest(change=change):
                items = deepcopy(self.items)
                items[index].update(change)
                self.assertTrue(inspect_structure(items)[1])

    def test_material_inherited(self):
        self.items[0]['material_keys'] = ['M']
        self.items.insert(0, dict(item_key='M', type_code='material', text=[{'text': 'x'}]))
        for i, item in enumerate(self.items, 1):
            item['sort'] = i
        self.assertFalse(inspect_structure(self.items)[1])

    def test_review_scope(self):
        old = dict(items=[dict(id='Q', type='short_answer', exercise=dict(item_list=[self.items[-1]]))])
        plain = deepcopy(old)
        plain['items'][0]['content'] = plain['items'][0]['exercise']['item_list'][0].pop('text')
        plain['items'][0]['exercise']['item_list'][0]['text'] = []
        self.assertFalse(list(cases(old, plain)))
        self.assertFalse(compare(old, plain, 'B')[2])
        plain['items'][0]['exercise']['item_list'].append(self.items[-1])
        self.assertFalse(list(cases(old, plain)))
        self.assertTrue(compare(old, plain, 'B')[2])
        new = dict(items=[self.q])
        self.assertEqual(list(cases(old, new))[0]['mode'], 'split')
        self.assertFalse(list(cases(new, new)))
        changed = deepcopy(new)
        changed['items'][0]['exercise']['item_list'][0]['search_text'] = 'metadata'
        self.assertFalse(list(cases(new, changed)))
        changed['items'][0]['exercise']['item_list'][0]['label'] = '(x)'
        self.assertEqual(list(cases(new, changed))[0]['mode'], 'group')

    def test_existing_numbering(self):
        self.assertEqual(business_number({'_meta': {'qnum': 2}}), '02')
        self.assertEqual(business_number({'_meta': {'seq': '02A'}}), '02A')
        old = dict(type='structured', exercise=dict(type_id=16, tag=[
            dict(subject_id=9, tag_node_ids=[2140, 5520])], item_list=[
                dict(id=i, type_code=s['type_code'], label=s['label'], parent_id=p)
                for i, (s, p) in enumerate(zip(self.items, [0, 1, 2, 1, 4, 0]), 1)]))
        ex = build_update_payload(1, old, self.q, 9)['exercise']
        self.assertEqual(ex['type_id'], 16)
        self.assertEqual(ex['tag'][0]['tag_node_ids'], [2140, 5520])
        self.assertNotIn('answer', ex['item_list'][0])
        self.assertEqual(ex['item_list'][4]['parent_key'], 'C')
        old['exercise']['item_list'][4]['parent_id'] = 2
        with self.assertRaises(ValueError):
            build_update_payload(1, old, self.q, 9)


    def test_empty_content_multi_sa_to_structured(self):
        old = dict(items=[dict(id='Q2', type='short_answer', content=[], exercise=dict(
            type='short_answer', item_list=[
                dict(sort=1, type_code='short_answer', text=[{'text': '(a) first'}], answer=[], analysis=[]),
                dict(sort=2, type_code='short_answer', text=[{'text': '(b) second'}], answer=[], analysis=[]),
            ]))])
        good = dict(items=[dict(id='Q2', type='structured', content=[], exercise=dict(
            type='structured', item_list=[
                dict(sort=1, type_code='short_answer', label='(a)', text=[{'text': 'first'}], answer=[], analysis=[]),
                dict(sort=2, type_code='short_answer', label='(b)', text=[{'text': 'second'}], answer=[], analysis=[]),
            ]))])
        counts, _, errors = compare(old, good, 'B')
        self.assertFalse(errors)
        self.assertEqual(counts['无公共素材多问转结构题'], 1)
        bad_flat = deepcopy(old)
        bad_flat['items'][0]['content'] = [{'text': '(a) first'}, {'text': '(b) second'}]
        for it in bad_flat['items'][0]['exercise']['item_list']:
            it['text'] = []
        self.assertTrue(compare(old, bad_flat, 'B')[2])


if __name__ == '__main__':
    unittest.main()
