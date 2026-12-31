"""Read-only source and semantic risk inventory, with question/page evidence."""
import argparse
import ast
import csv
import json
import re
from collections import Counter
from pathlib import Path

from audit_dataset import collect_images, extract_text as txt
from audit_docx_sources import scan_sources

ROOT = Path(__file__).resolve().parents[1]
SCORE = re.compile(r"(?i:\bfor (?:all |both |any |each )?correct(?:\s+(?:lines?|shaded region|feasible region))?\b|\b\d+ marks? for (?:any|each|correct)\b|評分標準|評分準則)|(?<![\w.])[1-5]\s?[AM]$") 
REASON = re.compile(r"converse of|(?:alt\.|same) segment|(?:corr\.|opp\.|int\.|ext\.|base|vert\.|alt\.)\s*(?:∠|\\angle)|(?:prop\. (?:of|to)|Pyth\. theorem|equal (?:arcs|chords)|tangent ⊥ radius|angles? at (?:the )?centre|∠\s*(?:sum|at centre|in semi)|radii\)|isos\. △|arcs prop|sin[e]? law|cosine law|intercept theorem)", re.I)
PLOT = re.compile(r"作[圖图]題.{0,8}(?:題解|解析)|(?:see|refer to) (?:the )?(?:graphical solution|diagram|figure|graph|drawing)|圖見解析", re.I)
CUE = re.compile(r"圖中所示|如圖所示|下圖所示|在圖中|图中所示|如图所示|下图所示|在图中|下圖顯示|如右圖|\b(?:in (?:the|each) (?:following )?(?:figure|diagram)|(?:figure|graph|diagram) (?:below|shows)|as shown (?:in|below|on)|following (?:figures?|diagrams?)|refer to (?:the )?(?:figure|diagram))\b", re.I)
LEAF = re.compile(r"幹葉圖|茎叶图|莖葉圖|[幹葉]\s*[(（]|stem[\s-]*(?:and|&)[\s-]*leaf|stem\s*\([^\n]+leaf",re.I)
PROOF = re.compile(r"\b(?:prove|show) that\b|求證|證明|证明",re.I)
QUESTION = re.compile(r"\b(?:explain (?:your|the) (?:answer|reason)|justify your answer|do you agree|is it (?:true|possible)|determine whether)\b|是否|解釋你的答案",re.I)
DIRECT = re.compile(r"(?:^|\b)(?:yes|no|true|false|agree[ds]?|disagree[ds]?|not|cannot|can|impossible|possible|correct|incorrect|valid|invalid|wrong|right|should|will)\b|[是否對错不]|見解析|see the analysis",re.I)
DRAW = re.compile(r"(?:\b(?:draw|sketch|plot|shade|graphically)\b|繪畫|畫出|作圖)",re.I)
GAP = re.compile(r"注意[，,]\s*[。.]|把\s*代入|當\s*\w*\s*的值增加時[，,]\s*的值減少|(?:[∵∴]\s*\n\s*){2,}|[∵∴]\s*$|(?:substitut(?:e|ing)|put)\s+into\s+\(|\\ne\s+q\b",re.I)
LEAK = re.compile(r"[∵∴]|\\(?:therefore|because)\b|設首項為|從圖可得|在\s*y\s*=.*繪畫水平線|T\s*\(\s*(?:1|n)\s*\)\s*=|g\s*\(x\)\s*=\s*f\s*\(|\b(?:from the (?:graph|figure),? we (?:can )?(?:get|have|obtain)|let the first term be|solution:|answer:|therefore[, ])",re.I)
START = re.compile(r"^(?:[（(](?:[a-z]|[ivx]+|\d+\s*(?:分|marks?))[）)]|[ivx]+\.|[a-z]\.|Q\d+|\d+[.)]|圖|图|表|∵|∴|下列|以下|=|\\(?:therefore|because)|(?:part|section|figure|table|question|solution|example|note|answer|hint|level)\b)",re.I)


def images(obj):
    result = []
    collect_images(obj, result)
    return result


