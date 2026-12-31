"""Add an existing, verified fields-only copy to the local review catalog."""
import copy
import json
import os
import sys
import tempfile
from pathlib import Path
from convert import digest, read, require

book, folder = sys.argv[1:]
ws = Path('workspaces').resolve()
folder = Path(folder).resolve()
folder.relative_to(ws)
report = read(folder/'verification.json')
require(report['verified'], 'Unverified output')
path = ws/'manifest.json'
snapshot = path.read_bytes()
manifest = json.loads(snapshot)
docs = manifest['documents']
sets = manifest['datasets']
label = '仅调整简答题字段'
group = '简答题字段调整＋结构题分组'
family = [d for d in docs if d.get('sourceBookId',d['id']) == book]
original, = [d for d in family if not d.get('versionLabel')]
for d in family:
    if d.get('versionLabel') == '新结构版':
        d['versionLabel'] = group
        for ch in d['chapters']:
            next(x for x in sets if x['id']==ch['datasetId'])['versionLabel'] = group
key = book+'_fields'
require(all(d['id'] != key for d in docs), 'Fields card already exists')
card = copy.deepcopy(original)
card.update(id=key, sourceBookId=book, versionLabel=label, onlineCount=None)
for field in ['onlineChapterVersionId','onlineBoundCount']:
    card.pop(field,None)
base = Path(report['source']).resolve()
for ch in card['chapters']:
    ds = next(x for x in sets if x['id']==ch['datasetId'])
    source = (ws.parent/ds['itemsUrl'].lstrip('/')).resolve()
    rel = source.relative_to(base)
    dest = folder/rel
    require(report['source_sha256'][str(rel)] == digest(source), 'Source changed')
    require(report['output_sha256'][str(rel)] == digest(dest), 'Output changed')
    row = copy.deepcopy(ds)
    row.pop('compareDatasetId',None)
    full = ds['id']==original['defaultDatasetId']
    uid = key+'_'+('full' if full else rel.parent.as_posix().replace('/','_'))
    row.update(id=uid, versionBaseId=ds['id'],versionLabel=label,
               itemsUrl='/'+dest.relative_to(ws.parent).as_posix(),storageKey='weixue_review_'+uid+'_v1')
    require(all(x['id']!=uid and x.get('storageKey')!=row['storageKey'] for x in sets),uid)
    ch['datasetId']=uid
    ch['count']=report['datasets'][rel.as_posix()]['total']
    if full:
        card['defaultDatasetId']=uid
        card['questionCount']=ch['count']
    sets.append(row)
docs.insert(docs.index(original)+1,card)
with tempfile.NamedTemporaryFile(dir=ws,delete=False) as tmp:
    tmp.write((json.dumps(manifest,ensure_ascii=False,indent=2)+'\n').encode())
try:
    require(path.read_bytes()==snapshot, 'Catalog changed, retry')
    os.replace(tmp.name,path)
finally:
    Path(tmp.name).unlink(missing_ok=True)
print(card['defaultDatasetId'],len(card['chapters']))
