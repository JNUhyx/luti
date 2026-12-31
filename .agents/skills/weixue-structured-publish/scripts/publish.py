"""Run from the project root. Only sync_to_online owns remote writes."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from datetime import datetime

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[3]
sys.path.insert(0, str(ROOT / "scripts"))
import sync_to_online as sync
from structured_version import book_lock, check_map, check_version, publish_lock, resolve_version
from structured_items import match_existing
from mcp_client import call_tool, mcp_call

BANK = "weixue-question-bank-线上"
LEDGER = ROOT / "outputs/5A_TR_409/威学题库上线台账.xlsx"


def read(path):
    return json.loads(path.read_bytes())


def save(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        f.write(json.dumps(obj, ensure_ascii=False).encode())
    os.replace(f.name, path)


def require(test, reason):
    if not test:
        raise SystemExit(reason)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def node():
    exe = Path(os.environ.get("WEIXUE_NODE", shutil.which("node") or "node"))
    require(exe.is_file(), "请设置 WEIXUE_NODE 指向工作区依赖中的 node.exe")
    return str(exe)


def run_js(*args):
    if args and args[0] in ("inspect", "update") and not os.environ.get("WEIXUE_NODE_MODULES"):
        subprocess.run([sys.executable, "-X", "utf8", HERE / "ledger_openpyxl.py", *args], cwd=ROOT, check=True)
        return
    subprocess.run([node(), HERE / "ledger.mjs", *args], cwd=ROOT, check=True)


class Release:
    def __init__(self, book):
        self.ws, self.card = resolve_version(ROOT, book)
        self.book = self.card["id"]
        self.source = self.card.get("sourceBookId", self.book)
        self.data = read(self.ws / "full_book_items.json")
        package = read(self.ws / "full_book_mcp_import.json")
        check_version(self.ws, self.card, self.data, package)
        self.rows = self.data["items"]
        self.local = {q["id"]: q for q in self.rows}
        require(self.rows and self.data.get("chapter_version"), "结构版题目或章节版本为空")
        self.cache = self.ws / "sync"
        self.state = self.cache / "release.json"
        self.plan = self.cache / "release_plan.json"
        self.version = dict(card=self.book, build=self.card["buildId"],
                            package=digest((self.ws / "full_book_mcp_import.json").read_bytes()))
        self.log = read(self.state) if self.state.exists() else dict(version=self.version, tasks=[])
        require(self.log["version"] == self.version, "已有其他构建的发布记录，先核对历史回执，禁止跨版续传")
        self.pairs = {}
        self.tasks = {}
        for task in self.log["tasks"]:
            self.add(task)
        print(f"[结构版] {self.book} / {self.version['build']} / {self.ws} / {len(self.rows)} 题")

    def add(self, task):
        for key, oid in task["ids"].items():
            require(key in self.local and key not in self.pairs and oid and oid not in self.pairs.values(),
                    f"{key}: 回执缺失、重复或不属于当前版本")
            self.pairs[key] = oid
            self.tasks[key] = task["task"]

    def start(self, indexes, request_key):
        require(not self.log.get("pending"), "存在未核实的提交")
        self.log["pending"] = dict(keys=[self.rows[i]["id"] for i in indexes], request_key=request_key)
        save(self.state, self.log)

    def rejected(self):
        self.log["rejected"] = self.log.pop("pending")
        save(self.state, self.log)

    def accept(self, task):
        self.log["pending"]["task"] = task
        save(self.state, self.log)

    def finish(self, status):
        pending = self.log["pending"]
        keys = pending["keys"]
        good, bad = status["success_list"], status["fail_list"]
        require(status.get("task_id") == pending["task"] and status.get("status") not in
                (None, "processing", "pending") and
                sorted(r["index"] for r in good + bad) == list(range(len(keys))),
                "任务尚未结束或回执行号异常，停止续传")
        ids = {}
        for r in good:
            key = keys[r["index"]]
            require(self.local[key]["type"] == r["type"], f"{key}: 返回题型错误")
            ids[key] = r["id"]
        task = dict(task=pending["task"], ids=ids, finished=status.get("finished_at") or
                    datetime.now().isoformat(), failed=len(bad), request_key=pending["request_key"])
        self.add(task)
        self.log["tasks"].append(task)
        del self.log["pending"]
        save(self.state, self.log)

    def recover(self):
        pending = self.log.get("pending")
        if pending:
            require(pending.get("task"), f"提交状态未知，先查请求键 {pending.get('request_key')}，不能盲重传")
            self.finish(call_tool(BANK, "question_import_status", {"task_id": pending["task"]})["data"])

    def prepare(self, plan, cv, entries, creates, updates, online, execute):
        self.cv = cv
        require(self.log.get("cv", cv) == cv, "线上章节版本改变")
        self.log["cv"] = cv
        require(len(updates) == len(self.pairs), "线上已有题与本次回执数不同，禁止跳过未知题目")
        for oid, i in updates.items():
            q = self.rows[i]
            require(self.pairs.get(q["id"]) == oid, f"{oid}: 与历史导入回执冲突")
            if q["type"] == "structured":
                match_existing(q["exercise"]["item_list"], online[oid]["exercise"]["item_list"])
        pilot = next((self.rows[i]["id"] for i in creates if self.rows[i]["type"] == "structured"), None)
        if any(self.local[k]["type"] == "structured" for k in self.pairs):
            pilot = None
        schema = next(t["inputSchema"] for t in mcp_call(BANK, "tools/list", {})["tools"]
                      if t["name"] == "question_import_submit")
        save(self.cache / "import_schema.json", schema["properties"]["list"]["items"])
        run_js("schema", self.cache / "import_schema.json",
               self.ws / "full_book_mcp_import_online.json")
        locked = dict(plan=plan, cv=cv, existing=self.pairs, pilot=pilot,
                      payload=digest(json.dumps(entries, sort_keys=True).encode()))
        if execute:
            require(self.plan.exists() and locked == read(self.plan), "线上计划或导入包有变化，请重新干跑")
        else:
            save(self.plan, locked)
        print(f"[上线] 版本 {cv}，保留 {len(updates)}，新增 {len(creates)}，首题 {pilot}")
        return pilot

    def check_online(self, online, mapping):
        check_map(self.rows, mapping)
        ids = {x["local_id"]: x["online_id"] for x in mapping}
        require(ids == self.pairs, "导入任务回执与线上 ID 不一致")
        remote = {q["id"]: q for q in online}
        require(len(online) == len(remote) == len(ids), "线上数量或唯一性异常")
        for key, oid in ids.items():
            q = self.local[key]
            o = remote[oid]
            require(o["type"] == q["type"], f"{key}: 线上题型错误")
            if q["type"] == "structured":
                match_existing(q["exercise"]["item_list"], o["exercise"]["item_list"])

    def verify(self):
        current = Release(self.book)
        require(current.ws == self.ws and current.version == self.version, "核对台结构版已变化")
        catalog = read(self.cache / "online_ids.json")
        cv = catalog["chapter_version_id"]
        require(catalog["structured_version"]["build"] == self.version["build"] and
                catalog["structured_version"]["card"] == self.book, "回写版本不符")
        if not self.pairs:
            # The original release predates the journal. Only accept its pinned build and package.
            require(self.source == "5A_TR" and cv == 409 and
                    self.version["package"] == "4f1f2066ccafca671bbfaa35bf34302c3bd8a4017b506c3f145ed4f3717b0d54",
                    "没有本构建的导入回执")
            for line in (self.ws / "upload_check_409/receipts.jsonl").read_text(encoding="utf8").splitlines():
                self.add(json.loads(line))
        require(self.log.get("cv", cv) == cv, "回执与线上版本不同")
        mapping = read(self.cache / "online_id_map.json")
        online = sync.fetch_online_all(9, cv)
        current.pairs = self.pairs
        current.check_online(online, mapping)
        card = current.card
        require(card.get("onlineBoundCount") == card.get("onlineCount") == len(self.rows)
                and card.get("onlineChapterVersionId") == cv, "核对台卡片回写不完整")
        by_oid = {o["id"]: o for o in online}
        seen, detail, samples = set(), [], {}
        for q in current.rows:
            key, m = q["id"], q["_meta"]
            oid = self.pairs[key]
            chapter = catalog["chapter_map"][m["chapter_name"] + "::" + m["section_name"]]
            seq = sync.business_number(q)
            ex = by_oid[oid]["exercise"]
            require((m.get("online_id"), m.get("online_cv_id"), m.get("online_chapter_id")) ==
                    (oid, cv, chapter) and ex["tag"][0]["chapter_id"] == [chapter]
                    and ex["business_title_map"][0]["title"] == seq, f"{key}: 全册 ID、章节或题号错误")
            detail.append([key, oid, q["type"], m["chapter_name"], m["section_name"], seq,
                           chapter, self.tasks[key]])
        for file in self.ws.glob("*/items.json"):
            raw = read(file)
            for q in raw["items"] if isinstance(raw, dict) else raw:
                key = q["id"] if q["id"] in self.local else file.parent.name + "_" + q["id"]
                require(key not in seen and all(q["_meta"].get(k) == current.local[key]["_meta"][k]
                        for k in ("online_id", "online_cv_id", "online_chapter_id")), f"{file}: {key} 回写异常")
                seen.add(key)
                if file.parent.name not in samples or q["type"] == "structured":
                    samples[file.parent.name] = key
        require(seen == set(self.local), "模块 ID 覆盖不完整")
        for key in samples.values():
            oid = self.pairs[key]
            remote = call_tool(BANK, "question_bank_api_request", {"method":"GET",
                "path":"admin/resource/exercise/get-exercise", "query":{"id":oid}})["data"]["body"]["data"]
            q = current.local[key]
            a, b = q["exercise"]["item_list"], remote["exercise"]["item_list"]
            require((remote.get("id") or remote["exercise"].get("id")) == oid and remote["type"] == q["type"] and len(a) == len(b),
                    f"{key}: 详情回读异常")
            if q["type"] == "structured":
                match_existing(a, b)
            for left, right in zip(a, b):
                require(all(bool(left.get(k)) == bool(right.get(k)) for k in ("answer","analysis"))
                        and [bool(o["is_right"]) for o in left.get("options") or []] ==
                        [bool(o["is_right"]) for o in right.get("options") or []], f"{key}: 答案、解析或选项异常")
            images = set()
            sync.walk_images([remote.get("content"), b], images)
            require(not any(x.startswith("/") or "/temp/" in x for x in images), f"{key}: 存在未转正图片")
        print(f"[核验] {len(detail)} 个唯一 ID，{len(samples)} 个模块，回执与回写一致")
        return dict(book=self.source, build=card["buildId"], cv=cv, title=current.data["chapter_version"],
                    date=max((str(t.get("finished") or "")[:10] for t in self.log["tasks"]), default="2026-12-29"),
                    detail=detail, package=self.version["package"])


def update_excel(report, cache, ledger):
    save(cache / "verified_release.json", report)
    with publish_lock(ROOT, "ledger", wait=True):
        original = ledger.read_bytes()
        with tempfile.TemporaryDirectory(dir=ledger.parent) as tmp:
            candidate = Path(tmp) / "updated.xlsx"
            run_js("update", ledger, cache / "verified_release.json", candidate)
            if not candidate.exists():
                return
            require(ledger.read_bytes() == original, "台账已被其他人修改，请重新核验后更新")
            backup = cache / ("ledger_before_" + digest(original)[:16] + ".xlsx")
            if not backup.exists():
                backup.write_bytes(original)
            os.replace(candidate, ledger)
    print(f"[台账] {ledger}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--book", required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--execute", action="store_true")
    mode.add_argument("--verify-only", action="store_true")
    parser.add_argument("--ensure-catalog", action="store_true")
    args = parser.parse_args()
    _, card = resolve_version(ROOT, args.book)
    source = card.get("sourceBookId", card["id"])
    with book_lock(ROOT, source):
        publish(args)


def publish(args):
    rel = Release(args.book)
    require(LEDGER.is_file(), f"缺少原台账 {LEDGER}，请恢复文件，禁止新建空表覆盖历史")
    run_js("inspect", LEDGER)
    rel.recover()
    if not args.verify_only:
        if not args.execute:
            rel.plan.unlink(missing_ok=True)
            subprocess.run([sys.executable, ROOT/"scripts/audit_dataset.py", "--workspace", rel.ws,
                            "--strict-deep"], cwd=ROOT, check=True)
            subprocess.run(["node", ROOT/"scripts/check_katex.js", rel.ws/"full_book_items.json"],
                           cwd=ROOT, check=True)
        cmd = ["--book", rel.book, "--subject-id", "9", "--skip-updates"]
        if args.ensure_catalog and not args.execute:
            cmd.append("--ensure-catalog")
        if args.execute:
            cmd.append("--execute")
        sync.main(cmd, release=rel)
        if not args.execute:
            return
    report = rel.verify()
    update_excel(report, rel.cache, LEDGER)


if __name__ == "__main__":
    main()
