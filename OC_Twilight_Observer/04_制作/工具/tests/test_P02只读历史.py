import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from zipfile import ZipFile


ENTRY = Path(__file__).resolve().parents[1] / "P02只读历史.py"
spec = importlib.util.spec_from_file_location("p02_history", ENTRY)
history = importlib.util.module_from_spec(spec)
spec.loader.exec_module(history)


class HistoryTests(unittest.TestCase):
    def test_pinned_offline_gates_exclude_unread_blobs_and_preserve_ancestry(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch) / "producer"
            root.mkdir()
            def git(*args):
                return history.value(root, *args)
            git("init", "-q", "--template=")
            git("config", "user.name", "fixture")
            git("config", "user.email", "fixture@example.invalid")
            book = history.PROJECT + "02_故事/本篇/原生调用事实.jsonl"
            workorder = history.PROJECT + "04_制作/日志/任务.json"
            prompt = history.PROJECT + "04_制作/日志/新稿.txt"
            unread = history.TOOLS + "旧的外部渠道.py"
            def write(path, data):
                target = root / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(data, encoding="utf-8")
            write(book, "{\"old\":true}\n")
            write(unread, "secret = '" + "sk-" + "x" * 40 + "'")
            git("add", "--", book, unread)
            git("commit", "-qm", "old sources")
            base = git("rev-parse", "HEAD")
            secret_oid = git("rev-parse", base + ":" + unread)
            order = {"work_order_id": history.ORDER, "source_record": workorder, "image_ids": [history.IMAGE]}
            write(history.MANIFEST, json.dumps({"schedule": {"dot": {"batch_workflow": {"incremental_work_orders": [order]}}}}))
            write(history.REQUEST, json.dumps({"target_id": history.IMAGE, "prompt_path": prompt}))
            write(prompt, "新的正式提示词")
            write(book, "{\"new\":true}\n")
            write(workorder, "{}")
            write(history.ARCHIVE, "# fixture dependency\n")
            write(history.GATE, f'''import json, subprocess
from pathlib import Path
subprocess.run(["git", "merge-base", "--is-ancestor", "{base}", "HEAD"], check=True)
assert subprocess.check_output(["git", "show", "{base}:{book}"]) == b'{{"old":true}}\\n'
assert subprocess.check_output(["git", "show", ":{book}"]) == b'{{"new":true}}\\n'
assert subprocess.check_output(["git", "ls-tree", "-rz", "--name-only", "HEAD", "--", "{history.PROJECT}02_故事"])
assert Path({prompt!r}).is_file()
print(json.dumps({{"ok": True}}))
''')
            shutil.copyfile(ENTRY, root / history.SELF)
            git("add", "--", history.PROJECT)
            git("commit", "-qm", "fixed production tip")
            tip = git("rev-parse", "HEAD")
            bundle = Path(scratch) / "P02.pyz"
            history.build(root, tip, bundle)
            with ZipFile(bundle) as z:
                self.assertEqual(set(z.namelist()), {"__main__.py", "snapshot.json", "objects.pack"})
            offline = Path(scratch) / "offline"
            subprocess.run([sys.executable, str(bundle), "restore", "--expected-tip", tip, "--dest", str(offline)],
                           env=history.clean_env(), capture_output=True, check=True)
            self.assertEqual(history.value(offline, "rev-parse", "HEAD"), tip)
            self.assertEqual(history.value(offline, "remote"), "")
            self.assertFalse((offline / ".git/objects/info/alternates").exists())
            self.assertNotEqual(history.git(offline, "cat-file", "-e", secret_oid, check=False).returncode, 0)
            packed = history.value(offline, "cat-file", "--batch-all-objects", "--batch-check=%(objectname)").splitlines()
            altered = Path(scratch) / "unapproved.pyz"
            extra = history.git(root, "pack-objects", "--stdout", data=("\n".join([*packed, secret_oid]) + "\n").encode()).stdout
            with ZipFile(bundle) as source, ZipFile(altered, "w") as replacement:
                for member in source.namelist():
                    replacement.writestr(member, extra if member == "objects.pack" else source.read(member))
            with self.assertRaisesRegex(ValueError, "未登记"):
                history.restore(altered, tip, Path(scratch) / "unapproved")
            self.assertFalse((Path(scratch) / "unapproved").exists())
            with self.assertRaisesRegex(ValueError, "空"):
                history.restore(bundle, tip, offline)
            with self.assertRaisesRegex(ValueError, "固定提交"):
                history.restore(bundle, "0" * 40, Path(scratch) / "wrong-head")

    def test_rejects_unapproved_blob_paths(self):
        for path in [".git/config", history.TOOLS + "旧的外部渠道.py", history.PROJECT + "04_制作/日志/../../secret.txt"]:
            with self.subTest(path=path), self.assertRaises(ValueError):
                history.allowed_blob(path)


if __name__ == "__main__":
    unittest.main()
