#!/usr/bin/env python3
"""构建/还原录音 P02 两道正式门禁所需的只读 Git 历史（SHA-1 对象库）。"""
import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import runpy
import subprocess
import sys
import tempfile
from zipfile import ZipFile, ZipInfo


PROJECT = "OC_Twilight_Observer/"
TOOLS = PROJECT + "04_制作/工具/"
SELF = TOOLS + "P02只读历史.py"
GATE = TOOLS + "漫画生产清单.py"
ARCHIVE = TOOLS + "漫画提示词留档.py"
MANIFEST = PROJECT + "04_制作/漫画生产清单.json"
ORDER = "READER-20261201-SEVEN"
IMAGE = "DS20261126-08-P02"
REQUEST = PROJECT + "04_制作/日志/20261201_十篇通读返修/READER-20261201-SEVEN-R01/DS20261126-08-P02/拟发请求.json"
GATES = [["--gate", "batch", "--step", "repair", "--work-order", ORDER, "--image", IMAGE],
         ["--gate", "prompt-plan", "--image", IMAGE, "--request", REQUEST]]
OID = re.compile(r"[0-9a-f]{40}\Z")
SECRET = re.compile(rb"sk-(?:proj-)?[A-Za-z0-9_-]{24,}|-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----|gh[pousr]_[A-Za-z0-9]{25,}|github_pat_[A-Za-z0-9_]{25,}")


def clean_env():
    return {"PATH": os.defpath, "LC_ALL": "C.UTF-8", "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_NO_REPLACE_OBJECTS": "1", "GIT_NO_LAZY_FETCH": "1",
            "GIT_ALLOW_PROTOCOL": "", "GIT_TERMINAL_PROMPT": "0", "PYTHONDONTWRITEBYTECODE": "1"}


def git(root, *args, data=None, check=True):
    return subprocess.run(["git", *args], cwd=root, env=clean_env(), input=data, capture_output=True, check=check)


def value(root, *args):
    return git(root, *args).stdout.decode().strip()


def oid(value):
    if not isinstance(value, str) or not OID.fullmatch(value):
        raise ValueError("要求完整的 SHA-1 对象 ID")
    return value


def data_path(name):
    if (not name.startswith(PROJECT) or any(not p or p in {".", "..", ".git"} for p in name.split("/"))
            or any(c in name for c in "\\:\0\n\r") or ".env" in name.lower()):
        raise ValueError("文件不在本次项目范围")
    return name


def allowed_blob(name):
    data_path(name)
    if (name not in {SELF, GATE, ARCHIVE, MANIFEST} and not (
            name.startswith((PROJECT + "02_故事/", PROJECT + "04_制作/日志/")) and
            (name.endswith("/原生调用事实.jsonl") or PurePosixPath(name).suffix in {".txt", ".json"}))):
        raise ValueError(f"门禁读取了未纳入范围的文件：{name}")


def trace_gate(root, args, output):
    calls = []
    def observe(event, detail):
        if event == "subprocess.Popen":
            executable, argv = detail[:2]
            if executable != "git" or not isinstance(argv, (tuple, list)):
                raise ValueError("预检出现非 Git 外部进程")
            calls.append(list(argv[1:]))
    sys.addaudithook(observe)
    sys.path.insert(0, str(root / TOOLS))
    sys.argv = [str(root / GATE), *args]
    try:
        runpy.run_path(sys.argv[0], run_name="__main__")
    finally:
        output.write_text(json.dumps(calls, ensure_ascii=False), encoding="utf-8")


def inspect_gates(repo, tip, tmp, working):
    # 仅构建阶段借用源对象库；真实的正式脚本、工单和工作文件均取自指定提交。
    probe = tmp / "probe"
    probe.mkdir()
    git(probe, "init", "-q", "--template=")
    objects = value(repo, "rev-parse", "--path-format=absolute", "--git-path", "objects")
    (probe / ".git/objects/info/alternates").write_text(objects + "\n", encoding="utf-8")
    git(probe, "update-ref", "--no-deref", "HEAD", tip)
    git(probe, "read-tree", tip)
    for path in working:
        materialize(probe, path, git(repo, "show", tip + ":" + path).stdout)
    trace = []
    for n, args in enumerate(GATES):
        out = tmp / f"trace-{n}.json"
        cmd = [sys.executable, "-B", str(Path(__file__).resolve()), "_trace", str(out), *args]
        run = subprocess.run(cmd, cwd=probe, env=clean_env(), capture_output=True)
        if run.returncode or not json.loads(run.stdout).get("ok"):
            raise ValueError(f"指定提交的正式 {args[1]} 门禁未通过，未打包：" + (run.stdout + run.stderr).decode()[-1800:])
        trace.append(json.loads(out.read_text(encoding="utf-8")))
    return trace


