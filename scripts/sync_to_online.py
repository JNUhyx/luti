import argparse
import base64
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
import copy
import hashlib
import json
import os
import sys
import tempfile
import threading
import time

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(SCRIPT_DIR)
sys.path.insert(0, SCRIPT_DIR)
from mcp_client import call_tool
from weixue_builder import backbind_online_ids
from structured_items import CONTAINERS, inspect_structure, match_existing
from structured_version import resolve_version, check_version, check_map, publish_lock


def blocks_to_plain(blocks):
    lines = []
    for b in blocks or []:
        if not isinstance(b, dict):
            continue
        if b.get("_type") == "table":
            for row in b.get("rows", []):
                lines.append("\t".join(blocks_to_plain(cell.get("content", [])) for cell in row.get("cells", [])))
            continue
        parts = []
        for c in b.get("children", []):
            if not isinstance(c, dict):
                continue
            if c.get("_type") == "span":
                parts.append(c.get("text", ""))
            elif c.get("_type") == "latexFormula":
                parts.append(c.get("latex", ""))
        txt = "".join(parts).strip()
        if txt:
            lines.append(txt)
    return "\n".join(lines)


def walk_images(nodes, out_set):
    if not isinstance(nodes, list):
        return
    for n in nodes:
        if isinstance(n, dict):
            if n.get("_type") == "image":
                src = n.get("src") or n.get("url")
                if src:
                    out_set.add(src)
            for v in n.values():
                if isinstance(v, (list, dict)):
                    walk_images(v if isinstance(v, list) else [v], out_set)


def replace_images(nodes, uploaded):
    if not isinstance(nodes, list):
        return 0
    cnt = 0
    for n in nodes:
        if isinstance(n, dict):
            if n.get("_type") == "image":
                src = n.get("src") or n.get("url")
                if src in uploaded:
                    n["src"] = uploaded[src]["url"]
                    n["asset"] = None
                    cnt += 1
                elif isinstance(src, str) and src.startswith("/"):
                    raise RuntimeError(f"Unmapped local image: {src}")
                n.pop("_local_file", None)
            for v in n.values():
                if isinstance(v, (list, dict)):
                    cnt += replace_images(v if isinstance(v, list) else [v], uploaded)
    return cnt


def strip_local_answer_provenance(mcp_list):
    """Keep review provenance local; the online item schema rejects this field."""
    removed = 0
    for item in mcp_list:
        for part in item.get("exercise", {}).get("item_list", []):
            if "answer_provenance" in part:
                part.pop("answer_provenance")
                removed += 1
    return removed


def ensure_catalog(book_data: dict, subject_id: int, cv_name: str, qnum_group_id: int, qnum_parent_id: int, max_qnum: int, allow_create: bool):
    cv_list = call_tool("weixue-question-catalog-线上", "chapter_version_list", {"subject_id": subject_id}).get("data", [])
    cv = next((x for x in cv_list if x["name"] == cv_name), None)
    if not cv:
        if not allow_create:
            raise RuntimeError(f"Chapter version '{cv_name}' not found online. Pass --ensure-catalog to create it.")
        h = hashlib.md5(cv_name.encode("utf-8")).hexdigest()[:10]
        call_tool("weixue-question-catalog-线上", "chapter_version_create", {
            "subject_id": subject_id,
            "name": cv_name,
            "idempotencyKey": f"cv_{subject_id}_{h}_v1",
        })
        cv_list = call_tool("weixue-question-catalog-线上", "chapter_version_list", {"subject_id": subject_id}).get("data", [])
        cv = next((x for x in cv_list if x["name"] == cv_name), None)
    cv_id = cv["id"]

    existing_tree = call_tool("weixue-question-catalog-线上", "chapter_list", {
        "subject_id": subject_id,
        "chapter_version_id": str(cv_id),
    }).get("data", [])

    if not existing_tree:
        if not allow_create:
            raise RuntimeError(f"Chapter tree empty for cv_id={cv_id}. Pass --ensure-catalog to import chapter_tree.")
        tree_payload = []
        for idx, ch in enumerate(book_data["chapter_tree"], 1):
            tree_payload.append({
                "name": ch["name"],
                "mark": f"{idx:02d}",
                "children": [
                    {"name": sec["name"], "mark": f"{idx:02d}.{sidx:02d}"}
                    for sidx, sec in enumerate(ch["children"], 1)
                ],
            })
        call_tool("weixue-question-catalog-线上", "chapter_import_tree", {
            "subject_id": subject_id,
            "subject_chapter_version_id": cv_id,
            "target_parent_id": 0,
            "position": "append",
            "tree": tree_payload,
            "idempotencyKey": f"ctree_{cv_id}_v1",
        })
        existing_tree = call_tool("weixue-question-catalog-线上", "chapter_list", {
            "subject_id": subject_id,
            "chapter_version_id": str(cv_id),
        }).get("data", [])

    chapter_map = {}
    for ch in existing_tree:
        for sec in ch.get("children", []):
            # First occurrence wins: guards against accidental duplicate top-level
            # nodes from async chapter_import_tree retries (3A_TR Workbook dup).
            chapter_map.setdefault(f"{ch['name']}::{sec['name']}", sec["id"])

    for ui in book_data["items"]:
        m = ui["_meta"]
        ck = f"{m['chapter_name']}::{m['section_name']}"
        if ck not in chapter_map:
            raise RuntimeError(f"Chapter leaf '{ck}' missing online under cv_id={cv_id} ({cv_name})")

    def read_qnum_map():
        m_out = {}
        tt = call_tool("weixue-question-catalog-线上", "tag_tree", {"subject_id": subject_id})
        for cat in tt.get("data", []):
            for grp in cat.get("children", []):
                if grp["id"] == qnum_group_id:
                    for node in grp.get("children", []):
                        if node["id"] == qnum_parent_id:
                            for c in node.get("children", []):
                                m_out[c["name"]] = c["id"]
        return m_out

    qnum_map = read_qnum_map()
    needed = [n for n in range(1, max_qnum + 1) if f"第{n}题" not in qnum_map]
    if needed:
        if not allow_create:
            raise RuntimeError(f"Missing qnum tags online: {[f'第{n}题' for n in needed]}. Pass --ensure-catalog.")
        for n in needed:
            call_tool("weixue-question-catalog-线上", "tag_node_save", {
                "group_id": qnum_group_id,
                "parent_id": qnum_parent_id,
                "name": f"第{n}题",
                "mark": f"{n:02d}",
                "status": 0,
                "idempotencyKey": f"tag_qnum_{subject_id}_{n}_v1",
            })
        qnum_map = read_qnum_map()

    return {"chapter_version_id": cv_id, "chapter_map": chapter_map, "qnum_map": qnum_map}