def hard_break(a, b):
    for block in (a,b):
        if (block.get('_type') != 'block' or block.get('style','normal') != 'normal'
                or block.get('listItem') or block.get('markDefs')):
            return False
        if any(c.get('_type') not in ('span','latexFormula') or c.get('displayMode') in ('block',True)
               or r'\begin' in c.get('latex','') for c in block.get('children',[])):
            return False
    left, right = txt(a).strip(), txt(b).strip()
    if not left or not right or START.match(right) or re.search(r'[.。？！?!：:；;=）)\]】]$', left):
        return False
    if START.match(left) and (right.endswith((';','；',',')) or re.search(r'\b(?:find|that|following)$',left,re.I)):
        return False
    return bool(re.search('[，、\u3400-\u9fff]$',left) or
                (re.search(r'\b[a-zA-Z]{3,}\b',left) and re.match(r'[a-z]{2,}\b',right)))


def formula_nodes(value):
    if isinstance(value, list):
        for child in value:
            yield from formula_nodes(child)
    elif isinstance(value, dict):
        if value.get('_type') == 'latexFormula':
            yield value.get('latex') or ''
        else:
            for child in value.values():
                yield from formula_nodes(child)


def sequence_risks(records):
    """Review candidates only. Numbering can restart between printed sections."""
    last = {}
    for q in records:
        m = q.get('_meta', {})
        key = (m.get('source_key'), m.get('section_key'), m.get('printed_section'))
        number = m.get('printed_number')
        stem = [q.get('content'), [s.get('text') for s in q['exercise']['item_list']]]
        pics = set(images(stem))
        if key in last and any(key):
            prev, prior, urls = last[key]
            if isinstance(number, int) and isinstance(prior, int) and number != prior + 1:
                yield q['id'], '2.sequence', 0, f'核实印刷序号 {prev} #{prior} → #{number}，排除另起题组'
            for src in sorted(pics & urls):
                yield q['id'], '5.adjacent', 0, f'与相邻题 {prev} 共图，核对导语及图号 {Path(src).name}'
        last[key] = q['id'], number, pics


