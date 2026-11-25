#!/usr/bin/env python3
"""只发布已本地提交的明确文字文件；远端有独立改动时拒绝覆盖。"""
import argparse
import base64
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[3]
REPO = "tcblame/oc-curated"
BRANCH = "codex/curated"
TEXT_SUFFIXES = {".md", ".txt", ".json", ".jsonl", ".py", ".ps1", ".toml"}
WINDOWS_POWERSHELL = Path("/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe")


def git(*args, check=True, data=None):
    return subprocess.run(["git", *args], cwd=ROOT, input=data, capture_output=True, check=check)


def api(endpoint, *, method="GET", body=None):
    # 本机WSL上传连续失败，同一blob经Windows原生HTTP验证成功；只切换网络上传。
    if method != "GET" and WINDOWS_POWERSHELL.is_file():
        return windows_api(endpoint, method=method, body=body)
    cmd = ["gh", "api", f"repos/{REPO}/{endpoint}", "--method", method]
    # 临时文件保存精确JSON，中文以标准JSON转义传输，不依赖stdin编码。
    with tempfile.TemporaryDirectory(prefix="oc-git-text-") as directory:
        if body is not None:
            payload = Path(directory) / "body.json"
            payload.write_text(json.dumps(body, ensure_ascii=True), encoding="ascii")
            if json.loads(payload.read_text(encoding="ascii")) != body:
                raise ValueError("GitHub请求正文往返不一致")
            cmd += ["--input", str(payload)]
        result = subprocess.run(cmd, capture_output=True, timeout=90)
    if result.returncode:
        try:
            error = json.loads(result.stdout)
            details = str(error.get("message", ""))[:240]
            fields = [{k: e.get(k) for k in ("resource", "field", "code")} for e in error.get("errors", []) if isinstance(e, dict)]
            details += " " + json.dumps(fields, ensure_ascii=False)
        except (ValueError, AttributeError):
            details = result.stderr.decode("utf-8", errors="replace").strip()[:300]
        details = re.sub(r"\b(?:github_pat_|gh[pousr]_|sk-)[A-Za-z0-9_-]+", "[REDACTED]", details)
        raise RuntimeError(f"GitHub操作失败：{method} {endpoint}；{details}；未核验远端前不称已同步")
    return json.loads(result.stdout)


def windows_api(endpoint, *, method, body):
    token = subprocess.run(["gh", "auth", "token", "--hostname", "github.com"],
                           capture_output=True, check=True, text=True).stdout.strip()
    if not token:
        raise RuntimeError("没有当前已授权GitHub凭据")
    packet = {"url": f"https://api.github.com/repos/{REPO}/{endpoint}", "method": method, "body": body, "token": token}
    script = Path(__file__).with_name("GitHub本机HTTP传输.ps1").read_text(encoding="utf-8")
    result = subprocess.run([str(WINDOWS_POWERSHELL), "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", script],
                            input=json.dumps(packet, ensure_ascii=True).encode("ascii"), capture_output=True, timeout=40)
    if result.returncode:
        raise RuntimeError("Windows本机HTTP进程失败；不输出凭据或原始异常")
    reply = json.loads(result.stdout.decode("utf-8-sig"))
    if not 200 <= reply.get("status", 0) < 300:
        try:
            message = str(json.loads(reply.get("body", "{}")).get("message", ""))[:240].replace(token, "[REDACTED]")
        except (ValueError, AttributeError):
            message = "响应未完成，先核实原请求"
        raise RuntimeError(f'Windows GitHub请求失败：{method} {endpoint}；HTTP {reply.get("status")}；{message}')
    return json.loads(reply["body"]) if reply.get("body") else {}