def upload_all_images(book_id: str, mcp_list: list, cache_path: str):
    uploaded = {}
    if os.path.exists(cache_path):
        with open(cache_path, "r", encoding="utf-8") as f:
            uploaded = json.load(f)

    img_urls = set()
    for it in mcp_list:
        walk_images(it.get("content", []), img_urls)
        for sq in it.get("exercise", {}).get("item_list", []):
            walk_images(sq.get("text", []), img_urls)
            walk_images(sq.get("answer", []), img_urls)
            walk_images(sq.get("analysis", []), img_urls)
            for opt in sq.get("options", []):
                walk_images(opt.get("text", []), img_urls)

    to_upload = []
    for u in sorted(img_urls):
        if not u.startswith("/"):
            continue
        lp = os.path.join(ROOT, u.lstrip("/").replace("/", os.sep))
        with open(lp, "rb") as f:
            raw = f.read()
        md5 = hashlib.md5(raw).hexdigest()
        prev = uploaded.get(u)
        if isinstance(prev, dict) and prev.get("md5") == md5 and prev.get("url"):
            continue
        ext = os.path.splitext(lp)[1].lower()
        mime = "image/png" if ext == ".png" else ("image/jpeg" if ext in (".jpg", ".jpeg") else "image/webp")
        b64 = base64.b64encode(raw).decode("ascii")
        to_upload.append((u, md5, mime, b64))

    print(f"[Images] total={len(img_urls)}, cached={len(img_urls)-len(to_upload)}, upload_needed={len(to_upload)}")
    lock = threading.Lock()
    done_cnt = 0
    errors = []

    def one(item):
        u, md5, mime, b64 = item
        for attempt in range(4):
            try:
                suffix = "" if attempt == 0 else f"_r{attempt}"
                res = call_tool("weixue-question-authoring-线上", "question_asset_upload_image", {
                    "mimeType": mime,
                    "data": b64,
                    "idempotencyKey": f"{book_id}_img_{md5[:16]}_ok{suffix}",
                })
                if not res or not isinstance(res.get("data"), dict) or not res["data"].get("url"):
                    raise RuntimeError(f"Invalid upload response: {res}")
                return u, {"url": res["data"]["url"], "md5": md5, "data": res["data"]}
            except Exception as e:
                if attempt == 3:
                    return u, RuntimeError(str(e))
                time.sleep(1.5 * (attempt + 1))

    if to_upload:
        with ThreadPoolExecutor(max_workers=2) as ex:
            for fut in as_completed([ex.submit(one, x) for x in to_upload]):
                u, r = fut.result()
                with lock:
                    if isinstance(r, Exception):
                        errors.append((u, str(r)))
                    else:
                        uploaded[u] = r
                        done_cnt += 1
                        if done_cnt % 25 == 0 or done_cnt == len(to_upload):
                            print(f"  Uploaded {done_cnt}/{len(to_upload)}")
                            with open(cache_path, "w", encoding="utf-8") as f:
                                json.dump(uploaded, f, ensure_ascii=False, indent=2)

    with open(cache_path, "w", encoding="utf-8") as f:
        json.dump(uploaded, f, ensure_ascii=False, indent=2)
    if errors:
        raise RuntimeError(f"Image uploads failed ({len(errors)}): {errors[:5]}")
    return uploaded