def materialize(root, path, raw):
    target = root / data_path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(raw)


class Inventory:
    def __init__(self, repo, tip):
        self.repo = repo
        self.tip = tip
        self.objects = {tip: "commit"}
        self.commits = {"HEAD": tip, tip: tip}
        self.root_trees = {}
        self.entries = {}
        self.index = {}
        self.blobs = set()
        self.expand = set()

    def commit(self, ref):
        if ref not in self.commits:
            if not re.fullmatch(r"(?:[a-f0-9]{7,40}|HEAD)\^?", ref):
                raise ValueError(f"非预期提交引用：{ref}")
            self.commits[ref] = value(self.repo, "rev-parse", "--verify", ref.replace("HEAD", self.tip) + "^{commit}")
        commit = self.commits[ref]
        self.objects[commit] = "commit"
        return commit

    def children(self, tree):
        if tree not in self.entries:
            entries = {}
            for row in git(self.repo, "ls-tree", "-z", tree).stdout.split(b"\0"):
                if row:
                    descriptor, name = row.split(b"\t", 1)
                    mode, kind, obj = descriptor.decode().split()
                    entries[name.decode()] = (mode, kind, obj)
            self.entries[tree] = entries
        return self.entries[tree]

    def path(self, ref, path, *, need_blob=False, recursive=False):
        commit = self.commit(ref or "HEAD")
        if commit not in self.root_trees:
            self.root_trees[commit] = value(self.repo, "rev-parse", commit + "^{tree}")
        kind, obj = "tree", self.root_trees[commit]
        for part in PurePosixPath(data_path(path)).parts:
            if kind != "tree":
                return
            self.objects[obj] = "tree"
            entry = self.children(obj).get(part)
            if not entry:
                return
            mode, kind, obj = entry
        if kind == "tree" and recursive:
            self.objects[obj] = "tree"
            # ls-tree -r requires every descendant tree, including those whose blob contents are never read.
            for row in git(self.repo, "ls-tree", "-rtd", "-z", obj).stdout.split(b"\0"):
                if row:
                    self.objects[row.split(b"\t", 1)[0].split()[2].decode()] = "tree"
        elif need_blob:
            allowed_blob(path)
            if kind != "blob" or mode not in {"100644", "100755"}:
                raise ValueError(f"预期普通文件：{path}")
            self.objects[obj] = "blob"
            self.blobs.add((commit, path, obj))
            if not ref:
                self.index[path] = [mode, obj]

    def record(self, args):
        op, *a = args
        if op == "show" and len(a) == 1 and ":" in a[0]:
            rev, path = a[0].split(":", 1)
            self.path(rev, path, need_blob=True)
        elif op == "show" and a[:2] == ["-s", "--format=%cI"]:
            # git show -s 仍会遍历该提交相对父提交变动的树；它不需要任何内容 blob。
            commit = self.commit(a[2])
            parents = value(self.repo, "rev-list", "--parents", "-1", commit).split()[1:]
            for ref in [commit, *parents]:
                self.objects[value(self.repo, "rev-parse", ref + "^{tree}")] = "tree"
            for parent in parents:
                rows = git(self.repo, "diff-tree", "--raw", "--no-abbrev", "-r", "-t", "--no-renames", parent, commit).stdout
                for row in rows.splitlines():
                    old_mode, mode, old, new = row.split(b"\t", 1)[0].lstrip(b":").split()[:4]
                    for m, obj in ((old_mode, old), (mode, new)):
                        if m == b"040000":
                            self.objects[obj.decode()] = "tree"
        elif op == "ls-tree" and "--" in a:
            sep = a.index("--")
            for path in a[sep+1:]:
                self.path(a[sep-1], path, recursive=True)
        elif op == "merge-base" and a[:1] == ["--is-ancestor"]:
            before, after = map(self.commit, a[1:])
            if git(self.repo, "merge-base", "--is-ancestor", before, after, check=False).returncode != 0:
                raise ValueError("门禁使用了本工具尚未支持的非祖先关系")
            self.expand.update(value(self.repo, "rev-list", "--ancestry-path", before + ".." + after).split())
        elif op == "rev-parse" and a == ["--verify", "HEAD"]:
            pass
        elif op == "ls-files" and a == ["-z", "--", ":(glob)**/原生调用事实.jsonl"]:
            for name in git(self.repo, "ls-tree", "--name-only", "-rz", self.tip, "--", PROJECT.rstrip("/")).stdout.split(b"\0"):
                if name.endswith("/原生调用事实.jsonl".encode()):
                    self.path("", name.decode(), need_blob=True)
        else:
            raise ValueError(f"正式门禁出现尚未支持的 Git 操作：{op} {a[:3]}")

    def shallow(self):
        # 每条祖先路径中的内部节点保留真实的所有父提交，路径外的父节点只作浅历史边界。
        rows = value(self.repo, "rev-list", "--parents", self.tip).splitlines()
        for row in rows:
            entry, *parents = row.split()
            if entry in self.expand:
                self.objects.update(dict.fromkeys([entry, *parents], "commit"))
        return sorted(k for k, t in self.objects.items() if t == "commit" and k not in self.expand)


