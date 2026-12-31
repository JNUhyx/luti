"""Resolve the registered structured card before any remote work."""
import json
import errno
import os
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

LABEL = "简答题字段调整＋结构题分组"


@contextmanager
def publish_lock(root, resource, *, wait=True):
    """OS locks are released on close, including abnormal process exit."""
    lock_dir = Path(root) / "workspaces" / ".locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    path = lock_dir / f"{resource}.lock"
    with path.open("a+b") as handle:
        waited = False
        started = None
        while True:
            try:
                if os.name == "nt":
                    import msvcrt
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise
                if not wait:
                    raise SystemExit(f"{resource} 正在其他会话处理，禁止重复操作") from exc
                if not waited:
                    started = time.monotonic()
                    print(f"[Lock] 正在等待 {resource} 锁释放 ({path.name})...", flush=True)
                    waited = True
                time.sleep(0.2)
        if waited:
            print(f"[Lock] 已获取 {resource} 锁（等待 {time.monotonic() - started:.1f}s）", flush=True)
        try:
            yield
        finally:
            try:
                if os.name == "nt":
                    import msvcrt
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle, fcntl.LOCK_UN)
            except OSError:
                pass


def book_lock(root, source):
    if not source or Path(source).name != source or source in (".", ".."):
        raise SystemExit("教材书号无效")
    return publish_lock(root, "book-" + source.casefold(), wait=False)


def record_binding(root, card, result):
    """Merge one verified card into the latest manifest, never a pre-upload snapshot."""
    path = Path(root) / "workspaces" / "manifest.json"
    with publish_lock(root, "manifest"):
        snapshot = path.read_bytes()
        manifest = json.loads(snapshot)
        matches = [d for d in manifest["documents"] if d["id"] == card["id"]]
        if len(matches) != 1 or any(matches[0].get(k) != card.get(k) for k in
                                   ("buildId", "versionLabel", "sourceBookId", "defaultDatasetId")):
            raise SystemExit("结构版卡片已变化，停止登记")
        matches[0].update(onlineCount=result["bound"], onlineBoundCount=result["bound"],
                          onlineChapterVersionId=result["cv_id"])
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
            tmp.write(json.dumps(manifest, ensure_ascii=False, indent=2).encode())
        try:
            if path.read_bytes() != snapshot:
                raise SystemExit("清单被其他程序修改，请重新核验")
            os.replace(tmp.name, path)
        finally:
            Path(tmp.name).unlink(missing_ok=True)


def resolve_version(root, book):
    root = Path(root).resolve()
    manifest = json.loads((root / "workspaces/manifest.json").read_bytes())
    docs = [d for d in manifest["documents"] if d.get("versionLabel") == LABEL
            and book in (d["id"], d.get("sourceBookId"))]
    if len(docs) != 1:
        raise SystemExit(f"{book}: 找不到唯一已注册结构版，禁止使用原版或仅字段版")
    doc = docs[0]
    source = doc.get("sourceBookId", doc["id"])
    base = (root / "workspaces" / source).resolve()
    if base.parent != root / "workspaces":
        raise SystemExit("结构版书号路径无效")
    paths = {}
    for chapter in doc["chapters"]:
        key = chapter["datasetId"]
        matches = [s for s in manifest["datasets"] if s["id"] == key]
        if len(matches) != 1 or matches[0].get("versionLabel") != LABEL:
            raise SystemExit(f"{key}: 结构版数据集标记缺失或冲突")
        path = (root / matches[0]["itemsUrl"].lstrip("/")).resolve()
        if not path.is_relative_to(base) or not path.is_file() or key in paths:
            raise SystemExit(f"{key}: 结构版路径无效")
        paths[key] = path
    full = paths.pop(doc["defaultDatasetId"])
    directory = full.parent
    if full.name != "full_book_items.json" or set(paths.values()) != set(directory.glob("*/items.json")):
        raise SystemExit("结构版全册与模块目录不一致")
    if not doc.get("buildId") or (directory / "sync").is_symlink():
        raise SystemExit("结构版缺少构建标识或同步缓存路径不独立")
    return directory, doc


def check_version(directory, doc, data, mcp):
    rows = data["items"]
    source = doc.get("sourceBookId", doc["id"])
    if (data.get("book_id") != source or data.get("build_id") != doc["buildId"]
            or len(rows) != doc["questionCount"] or len(rows) != len(mcp["list"])):
        raise SystemExit("结构版书号、构建标识或数量不一致")
    by_id = {}
    for row, entry in zip(rows, mcp["list"]):
        key = row["id"]
        ex = dict(row["exercise"])
        ex["item_list"] = [{k: v for k, v in i.items() if k != "relationTags"}
                           for i in ex["item_list"]]
        if (not key or key in by_id or row["type"] != entry["type"]
                or row.get("content") != entry.get("content") or ex != entry["exercise"]
                or (row.get("material_title") or "") != (entry.get("material_title") or "")):
            raise SystemExit(f"{key}: 结构版题目与 MCP 包不一致或 ID 重复")
        by_id[key] = row
    seen = set()
    for path in directory.glob("*/items.json"):
        raw = json.loads(path.read_bytes())
        for item in raw["items"] if isinstance(raw, dict) else raw:
            key = item["id"]
            if key not in by_id:
                key = f"{path.parent.name}_{key}"
            if key not in by_id or key in seen or by_id[key]["type"] != item["type"]:
                raise SystemExit(f"{path}: 模块 ID 或题型不匹配 {key}")
            seen.add(key)
    if seen != set(by_id):
        raise SystemExit("模块未完整覆盖结构版全册")


def check_map(rows, mapping):
    if (len(rows) != len(mapping) or not rows
            or {x["local_id"] for x in mapping} != {x["id"] for x in rows}
            or not all(x["online_id"] for x in mapping)
            or len({str(x["online_id"]) for x in mapping}) != len(rows)):
        raise SystemExit("ID 映射缺失或重复，停止回写")
