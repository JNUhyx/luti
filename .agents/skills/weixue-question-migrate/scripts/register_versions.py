"""Register a second review card without renaming the book or replacing question files."""
import argparse
import copy
import json
import os
import re
import tempfile
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[4] / "scripts"))
from structured_version import book_lock, publish_lock

def register(book, directory, live_new=False):
    with book_lock(Path.cwd(), book):
        return _register(book, directory, live_new)


def _register(book, directory, live_new=False):
    ws = Path("workspaces").resolve()
    path = ws / "manifest.json"
    snapshot = path.read_bytes()
    manifest = json.loads(snapshot)
    docs, sets = manifest["documents"], manifest["datasets"]
    src = next(d for d in docs if d["id"] == book)
    alt_id = book + ("_legacy" if live_new else "_structured")
    previous = next((d for d in docs if d["id"] == alt_id), None)
    if previous and previous.get("sourceBookId") != book:
        raise ValueError("Existing unrelated card " + alt_id)
    alt = copy.deepcopy(src)
    alt.update(id=alt_id, sourceBookId=book, onlineCount=None)
    for key in ("onlineBoundCount", "onlineChapterVersionId"):
        alt.pop(key, None)
    old, new = (alt, src) if live_new else (src, alt)
    old.pop("versionLabel", None)
    new["versionLabel"] = "简答题字段调整＋结构题分组"
    directory = directory.resolve()
    directory.relative_to(ws)
    if directory == ws / book:
        raise ValueError("A separate version directory is required")
    ids = set()
    additions = []
    for left, right in zip(src["chapters"], alt["chapters"]):
        ds = next(s for s in sets if s["id"] == left["datasetId"])
        if ds.get("compareDatasetId") and not previous:
            raise ValueError("This dataset already has a comparison version")
        file = (ws.parent / ds["itemsUrl"].lstrip("/")).resolve()
        second = directory / file.relative_to(ws / book)
        pair = copy.deepcopy(ds)
        pair.update(id=alt_id + "_" + ds["id"].removeprefix(book + "_"),
                    itemsUrl="/" + second.relative_to(ws.parent).as_posix(),
                    storageKey="weixue_review_" + alt_id + "_" + ds["id"] + "_v1")
        if pair["id"] in ids or (pair["id"] in {s["id"] for s in sets} and not previous):
            raise ValueError("Duplicate dataset " + pair["id"])
        ids.add(pair["id"])
        ds["compareDatasetId"], pair["compareDatasetId"] = pair["id"], ds["id"]
        right["datasetId"] = pair["id"]
        full = ds["id"] == src["defaultDatasetId"]
        if full:
            alt["defaultDatasetId"] = pair["id"]
        keys = []
        for doc, ch, dataset, f in [(src,left,ds,file),(alt,right,pair,second)]:
            raw = f.read_bytes()
            payload = json.loads(raw)
            rows = payload["items"]
            keys.append([q["id"] for q in rows])
            ch["count"] = len(rows)
            dataset["label"] = re.sub(r"\(\d+题\)$", f"({len(rows)}题)", ds["label"])
            if doc is new:
                dataset["versionLabel"] = "简答题字段调整＋结构题分组"
            else:
                dataset.pop("versionLabel", None)
            if full:
                doc.update(questionCount=len(rows), buildId=payload["build_id"],
                           subQuestionCount=sum(i["type_code"] not in ("material","question_stem")
                                                for q in rows for i in q["exercise"]["item_list"]),
                           figureCount=len(set(re.findall(rb'/workspaces/[^"]+/figures/[^"]+', raw))))
            del payload, rows, raw
        if keys[0] != keys[1] or len(keys[0]) != len(set(keys[0])):
            raise ValueError("Question IDs differ in " + ds["id"])
        additions.append(pair)
    if src["defaultDatasetId"] == alt["defaultDatasetId"]:
        raise ValueError("No full book dataset")
    if previous:
        docs.remove(previous)
    docs[docs.index(src):docs.index(src)+1] = [old,new]
    manifest["datasets"] = [d for d in sets if d["id"] not in ids] + additions
    for key in ("id", "storageKey"):
        values = [d[key] for d in manifest["datasets"] if d.get(key)]
        if len(values) != len(set(values)):
            raise ValueError("Duplicate " + key)
    with tempfile.NamedTemporaryFile(dir=ws,delete=False) as tmp:
        tmp.write((json.dumps(manifest,ensure_ascii=False,indent=2)+"\n").encode())
    try:
        with publish_lock(ws.parent, "manifest"):
            if path.read_bytes() != snapshot:
                raise RuntimeError("Manifest has changed. Retry with current data.")
            os.replace(tmp.name,path)
    finally:
        Path(tmp.name).unlink(missing_ok=True)
    print([(d["defaultDatasetId"],d["questionCount"],d["subQuestionCount"],d["figureCount"]) for d in [old,new]],len(ids))

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("book")
    parser.add_argument("directory",type=Path)
    parser.add_argument("--live-new",action="store_true",help="Live book already migrated, directory contains original files")
    args = parser.parse_args()
    register(args.book,args.directory,args.live_new)