def build(repo, tip, output, trace_path=None):
    oid(tip)
    if value(repo, "rev-parse", "--verify", tip + "^{commit}") != tip:
        raise ValueError("指定的对象不是提交")
    loader = git(repo, "show", f"{tip}:{SELF}").stdout
    if loader != Path(__file__).read_bytes():
        raise ValueError("请使用选定提交中完全相同的构建程序")
    manifest = json.loads(git(repo, "show", tip + ":" + MANIFEST).stdout)
    order, = [o for o in manifest["schedule"]["dot"]["batch_workflow"]["incremental_work_orders"] if o["work_order_id"] == ORDER]
    req = json.loads(git(repo, "show", tip + ":" + REQUEST).stdout)
    if req.get("target_id") != IMAGE or IMAGE not in order["image_ids"]:
        raise ValueError("此提交未登记目标图位和请求")
    working = sorted({SELF, GATE, ARCHIVE, MANIFEST, REQUEST, order["source_record"], req["prompt_path"]})
    for path in working:
        allowed_blob(path)
    with tempfile.TemporaryDirectory() as scratch:
        tmp = Path(scratch)
        calls = inspect_gates(repo, tip, tmp, working)
        inventory = Inventory(repo, tip)
        for path in working:
            inventory.path("", path, need_blob=True)
        for args in sorted({tuple(a) for trace in calls for a in trace}):
            inventory.record(args)
        shallow = inventory.shallow()
        for obj in {entry[2] for entry in inventory.blobs}:
            if SECRET.search(git(repo, "cat-file", "blob", obj).stdout):
                raise ValueError(f"所需 blob 被识别为含凭据，未导出：{obj}")
        # 还原端逐项用真实提交树核实所有 blob，包括未展开的历史账本和提示词。
        proofs = {obj: [commit, path] for commit, path, obj in sorted(inventory.blobs)}
        meta = {"format_version": 1, "tip": tip, "shallow": shallow, "index": inventory.index,
                "working_files": working, "blob_proofs": proofs}
        objects = ("\n".join(sorted(inventory.objects)) + "\n").encode()
        pack = git(repo, "-c", "pack.threads=1", "pack-objects", "--stdout", "--no-reuse-delta", "--no-reuse-object", data=objects).stdout
        bundle = tmp / "bundle.pyz"
        with ZipFile(bundle, "w") as z:
            for name, raw in [("__main__.py", loader), ("snapshot.json", json.dumps(meta, sort_keys=True, ensure_ascii=False).encode()), ("objects.pack", pack)]:
                z.writestr(ZipInfo(name), raw)
        # 只交付能在干净、完全离线的 Git 库运行两道正式门禁的包。
        check = tmp / "offline"
        restore(bundle, tip, check)
        for args in GATES:
            run = subprocess.run([sys.executable, "-B", GATE, *args], cwd=check, env=clean_env(), capture_output=True)
            if run.returncode or not json.loads(run.stdout).get("ok"):
                raise ValueError("离线验收失败：" + (run.stdout + run.stderr).decode()[-1800:])
        with tempfile.TemporaryDirectory(dir=output.parent) as delivery:
            ready = Path(delivery) / "bundle.pyz"
            ready.write_bytes(bundle.read_bytes())
            os.link(ready, output)
        if trace_path:
            trace_path.write_text(json.dumps({"tip": tip, "calls": calls, "blobs": sorted(inventory.blobs), "objects": inventory.objects}, ensure_ascii=False), encoding="utf-8")
    return {"tip": tip, "object_count": len(inventory.objects), "blob_count": len({b[2] for b in inventory.blobs}), "bytes": output.stat().st_size}