def inspect_item(q, kept=()):
    common = q.get('content') or []
    parts = q['exercise']['item_list']
    graded = [s for s in parts if s.get('type_code') != 'question_stem']
    stems = [common]+[s.get('text') or [] for s in parts]
    prompt = txt(stems).strip()
    for formula in formula_nodes([common, parts]):
        if re.search(r'\\langle\s*\\rangle|\\(?:d?frac|tfrac|sqrt)\s*\{\s*\}|\\(?:d?frac|tfrac)\s*\{[^{}]*\}\s*\{\s*\}|\\ne\s+q\b', formula):
            yield '7.template',0,'检查空公式模板或断裂命令 '+formula[:90]
    if re.search(r'(?m)^\s*\d{1,3}\.\s+(?:Solve|Find|Prove|Determine|Calculate|In the figure)\b',prompt,re.I):
        yield '2.number',0,'题干中出现印刷题号与独立指令，核对原页及邻题'
    options = [o.get('text',[]) for s in parts for o in s.get('options') or []]
    urls = images(stems+options)
    if len(graded)>1:
        if len(images(common))>=2 and not images(stems[1:]):
            yield '3.shared_stack',0,'公共素材多图，小问无图'
        if len(images(graded[0].get('analysis')))>=2 and not images([i.get('analysis') for i in graded[1:]]):
            yield '3.solution_stack',0,'解析多图集中在首问'
        for s in parts:
            if s.get('type_code')=='question_stem' and len(images(s.get('text')))>=2:
                yield '3.parent_stack',s['sort'],'小问父节点有多图'
    if any('__image' in u for u in urls) and any(Path(u).name.startswith(('vec_','opt_')) for u in urls):
        yield '5.mixed',0,'原生图与补裁图共存'
    if not urls and CUE.search(prompt):
        yield '5.missing',0,'题干有指图词但题干和选项无图'
    if q['id'] in kept and not re.search(r'圖|图|表|繪|绘|figure|table|graph|draw|diagram',prompt,re.I):
        yield '5.kept',0,'保留矢量图缺指图词'
    for loc, blocks in enumerate(stems):
        for j,(a,b) in enumerate(zip(blocks,blocks[1:])):
            if hard_break(a,b):
                yield '6.break',loc,f'段 {j+1} 可能被换行截断 {txt(a)[-34:]} / {txt(b)[:34]}'
    if LEAK.search(prompt):
        yield '2.stem',0,'题干含推导或教师用语 '+LEAK.search(prompt)[0]
    all_text = txt([stems,options, [s.get(k) for s in parts for k in ('answer','analysis')]])
    if LEAF.search(all_text):
        yield '4.stem_leaf',0,'核对幹葉圖列界及图例'
    if GAP.search(all_text):
        yield '7.gap',0,'疑似缺公式或运算符被拆 '+GAP.search(all_text)[0].strip()
    if re.search(r'(?m)^\s*\d+\.\s+.+\s{3,}\d+\.\s|(?:graphical representation:\s*){2}|(.{16,60}) \1', all_text, re.I):
        yield '2.columns',0,'重复长句或并排题号'
    for s in graded:
        if s.get('type_code')!='short_answer':
            continue
        n=s['sort']
        a=txt(s.get('answer')).strip()
        sol=txt(s.get('analysis')).strip()
        if re.fullmatch(r'\\overline\s*\{\s*\(\s*\d+\s*\)\s*\}',a):
            yield '2.mark_only',n,'答案仅有评分栏分值，回查该小问结论'
        if re.search(r'(?i)\b(?:find|determine|calculate)\s+([a-z])\s+and\s+([a-z])\b', txt(s.get('text')) or txt(common)) and re.fullmatch(r'[a-zA-Z]\s*=[^=,;\n]+',a):
            yield '2.multi_value',n,'核实是否漏答第二个变量'
        if re.search(r'(?i)\bvolume\b',txt(s.get('text')) or txt(common)) and re.search(r'\b(?:cm|mm|m)\s*(?:²|(?:\{\})?\^\{?2)',a):
            yield '2.dimension',n,'体积答案出现面积单位'
        ask=txt(s.get('text')).strip() or txt(common).strip()
        if SCORE.search(a):
            yield '2.score',n,'答案含给分用语 '+SCORE.search(a)[0]
        if REASON.search(a):
            yield '2.reason',n,'答案含可能的旁注 '+REASON.search(a)[0]
        if re.search(r'^(?:[∵∴]|\\because|\\therefore|設首項)|[，,、]$|\\frac\{1\}\{k\}倍',a):
            yield '2.fragment',n,'推导标记、截断或提示框'
        if QUESTION.search(ask) and not DIRECT.search(a):
            yield '2.judgment',n,'判断或解释题缺显式结论'
        if PROOF.search(ask) and not re.search(r'見解析|见解析|see the analysis',a,re.I):
            yield '2.proof',n,'核对是否纯证明、是否误摘步骤'
        if re.search(r'(?:find|求)[^.?。]{0,60}(?:\band\b|及|和|、)[^.?。]{1,30}[.。?]?\s*$',ask,re.I) and len(a)<30 and not re.search(r'[,，;；、]|及|和|\band\b',a) and not images(s.get('answer')):
            yield '2.multi',n,'多值设问可能只保留一值'
        if PLOT.search(a) or (DRAW.search(ask) and not images(s.get('answer')) and images(s.get('analysis'))):
            yield '3.drawing',n,'检查成图是否进入对应答案'
        if re.search(r'(?i)remedial|lesson_ws|_TE_', q['id']+str(q.get('_meta',{}).get('source_key',''))):
            if not sol and not images(s.get('analysis')):
                yield '2.empty_te',n,'教师版解析为空，需排除邻题吞并'
            if len(images(s.get('answer')))>=2:
                yield '3.te_stack',n,'教师版答案多图，检查左右栏'
            if a and len(a)>=5 and a in ask:
                yield '2.answer_in_stem',n,'题干出现相同答案'

        if re.search(r'\(i\).*?\(ii\)',txt(s.get('text')),re.S):
            yield '2.nested',n,'同一小问出现 (i) 与 (ii)，核对引用和漏拆'
        if re.search(r'^\((?:ii|iii|iv|v)\)',a) and not ask.startswith(a.split()[0]):
            yield '2.label',n,'参考答案以其他小问编号开头'
        if len(graded)>1 and max(len(images(s.get(k))) for k in ('answer','analysis'))>=2:
            yield '3.any_stack',n,'此小问有多张答案图或解析图'
        if set(images(s.get('answer'))) & set(images([x.get('analysis') for x in graded if x is not s])):
            yield '3.cross',n,'答案图与另一小问的解析图相同'