def fetch_online_all(subject_id: int, cv_id: int):
    out = []
    page = 1
    while True:
        res = call_tool("weixue-question-bank-线上", "question_bank_api_request", {
            "method": "POST",
            "path": "admin/resource/exercise/get-exercise-list",
            "body": {"subject_id": subject_id, "chapter_version_id": cv_id, "page": page, "size": 100},
        })
        body = res["data"]["body"]["data"]
        if not isinstance(body, dict):
            break
        lst = body.get("list", [])
        out.extend(lst)
        pag = body.get("pagination", {})
        if page >= pag.get("total_pages", 1) or not lst:
            break
        page += 1
    return out


def business_number(item):
    meta = item["_meta"]
    return str(meta.get("seq") or f"{int(meta['qnum']):02d}")


def build_update_payload(oid: int, cur: dict, new_mcp: dict, subject_id: int) -> dict:
    cur_ex = cur["exercise"]
    old_items = cur_ex.get("item_list", [])
    new_ex = copy.deepcopy(new_mcp["exercise"])
    content = copy.deepcopy(new_mcp.get("content", []))
    if new_mcp["type"] == "structured":
        if cur.get("type") != "structured":
            raise ValueError("不能将其他题型原位更新为结构题")
        match_existing(new_ex["item_list"], old_items)
        # Reuse the verified online type, never the old short-answer type ID.
        new_ex["type_id"] = cur_ex["type_id"]
        for tag in new_ex["tag"]:
            for previous in cur_ex.get("tag", []):
                if previous.get("subject_id") == tag.get("subject_id"):
                    for field in ("tag_node_ids", "knowledge_point_id"):
                        tag[field] = list(dict.fromkeys(tag.get(field, []) + (previous.get(field) or [])))

    new_items = []
    for idx, sq in enumerate(new_ex["item_list"]):
        if new_mcp["type"] == "structured":
            # Preserve the import contract (local keys and per-level labels).
            # Never synthesize answer/analysis on a non-graded container.
            sq["id"] = old_items[idx]["id"]
            if sq["type_code"] not in CONTAINERS:
                for field in ("full_score", "marking_points"):
                    if field in old_items[idx]:
                        sq.setdefault(field, old_items[idx][field])
                for opt, old in zip(sq.get("options", []), old_items[idx].get("options") or []):
                    if old.get("id"):
                        opt["id"] = old["id"]
            new_items.append(sq)
            continue
        item_obj = {
            "sort": idx + 1,
            "type_code": sq["type_code"],
            "text": sq["text"],
            "answer": sq.get("answer", []),
            "analysis": sq.get("analysis", []),
            "search_text": sq.get("search_text") or sq.get("plain_text") or blocks_to_plain(sq["text"]),
            "plain_text": sq.get("plain_text") or blocks_to_plain(sq["text"]),
        }
        if idx < len(old_items) and old_items[idx].get("type_code") == sq["type_code"]:
            item_obj["id"] = old_items[idx]["id"]
            old_opts = old_items[idx].get("options", [])
        else:
            old_opts = []

        if "options" in sq:
            new_opts = []
            for oidx, opt in enumerate(sq["options"]):
                o = {
                    "text": opt["text"],
                    "text_is_rich": True,
                    "search_text": opt.get("search_text", "") or blocks_to_plain(opt["text"]),
                    "type": opt.get("type", 0),
                    "is_right": bool(opt.get("is_right")),
                }
                if oidx < len(old_opts) and old_opts[oidx].get("id"):
                    o["id"] = old_opts[oidx]["id"]
                new_opts.append(o)
            item_obj["options"] = new_opts
        new_items.append(item_obj)

    return {
        "material_title": cur.get("material_title", ""),
        "attachment_title": cur.get("attachment_title", []),
        "type": new_mcp["type"],
        "origin_content": cur.get("origin_content", ""),
        "content": content,
        "search_text": blocks_to_plain(content),
        "instruction_text": cur.get("instruction_text", ""),
        "instruction_json": cur.get("instruction_json", []),
        "attribute": cur.get("attribute") or {} if new_mcp["type"] == "structured" else {},
        "exercise": {
            "id": oid,
            "type_id": new_ex["type_id"],
            "type": new_ex["type"],
            "title": new_ex["title"],
            "mark": cur_ex.get("mark", ""),
            "business_title_map": new_ex["business_title_map"],
            "business_pic_map": [],
            "subject_id": [subject_id],
            "tag": new_ex["tag"],
            "attribute": cur_ex.get("attribute") or {} if new_mcp["type"] == "structured" else {},
            "item_list": new_items,
        },
    }