def make_tree_entries(changes):
    """先登记逐文件blob并核对字节身份，树请求只携带小型SHA索引。"""
    entries = []
    for change in changes:
        content = change["content"].encode("utf-8")
        expected = hashlib.sha1(b"blob " + str(len(content)).encode("ascii") + b"\0" + content).hexdigest()
        blob = api("git/blobs", method="POST", body={"content": base64.b64encode(content).decode("ascii"), "encoding": "base64"})
        if blob.get("sha") != expected:
            raise RuntimeError("远端文字blob与本地已提交字节不一致：" + change["path"])
        entries.append({"path": change["path"], "mode": change["mode"], "type": "blob", "sha": expected})
    return entries


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--paths-file", type=Path, required=True, help="确切仓库相对路径的JSON数组")
    parser.add_argument("--baseline", required=True, help="本次修改前本地提交，用于发现远端独立改动")
    parser.add_argument("--expected-remote-blobs", type=Path, help="已读取并逐文件合并的远端blob映射；仍逐项检查防止覆盖新变化")
    parser.add_argument("--message", required=True)
    parser.add_argument("--execute", action="store_true")
    args = parser.parse_args()
    paths = json.loads(args.paths_file.read_text(encoding="utf-8"))
    if not isinstance(paths, list) or not paths or len(paths) != len(set(paths)):
        raise ValueError("路径必须为非空且无重复的列表")
    source = git("rev-parse", "HEAD").stdout.decode().strip()
    baseline = git("rev-parse", args.baseline).stdout.decode().strip()
    expected = json.loads(args.expected_remote_blobs.read_text(encoding="utf-8")) if args.expected_remote_blobs else {}
    remote = api("branches/codex%2Fcurated")["commit"]["sha"]
    parent = api(f"git/commits/{remote}")
    tree = api(f'git/trees/{parent["tree"]["sha"]}?recursive=1')
    if tree.get("truncated"):
        raise RuntimeError("远端文件表不完整，不能确定冲突范围")
    remote_files = {r["path"]: r for r in tree["tree"] if r["type"] == "blob"}
    changes, conflicts = [], []
    for path in paths:
        if not isinstance(path, str) or Path(path).is_absolute() or ".." in Path(path).parts or Path(path).suffix.lower() not in TEXT_SUFFIXES:
            raise ValueError("只允许明确的仓库文字文件，不发布图片、删除或凭据")
        if git("diff", "--quiet", "HEAD", "--", path, check=False).returncode:
            raise RuntimeError(f"文件尚未本地提交：{path}")
        current = git("show", f"{source}:{path}").stdout
        if re.search(rb"\bsk-[A-Za-z0-9_-]{24,}\b", current):
            raise ValueError(f"疑似凭据，拒绝发布：{path}")
        text = current.decode("utf-8")
        current_sha = git("hash-object", "--stdin", data=current).stdout.decode().strip()
        previous = git("rev-parse", f"{baseline}:{path}", check=False)
        previous_sha = previous.stdout.decode().strip() if previous.returncode == 0 else None
        upstream = remote_files.get(path, {}).get("sha")
        if upstream == current_sha:
            continue
        if upstream and upstream != expected.get(path, previous_sha):
            conflicts.append(path)
        changes.append({"path": path, "mode": "100644", "type": "blob", "content": text})
    if conflicts:
        raise RuntimeError("远端有独立改动，先逐文件合并：" + ", ".join(conflicts))
    result = {"repository": REPO, "branch": BRANCH, "source_local_commit": source,
              "remote_parent": remote, "paths": [r["path"] for r in changes], "images_uploaded": 0}
    if not args.execute or not changes:
        result.update(mode="dry_run" if not args.execute else "already_synced")
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    entries = make_tree_entries(changes)
    new_tree = api("git/trees", method="POST", body={"base_tree": parent["tree"]["sha"], "tree": entries})
    commit = api("git/commits", method="POST", body={"message": args.message, "tree": new_tree["sha"], "parents": [remote]})
    api("git/refs/heads/codex/curated", method="PATCH", body={"sha": commit["sha"], "force": False})
    actual = api("branches/codex%2Fcurated")["commit"]["sha"]
    if actual != commit["sha"]:
        raise RuntimeError("远端在写入后再次变化，核对实际提交，不重复写入")
    result.update(mode="synced", remote_commit=actual, readback_matches=True)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, RuntimeError, subprocess.SubprocessError, UnicodeError) as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(1)
