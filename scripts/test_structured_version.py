"""Exercise version selection and writeback with no real datasets or network."""
import json
import sys
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import sync_to_online as sync
import weixue_builder
from structured_version import LABEL, book_lock, check_map, resolve_version


class VersionTest(unittest.TestCase):
    def test_cross_session_books(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "workspaces"
            folder.mkdir()
            file = folder / "manifest.json"
            file.write_text(json.dumps(dict(documents=[{"id":"A"}, {"id":"B"}])))
            code = """
import sys
from structured_version import book_lock, record_binding
root, name = sys.argv[1:]
with book_lock(root, name):
    record_binding(root, {'id': name}, dict(bound=11, cv_id=2))
"""
            def child(name):
                return subprocess.run([sys.executable, "-B", "-c", code, tmp, name],
                                      cwd=Path(__file__).resolve().parent, capture_output=True, timeout=10)
            with book_lock(tmp, "A"):
                self.assertNotEqual(child("a").returncode, 0)
                self.assertEqual(child("B").returncode, 0)
            self.assertEqual(child("A").returncode, 0)
            self.assertEqual([d["onlineCount"] for d in json.loads(file.read_bytes())["documents"]], [11,11])

    def test_isolated_sync(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "workspaces"
            original = ws / "DEMO"
            new = original / "review/new"
            (new / "mod").mkdir(parents=True)
            (original / "full_book_items.json").write_text("untouched")
            card = dict(id="DEMO_structured", sourceBookId="DEMO", versionLabel=LABEL,
                        buildId="v1", questionCount=1, defaultDatasetId="full",
                        chapters=[dict(datasetId=k) for k in ("full", "mod")])
            files = {"full": "full_book_items.json", "mod": "mod/items.json"}
            sets = [dict(id=k, versionLabel=LABEL, itemsUrl="/workspaces/DEMO/review/new/"+v)
                    for k, v in files.items()]
            manifest = ws / "manifest.json"
            manifest.write_text(json.dumps(dict(documents=[dict(id="DEMO"), card], datasets=sets)))
            with self.assertRaises(SystemExit):
                resolve_version(root, "DEMO_fields")
            stem = dict(type_code="question_stem", sort=1, label="(a)", text=[], item_key="S")
            leaf = dict(type_code="short_answer", sort=2, label="(i)", parent_key="S", text=[{}])
            ex = dict(type="structured", title="", item_list=[stem, leaf])
            entry = dict(type="structured", exercise=ex, content=[])
            row = dict(entry, id="mod_Q", _meta=dict(chapter_name="C", section_name="S", qnum=1))
            data = dict(book_id="DEMO", build_id="v1", chapter_version="demo", items=[row])
            (new/files["full"]).write_text(json.dumps(data))
            (new/files["mod"]).write_text(json.dumps(dict(items=[dict(row, id="Q")])))
            self.assertEqual(resolve_version(root, "DEMO")[0], new.resolve())
            package = new / "full_book_mcp_import.json"
            package.write_text(json.dumps(dict(list=[entry])))
            online = dict(id=777, type="structured", exercise=dict(
                tag=[dict(chapter_id=[8])], business_title_map=[dict(title="01")],
                type_id=16, item_list=[dict(stem, id=11, parent_id=0), dict(leaf, id=12, parent_id=11)]))
            catalog = dict(chapter_version_id=7, chapter_map={"C::S": 8}, qnum_map={"第1题": 9})
            def run(*flags):
                with patch.object(sys, "argv", ["test", "--book", "DEMO", *flags]):
                    sync.main()
            with (patch.object(sync, "ROOT", tmp), patch.object(weixue_builder, "ROOT", tmp),
                  patch.object(sync, "ensure_catalog", return_value=catalog),
                  patch.object(sync, "fetch_online_all", return_value=[online]),
                  patch.object(sync, "call_tool", return_value={"items": [
                      dict(typeCode="structured", id=16, canCreate=True)]})):
                with self.assertRaises(SystemExit):
                    run("--execute")
                run()
                package.write_text(package.read_text()+" ")
                with self.assertRaises(SystemExit):
                    run("--execute")
                run("--skip-updates")
                run("--execute", "--skip-updates")
                run("--backbind-only")
            for name in files.values():
                meta = json.loads((new/name).read_bytes())["items"][0]["_meta"]
                self.assertEqual((meta["online_id"], meta["online_cv_id"], meta["online_chapter_id"]),
                                 (777, 7, 8))
            old, active = json.loads(manifest.read_bytes())["documents"]
            self.assertEqual(old, {"id": "DEMO"})
            self.assertEqual(active["onlineBoundCount"], 1)
            self.assertEqual((original/files["full"]).read_text(), "untouched")
            self.assertFalse((original/"sync").exists())

    def test_bad_map(self):
        for value in (None, 7):
            with self.assertRaises(SystemExit):
                check_map([dict(id="a"), dict(id="b")],
                          [dict(local_id="a", online_id=7), dict(local_id="b", online_id=value)])


if __name__ == "__main__":
    unittest.main()