def parser_scan(recipe, ids, fallback=None):
    files = list(recipe.glob('*.py'))
    default = ROOT/'scripts'/('parse_'+recipe.name.lower()+'.py')
    if default.exists():
        files.append(default)
    visited, missing, hits, tests = set(), set(), [], []
    while files:
        path = files.pop()
        if path in visited:
            continue
        visited.add(path)
        tree = ast.parse(path.read_text('utf-8-sig'),filename=str(path))
        parents = {child:n for n in ast.walk(tree) for child in ast.iter_child_nodes(n)}
        for n in ast.walk(tree):
            names = [m.name for m in n.names] if isinstance(n,ast.Import) else [n.module] if isinstance(n,ast.ImportFrom) else []
            for name in names:
                if not name:
                    continue
                base=name.split('.')[-1]+'.py'
                dep=next((f/base for f in (recipe,ROOT/'scripts',fallback) if f and (f/base).exists()),None)
                if dep:
                    files.append(dep)
                elif name.startswith('parse_'):
                    missing.add(name)
            if path.parent==recipe:
                continue
            if isinstance(n,ast.Compare) and re.search(r'\bqid\b',ast.unparse(n)):
                tests.append([path.name,n.lineno,ast.unparse(n)])
            if isinstance(n,ast.Constant) and isinstance(n.value,str) and n.value.split('#')[0] in ids:
                cur=n
                guards=[]
                while cur in parents:
                    cur=parents[cur]
                    if isinstance(cur,ast.If) and 'BOOK_ID' in ast.unparse(cur.test):
                        guards.append(ast.unparse(cur.test))
                hits.append([n.value.split('#')[0],path.name,n.lineno,guards])
    return dict(files=sorted(map(str,visited)),missing=sorted(missing),checks=tests,hits=hits)


def main():
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--workspace',type=Path,required=True)
    ap.add_argument('--out',type=Path,required=True)
    ap.add_argument('--parser-fallback',type=Path,help='Explicit archived sources for missing modules')
    args=ap.parse_args()
    ws=args.workspace.resolve()
    result=args.out
    result.mkdir(parents=True,exist_ok=True)
    book=json.loads((ws/'full_book_items.json').read_bytes())
    recipe=ROOT/'books'/book['book_id']
    records={q['id']:q for q in book['items']}
    assert len(records)==len(book['items']), 'Duplicate QIDs'
    deps=parser_scan(recipe,records,args.parser_fallback)
    manifest=recipe/'sources.json'
    xml=scan_sources(json.loads(manifest.read_bytes()),ROOT) if manifest.exists() else None
    kept_paths=[p for p in (recipe/'kept_vecs.json',ws/'tools/kept_vecs/kept_vecs.json',ws/'kept_vecs.json') if p.is_file()]
    kept=set()
    for p in kept_paths:
        kept.update(json.loads(p.read_bytes()))
    findings=[]
    def add(qid,kind,n,why):
        meta=records[qid]['_meta']
        findings.append(dict(qid=qid,part=n,orig=meta.get('orig_id') or meta.get('qnum'),
                             module=Path(meta.get('page_base','')).parent.name,page=meta.get('page'),
                             solution_page=meta.get('analysis_page'),kind=kind,reason=why))
    for qid,src,line,guards in deps['hits']:
        add(qid,'1.patch',0,f'{src}:{line} BOOK_ID 作用域 {guards}')
    for k,q in records.items():
        for row in inspect_item(q,kept):
            add(k,*row)
    for row in sequence_risks(records.values()):
        add(*row)
    counts=Counter(x['kind'] for x in findings)
    summary=dict(items=len(records),hits=len(findings),questions=len({x['qid'] for x in findings}),counts=counts,
                 parsers=deps,docx=xml,kept_vecs=list(map(str,kept_paths)))
    (result/'summary.json').write_text(json.dumps(summary,ensure_ascii=False,indent=2),'utf8')
    with (result/'hits.csv').open('w',encoding='utf-8-sig',newline='') as f:
        writer=csv.DictWriter(f,fieldnames='qid part orig module page solution_page kind reason'.split())
        writer.writeheader()
        writer.writerows(findings)
    print(len(findings),summary['questions'],counts,flush=True)
    if deps['missing'] or (xml and xml['errors']):
        raise SystemExit('Incomplete source inventory. See summary.json')


if __name__=='__main__':
    main()