def main(argv=None, *, release=None):
    parser = argparse.ArgumentParser(description="Universal textbook sync pipeline (upload images -> match/update existing -> import new -> verify online)")
    parser.add_argument("--book", required=True, help="Book workspace id under workspaces/, e.g. 1A, 1B")
    parser.add_argument("--subject-id", type=int, default=9)
    parser.add_argument("--chapter-version", help="Override chapter_version name (default: read from full_book_items.json)")
    parser.add_argument("--qnum-group-id", type=int, default=60)
    parser.add_argument("--qnum-parent-id", type=int, default=2138)
    parser.add_argument("--ensure-catalog", action="store_true", help="Create missing chapter_version, chapter tree, and qnum tags online")
    parser.add_argument("--skip-updates", action="store_true", help="Skip updating already-matched online exercises (fast resume for creates only)")
    parser.add_argument("--only-ids-file", default=None, help="JSON file containing list of local_ids to restrict online updates to")
    parser.add_argument("--only-online-ids", default=None, help="Comma-separated online exercise IDs to restrict online updates to (e.g. 216790,216792)")
    parser.add_argument("--backbind-only", action="store_true", help="Pure local operation: back-bind existing sync/online_id_map.json into full_book_items.json & module items.json without calling online MCP")
    parser.add_argument("--execute", action="store_true", help="Actually perform online updates & imports (default is dry-run plan only)")
    parser.add_argument("--verify-first", help="Create this new structured local ID first and verify its online hierarchy before bulk import")
    args = parser.parse_args(argv)
    if release and (not args.skip_updates or args.only_ids_file or args.only_online_ids
                    or args.backbind_only or args.chapter_version):
        raise SystemExit("结构版上线仅允许整册新增或续传")

    ws_dir, card = resolve_version(ROOT, args.book)
    args.book = card["id"]
    print(f"[Structured] {args.book} build={card['buildId']} path={ws_dir}")
    sync_dir = ws_dir / "sync"

    loaded = {}
    def read_source(name):
        raw = (ws_dir / name).read_bytes()
        loaded[name] = hashlib.sha256(raw).hexdigest()
        return json.loads(raw)
    book_data = read_source("full_book_items.json")
    mcp_data = read_source("full_book_mcp_import.json")
    check_version(ws_dir, card, book_data, mcp_data)
    rows = book_data["items"]
    keys = [(q["_meta"]["chapter_name"], q["_meta"]["section_name"], business_number(q)) for q in rows]
    if len(set(keys)) != len(rows):
        raise SystemExit("章节内题号重复，禁止同步或回写")
    version = dict(card=args.book, build=card["buildId"], keys=hashlib.sha256(
        json.dumps([(q["id"], k) for q, k in zip(rows, keys)]).encode()).hexdigest())

    def bind():
        result = backbind_online_ids(str(ws_dir), sync_modules=True, update_manifest=True,
                                     manifest_id=args.book)
        if (result.get("bound") != len(rows) or
                any(hits != total for hits, total in result["modules"].values())):
            raise SystemExit(f"结构版 ID 回写不完整: {result}")
        return result

    if args.backbind_only:
        ids = json.loads((sync_dir / "online_ids.json").read_bytes())
        if ids.get("structured_version") != version:
            raise SystemExit("映射来源与当前结构版不一致，禁止回写")
        check_map(rows, json.loads((sync_dir / "online_id_map.json").read_bytes()))
        print("[Backbind]", bind())
        return

    quality_gate = book_data.get("quality_gate", {})
    if quality_gate and not quality_gate.get("ready_for_sync", False):
        raise SystemExit("Quality gate blocked: this dataset is a review draft. Resolve quality_report.json before any online catalog or image writes.")

    cv_name = args.chapter_version or book_data.get("chapter_version")
    for local, entry in zip(rows, mcp_data["list"]):
        if entry["type"] == "structured":
            _, issues = inspect_structure(entry["exercise"]["item_list"])
            if issues:
                raise SystemExit(f"{local['id']} 结构题导入包或编号异常: {issues}")
    sync_dir.mkdir(exist_ok=True)
    plan_file = sync_dir / "structured_plan.json"
    def snapshot():
        source, active = resolve_version(ROOT, args.book)
        if source != ws_dir or active["buildId"] != card["buildId"]:
            raise SystemExit("核对台结构版本已变化，停止同步")
        return dict(version=version, subject=args.subject_id, chapter=cv_name,
                    hashes={f: hashlib.sha256((ws_dir / f).read_bytes()).hexdigest()
                            for f in ("full_book_items.json", "full_book_mcp_import.json")})
    plan = snapshot()
    if plan["hashes"] != loaded:
        raise SystemExit("读取期间结构版发生变化，请重新干跑")
    if args.execute and (not plan_file.is_file() or json.loads(plan_file.read_bytes()) != plan):
        raise SystemExit("当前结构版未干跑或文件已变化，请重新干跑")
    max_qnum = max(int(it["_meta"]["qnum"]) for it in book_data["items"])
    if args.ensure_catalog:
        with publish_lock(ROOT, "catalog", wait=True):
            online_ids = ensure_catalog(
                book_data, args.subject_id, cv_name, args.qnum_group_id, args.qnum_parent_id, max_qnum, args.ensure_catalog
            )
    else:
        online_ids = ensure_catalog(
            book_data, args.subject_id, cv_name, args.qnum_group_id, args.qnum_parent_id, max_qnum, args.ensure_catalog
        )
    cv_id = online_ids["chapter_version_id"]
    inv_ch = {v: k for k, v in online_ids["chapter_map"].items()}
    print(f"[Catalog] cv_id={cv_id} ({cv_name}), leaves={len(online_ids['chapter_map'])}, qnum_tags={len(online_ids['qnum_map'])}")

    uploaded = upload_all_images(args.book, mcp_data["list"], os.path.join(sync_dir, "uploaded_images.json"))

    mcp_online = copy.deepcopy(mcp_data)
    types = call_tool("weixue-question-bank-线上", "question_type_list",
                      {"subjectId": args.subject_id})["items"]
    type_ids = {r["typeCode"]: r["id"] for r in types if r.get("canCreate")}
    for entry in mcp_online["list"]:
        exercise = entry["exercise"]
        exercise["type"] = entry["type"]
        exercise["type_id"] = type_ids[entry["type"]]
        for part in exercise["item_list"]:
            for opt in part.get("options", []):
                if opt.get("is_right") not in (0, 1):
                    raise ValueError("选项正误标记无效")
                opt["is_right"] = bool(opt["is_right"])
                if opt.get("id"):
                    opt["id"] = 0
        if entry["type"] == "structured":
            # The import schema places material_title on the question itself.
            if "material_title" in exercise:
                title = exercise.pop("material_title")
                if title and entry.get("material_title") not in (None, "", title):
                    raise ValueError("结构题素材标题冲突")
                entry["material_title"] = entry.get("material_title") or title or ""
            for part in exercise["item_list"]:
                if part.get("type_code") == "question_stem" and not part.get("text"):
                    skey = part.get("item_key") or f"stem-{part.get('sort', 1)}"
                    part["text"] = [{
                        "_type": "block",
                        "_key": f"{skey}-empty",
                        "style": "normal",
                        "children": [{"_type": "span", "_key": f"{skey}-empty-0", "text": "\u200b", "marks": []}],
                        "markDefs": [],
                    }]
                part["text_is_rich"] = True
                part["search_text"] = blocks_to_plain(part["text"])
                part.pop("plain_text", None)
                part.pop("id", None)
    removed_provenance = strip_local_answer_provenance(mcp_online["list"])
    if removed_provenance:
        print(f"[Payload] Kept {removed_provenance} answer_provenance records local (not accepted by online schema)")
    for ui, mcp in zip(book_data["items"], mcp_online["list"]):
        m = ui["_meta"]
        ch_id = online_ids["chapter_map"][f"{m['chapter_name']}::{m['section_name']}"]
        tag_id = online_ids["qnum_map"][f"第{int(m['qnum'])}题"]
        seq = business_number(ui)
        ex = mcp["exercise"]
        ex["tag"] = [{"subject_id": args.subject_id, "chapter_id": [ch_id], "knowledge_point_id": [], "tag_node_ids": [tag_id]}]
        ex["business_title_map"] = [{"subject_id": args.subject_id, "title": seq}]
        ex["business_pic_map"] = []
        replace_images(mcp.get("content", []), uploaded)
        if mcp.get("content") and not mcp.get("search_text"):
            st = blocks_to_plain(mcp["content"])
            if st:
                mcp["search_text"] = st
        for sq in ex.get("item_list", []):
            replace_images(sq.get("text", []), uploaded)
            replace_images(sq.get("answer", []), uploaded)
            replace_images(sq.get("analysis", []), uploaded)
            for opt in sq.get("options", []):
                replace_images(opt.get("text", []), uploaded)
                if "text_json" in opt:
                    replace_images(opt["text_json"], uploaded)

    online_json_path = os.path.join(ws_dir, "full_book_mcp_import_online.json")
    with open(online_json_path, "w", encoding="utf-8") as f:
        json.dump(mcp_online, f, ensure_ascii=False, indent=2)

    online_items = fetch_online_all(args.subject_id, cv_id)
    cur_by_id = {o["id"]: o for o in online_items}
    rb_by_key = {
        (f"{u['_meta']['chapter_name']}::{u['_meta']['section_name']}", business_number(u)): idx
        for idx, u in enumerate(book_data["items"])
    }

    updates = {}
    used_rb = set()
    leftover = []
    for o in online_items:
        ex = o["exercise"]
        sec = inv_ch.get(ex["tag"][0]["chapter_id"][0])
        bt = ex["business_title_map"][0]["title"]
        ridx = rb_by_key.get((sec, bt))
        if ridx is not None and mcp_online["list"][ridx]["type"] == "structured" and o["type"] != "structured":
            raise RuntimeError(f"线上 {o['id']} 题型与本地结构题冲突，需先核实编号与映射")
        if ridx is not None and ridx not in used_rb and mcp_online["list"][ridx]["type"] == o["type"]:
            updates[o["id"]] = ridx
            used_rb.add(ridx)
        else:
            leftover.append(o)

    for o in leftover:
        if release:
            raise SystemExit(f"线上题 {o['id']} 未唯一匹配章节、题号和类型，禁止重分配")
        if o["type"] == "structured":
            raise RuntimeError(f"结构题 {o['id']} 未匹配原章节和题号，禁止自动重分配")
        target = next((i for i in range(len(mcp_online["list"])) if i not in used_rb and mcp_online["list"][i]["type"] == o["type"]), None)
        if target is None:
            raise RuntimeError(f"Online item {o['id']} ({o['type']}) exceeds local count for that type!")
        updates[o["id"]] = target
        used_rb.add(target)

    if args.only_ids_file:
        with open(args.only_ids_file, "r", encoding="utf-8") as f:
            only_ids = set(json.load(f))
        updates = {oid_num: ridx for oid_num, ridx in updates.items() if book_data["items"][ridx]["id"] in only_ids}
        print(f"[Filter] --only-ids-file restricted updates to {len(updates)} / {len(only_ids)} target local_ids", flush=True)

    if args.only_online_ids:
        target_oids = {int(x.strip()) for x in args.only_online_ids.split(",") if x.strip()}
        updates = {oid_num: ridx for oid_num, ridx in updates.items() if int(oid_num) in target_oids}
        print(f"[Filter] --only-online-ids restricted updates to {len(updates)} / {len(target_oids)} target online_ids", flush=True)

    creates = [i for i in range(len(mcp_online["list"])) if i not in used_rb]
    if release:
        args.verify_first = release.prepare(plan, cv_id, mcp_online["list"], creates,
                                            updates, cur_by_id, args.execute)
    if not args.skip_updates:
        for oid, index in updates.items():
            entry = mcp_online["list"][index]
            if entry["type"] == "structured":
                try:
                    build_update_payload(oid, cur_by_id[oid], entry, args.subject_id)
                except (ValueError, KeyError) as exc:
                    raise SystemExit(f"结构题 {oid} 更新预检失败: {exc}") from exc
    print(f"[Plan] online_existing={len(online_items)} -> updates={len(updates)} (reassigned={len(leftover)}), creates={len(creates)}, target_total={len(mcp_online['list'])}")
    if snapshot() != plan:
        raise SystemExit("预检期间结构版变更，请重新干跑")
    if not args.execute:
        plan_file.write_text(json.dumps(plan), encoding="utf8")
        print("Dry run complete. Pass --execute to write to online MCP.")
        return

    run_tag = time.strftime("%Y%m%d_%H%M%S")
    # Execute updates
    upd_ok = 0
    upd_fail = []
    lock = threading.Lock()

    def run_upd(oid_num, ridx):
        new_mcp = mcp_online["list"][ridx]
        for attempt in range(4):
            try:
                cur = cur_by_id.get(oid_num)
                if cur is None or attempt > 0:
                    cur = call_tool("weixue-question-bank-线上", "question_bank_api_request", {
                        "method": "GET",
                        "path": "admin/resource/exercise/get-exercise",
                        "query": {"id": oid_num},
                    })["data"]["body"]["data"]
                payload = build_update_payload(oid_num, cur, new_mcp, args.subject_id)
                res = call_tool("weixue-question-bank-线上", "question_bank_api_request", {
                    "method": "POST",
                    "path": "admin/resource/exercise/update-exercise",
                    "body": {"data": payload},
                    "idempotencyKey": f"{args.book}_upd_{oid_num}_{run_tag}_a{attempt}",
                })
                body = (res.get("data") or {}).get("body") or {}
                if res.get("state") != "succeeded" or body.get("code") != 0:
                    raise RuntimeError(f"{res}")
                return oid_num, None
            except Exception as e:
                if attempt == 3:
                    return oid_num, str(e)
                time.sleep(1.5 * (attempt + 1))

    if updates and not args.skip_updates:
        with ThreadPoolExecutor(max_workers=4) as ex:
            for fut in as_completed([ex.submit(run_upd, oid_num, ridx) for oid_num, ridx in sorted(updates.items())]):
                oid_num, err = fut.result()
                with lock:
                    if err:
                        upd_fail.append((oid_num, err))
                    else:
                        upd_ok += 1
                    if (upd_ok + len(upd_fail)) % 50 == 0 or (upd_ok + len(upd_fail)) == len(updates):
                        print(f"  [Updates] {upd_ok}/{len(updates)} ok, {len(upd_fail)} fail")
        if upd_fail:
            raise RuntimeError(f"Updates failed: {upd_fail[:5]}")
    elif args.skip_updates and updates:
        print(f"  [Updates] Skipped {len(updates)} existing items (--skip-updates)")

    # Execute creates in configurable batches (default 50; WEIXUE_BATCH_SIZE env override)
    batch_size = max(1, int(os.environ.get("WEIXUE_BATCH_SIZE", "50")))
    pilot = None
    if args.verify_first:
        pilot = next((k for k in creates if rows[k]["id"] == args.verify_first
                      and rows[k]["type"] == "structured"), None)
        if pilot is None:
            raise SystemExit("指定的首题不在结构题新增清单中")
    bulk = [k for k in creates if k != pilot]
    batches = ([[pilot]] if pilot is not None else []) + [bulk[k:k + batch_size] for k in range(0, len(bulk), batch_size)]
    create_ok = 0
    for b_idx, batch in enumerate(batches, 1):
        pending_idxs = list(batch)
        batch_succ = 0
        last_fail = []
        for retry in range(5):
            payload_list = [mcp_online["list"][i] for i in pending_idxs]
            ikey = f"{args.book}_create_{run_tag}_b{b_idx:03d}_r{retry}"
            if release:
                release.start(pending_idxs, ikey)
            task_id = None
            last_sub = None
            has_nested_stem = any(
                part.get("type_code") == "question_stem" and part.get("parent_key")
                for e in payload_list
                for part in e.get("exercise", {}).get("item_list", [])
            )
            for sub_try in range(4):
                try:
                    if has_nested_stem:
                        last_sub = call_tool("weixue-question-bank-线上", "question_bank_api_request", {
                            "method": "POST",
                            "path": "admin/resource/exercise/batch-import",
                            "body": {"list": payload_list},
                            "idempotencyKey": ikey,
                        })
                        task_id = (
                            (((last_sub.get("data") or {}).get("body") or {}).get("data") or {}).get("task_id")
                            if isinstance(last_sub, dict) else None
                        )
                    else:
                        last_sub = call_tool("weixue-question-bank-线上", "question_import_submit", {
                            "list": payload_list,
                            "idempotencyKey": ikey,
                        })
                        task_id = (last_sub.get("data") or {}).get("task_id") if isinstance(last_sub, dict) else None
                    if task_id:
                        break
                except Exception as e:
                    if "Input validation error" in str(e):
                        if release and sub_try == 0:
                            release.rejected()
                        raise
                    last_sub = str(e)
                time.sleep(2.5 * (sub_try + 1))
            if not task_id:
                raise RuntimeError(f"Batch {b_idx} submit returned no task_id after retries: {last_sub}")
            print(f"  [Task] batch={b_idx} task_id={task_id}", flush=True)
            if release:
                release.accept(task_id)
            st_data = {}
            poll_limit = 300 if len(batch) > 50 else 150
            for _ in range(poll_limit):
                time.sleep(2)
                try:
                    st = call_tool("weixue-question-bank-线上", "question_import_status", {"task_id": task_id})
                    st_data = st.get("data") or {}
                    if st_data.get("status") not in (None, "pending", "processing"):
                        break
                except Exception:
                    continue
            succ = st_data.get("success_list", [])
            fail = st_data.get("fail_list", [])
            if st_data.get("status") in (None, "pending", "processing") or len(succ) + len(fail) != len(pending_idxs):
                raise RuntimeError(f"Unconfirmed batch {task_id}: {str(st_data)[:380]}")
            if release:
                release.finish(st_data)
            batch_succ += len(succ)
            last_fail = fail
            if not fail:
                pending_idxs = []
                break
            # Retry only failed rows inside this batch (index is 0-based into payload_list)
            failed_local = [pending_idxs[f["index"]] for f in fail if isinstance(f.get("index"), int) and 0 <= f["index"] < len(pending_idxs)]
            if not failed_local:
                break
            print(f"  [Creates] Batch {b_idx}/{len(batches)} retry {retry + 1}: retrying {len(failed_local)} transient fail(s): {fail[:2]}", flush=True)
            pending_idxs = failed_local
            time.sleep(2.5)
        create_ok += batch_succ
        print(f"  [Creates] Batch {b_idx}/{len(batches)}: success={batch_succ} fail={len(pending_idxs)} (cum={create_ok}/{len(creates)})", flush=True)
        if last_fail and pending_idxs:
            raise RuntimeError(f"Batch {b_idx} failures after retries: {last_fail[:5]}")
        if pilot is not None and b_idx == 1:
            expected = mcp_online["list"][pilot]["exercise"]
            found = [o for o in fetch_online_all(args.subject_id, cv_id)
                     if o["exercise"]["tag"][0]["chapter_id"] == expected["tag"][0]["chapter_id"]
                     and o["exercise"]["business_title_map"][0]["title"] == expected["business_title_map"][0]["title"]]
            if len(found) != 1 or found[0]["type"] != "structured":
                raise RuntimeError("首题回读未唯一匹配，停止后续导入")
            match_existing(expected["item_list"], found[0]["exercise"]["item_list"])
            print(f"[Pilot] {args.verify_first} -> {found[0]['id']} hierarchy verified", flush=True)

    # Final verification
    final_online = fetch_online_all(args.subject_id, cv_id)
    id_map_by_key = {}
    for o in final_online:
        ex = o["exercise"]
        sec = inv_ch.get(ex["tag"][0]["chapter_id"][0])
        bt = ex["business_title_map"][0]["title"]
        idx = rb_by_key.get((sec, bt))
        if idx is not None and mcp_online["list"][idx]["type"] == "structured":
            if o["type"] != "structured":
                raise RuntimeError(f"线上 {o['id']} 结构题类型不一致")
            match_existing(mcp_online["list"][idx]["exercise"]["item_list"], ex["item_list"])
        id_map_by_key[(sec, bt)] = o["id"]

    id_map = [
        {
            "local_id": it["id"],
            "online_id": id_map_by_key.get((f"{it['_meta']['chapter_name']}::{it['_meta']['section_name']}", business_number(it))),
            "title": it["exercise"]["title"],
            "type": it["type"],
        }
        for it in book_data["items"]
    ]
    if snapshot() != plan or len(final_online) != len(rows):
        raise SystemExit("同步期间结构版变化或线上数量不符，停止回写")
    check_map(rows, id_map)
    if release:
        release.check_online(final_online, id_map)
    online_ids["structured_version"] = version
    with open(sync_dir / "online_ids.json", "w", encoding="utf-8") as f:
        json.dump(online_ids, f, ensure_ascii=False, indent=2)
    with open(os.path.join(sync_dir, "online_id_map.json"), "w", encoding="utf-8") as f:
        json.dump(id_map, f, ensure_ascii=False, indent=2)

    missing = [x for x in id_map if not x["online_id"]]
    print(f"[Verified] online={len(final_online)} vs local={len(book_data['items'])}, missing_map={len(missing)}")
    # Back-bind online ids into local cache (full_book_items.json + all per-module/per-chapter items.json)
    # so review-app and repair scripts can locate any online question instantly.
    bb = bind()
    if not bb.get("skipped"):
        print(
            f"[Backbind] _meta.online_id written to full_book_items.json ({bb['bound']}/{bb['total']}) "
            f"and {len(bb.get('modules', {}))} module items.json"
        )
    # Update onlineCount in workspaces/manifest.json if this book is registered
    m_path = os.path.join(ROOT, "workspaces", "manifest.json")
    if os.path.exists(m_path):
        with publish_lock(ROOT, "manifest", wait=True):
            with open(m_path, "r", encoding="utf-8") as f:
                mf = json.load(f)
            for doc in mf.get("documents", []):
                if doc.get("id") == args.book:
                    doc["onlineCount"] = len(final_online)
                    doc["onlineChapterVersionId"] = cv_id
                    doc["onlineBoundCount"] = bb.get("bound", len(final_online))
            with tempfile.NamedTemporaryFile(dir=os.path.dirname(m_path), delete=False, mode="w", encoding="utf-8") as tmp:
                json.dump(mf, tmp, ensure_ascii=False, indent=2)
                tmp_path = tmp.name
            try:
                os.replace(tmp_path, m_path)
            except Exception:
                if os.path.exists(tmp_path):
                    os.unlink(tmp_path)
                raise
    if len(final_online) != len(book_data["items"]) or missing:
        sys.exit(1)


if __name__ == "__main__":
    main()
