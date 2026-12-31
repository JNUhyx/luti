"""Read-only DOCX source inventory. Include non-catalogued editions as evidence."""
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from zipfile import ZipFile

W = '{http://schemas.openxmlformats.org/wordprocessingml/2006/main}'
O = '{urn:schemas-microsoft-com:office:office}'
V = '{urn:schemas-microsoft-com:vml}'
R = '{http://schemas.openxmlformats.org/officeDocument/2006/relationships}'


def inspect_docx(path):
    with ZipFile(path) as doc:
        raw = doc.read('word/document.xml')
        if b':object' not in raw:
            return [], 0
        rels = {n.get('Id'): n.get('Target', '') for n in
                ET.fromstring(doc.read('word/_rels/document.xml.rels'))}
        root = ET.fromstring(raw)
    total = sum(1 for _ in root.iter(W+'object'))
    findings = []
    for index, para in enumerate(root.iter(W+'p'), 1):
        for obj in para.iter(W+'object'):
            if obj.find('.//'+O+'OLEObject') is not None:
                continue
            for img in obj.iter(V+'imagedata'):
                rid = img.get(R+'id')
                target = rels.get(rid, '')
                if re.search(r'\.(wmf|emf)$', target, re.I) or not target:
                    context = ''.join(t.text or '' for t in para.iter(W+'t'))
                    findings.append(dict(paragraph=index, rid=rid, target=target, context=context))
    return findings, total


def scan_sources(manifest, root):
    base = root / manifest['base_dir']
    selected = {(base / s['path']).resolve(): s['key'] for s in manifest['sources']
                if s['path'].lower().endswith('.docx')}
    files = sorted({p.resolve() for p in base.rglob('*') if p.suffix.lower() == '.docx'
                    and not p.name.startswith(('~$', '.~'))} | set(selected))
    result = dict(selected=len(selected), files=len(files), objects=0, errors=[], bare=[])
    for path in files:
        try:
            findings, count = inspect_docx(path)
        except Exception as exc:
            result['errors'].append([str(path), str(exc)])
            continue
        result['objects'] += count
        for row in findings:
            result['bare'].append(dict(path=str(path.relative_to(base.resolve())),
                                       key=selected.get(path), **row))
    return result