def restore(bundle, tip, dest):
    oid(tip)
    if dest.is_symlink() or (dest.exists() and (not dest.is_dir() or any(dest.iterdir()))):
        raise ValueError("还原目录须为空")
    with ZipFile(bundle) as z:
        if sorted(z.namelist()) != ["__main__.py", "objects.pack", "snapshot.json"]:
            raise ValueError("快照成员不符")
        meta = json.loads(z.read("snapshot.json"))
        if meta["format_version"] != 1 or meta["tip"] != tip:
            raise ValueError("固定提交不匹配")
        dest.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=dest.parent) as scratch:
            root = Path(scratch) / "repo"
            root.mkdir()
            git(root, "init", "-q", "--template=")
            git(root, "index-pack", "--stdin", data=z.read("objects.pack"))
            (root / ".git/shallow").write_text("".join(oid(k) + "\n" for k in meta["shallow"]), encoding="ascii")
            git(root, "update-ref", "--no-deref", "HEAD", tip)
            if git(root, "show", tip + ":" + SELF).stdout != z.read("__main__.py"):
                raise ValueError("归档程序与固定提交不同")
            packed = value(root, "cat-file", "--batch-all-objects", "--batch-check=%(objectname) %(objecttype)").splitlines()
            actual = {line.split()[0] for line in packed if line.endswith(" blob")}
            if actual != set(meta["blob_proofs"]) or any(line.endswith(" tag") for line in packed):
                raise ValueError("对象包包含未登记内容或缺失所需 blob")
            for entry, (revision, path) in meta["blob_proofs"].items():
                allowed_blob(path)
                if (value(root, "rev-parse", oid(revision) + ":" + path) != oid(entry)
                        or git(root, "merge-base", "--is-ancestor", revision, tip, check=False).returncode
                        or SECRET.search(git(root, "cat-file", "blob", entry).stdout)):
                    raise ValueError("内容证明不属于固定历史或含凭据")
            rows = []
            for path, (mode, entry) in meta["index"].items():
                allowed_blob(path)
                proof = git(root, "ls-tree", "-z", tip, "--", path).stdout
                if mode not in {"100644", "100755"} or proof != f"{mode} blob {oid(entry)}\t{path}\0".encode():
                    raise ValueError("索引文件与固定 Git 树不符")
                rows.append(f"{mode} {entry}\t{path}\0".encode())
            git(root, "update-index", "-z", "--index-info", data=b"".join(rows))
            for path in meta["working_files"]:
                materialize(root, path, git(root, "cat-file", "blob", meta["index"][path][1]).stdout)
                if meta["index"][path][0] == "100755":
                    (root / path).chmod(0o755)
            root.replace(dest)
    return {"tip": tip, "directory": str(dest)}


def main():
    if len(sys.argv) > 2 and sys.argv[1] == "_trace":
        trace_gate(Path.cwd(), sys.argv[3:], Path(sys.argv[2]))
        return
    cli = argparse.ArgumentParser(description=__doc__)
    sub = cli.add_subparsers(dest="action", required=True)
    make = sub.add_parser("build")
    make.add_argument("--tip", required=True)
    make.add_argument("--output", required=True, type=Path)
    make.add_argument("--trace", type=Path)
    take = sub.add_parser("restore")
    take.add_argument("--expected-tip", required=True)
    take.add_argument("--dest", required=True, type=Path)
    take.add_argument("--bundle", type=Path, help="外部可信脚本还原时指定快照文件，直接执行 .pyz 时自动采用自身")
    args = cli.parse_args()
    if args.action == "build":
        report = build(Path.cwd(), args.tip, args.output, args.trace)
    else:
        report = restore(args.bundle or Path(sys.argv[0]), args.expected_tip, args.dest)
    print(json.dumps(report, ensure_ascii=False))


if __name__ == "__main__":
    main()
