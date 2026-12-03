#!/usr/bin/env python3
"""把 Dot 的真实清单改动转换为私库执行器的小补丁；不联网、不提交。"""
import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess
import tempfile

from Dot审核身份 import verify_new_reviews

MANIFEST = "OC_Twilight_Observer/04_制作/漫画生产清单.json"
REQUESTS = "OC_Twilight_Observer/04_制作/Dot执行请求"


def git_blob(raw):
    return hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest()


def prepare(base_commit, base_file, updated_file, job_id, output_root, checks=None, repo_root=None):
    if not re.fullmatch(r"[0-9a-f]{40}", base_commit):
        raise ValueError("须使用取回原清单时固定的完整提交")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}", job_id):
        raise ValueError("job_id 格式错误")
    before, after = base_file.read_bytes(), updated_file.read_bytes()
    previous, candidate = json.loads(before), json.loads(after)
    for data in (previous, candidate):
        if not isinstance(data, dict) or data.get("schema_version") != 1:
            raise ValueError("输入须为原有生产清单，不能传单个页面或摘要")
    if before == after:
        raise ValueError("清单没有变化，无需创建回写请求")
    verify_new_reviews(repo_root or output_root, previous, candidate)
    directory = output_root / REQUESTS
    request_path, patch_path = directory / f"{job_id}.json", directory / f"{job_id}.patch"
    if request_path.exists() or patch_path.exists():
        raise ValueError("请求ID已使用；不要覆盖已有请求")
    with tempfile.TemporaryDirectory(prefix="dot-manifest-diff-") as scratch:
        root = Path(scratch)
        def git(*args):
            return subprocess.run(["git", "-c", "core.quotePath=false", "-c", "core.autocrlf=false", *args], cwd=root,
                                  check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout
        git("init", "-q", "--template=")
        target = root / MANIFEST
        target.parent.mkdir(parents=True)
        target.write_bytes(before)
        git("add", "--", MANIFEST)
        target.write_bytes(after)
        patch = git("diff", "--full-index", "--no-ext-diff", "--", MANIFEST)
    if not 0 < len(patch) <= 16 * 1024 * 1024:
        raise ValueError("补丁为空或超过连接器 16 MiB 上限；保留原格式，仅更新本次对象后重新生成")
    request = {
        "schema_version": 1, "job_id": job_id, "operation": "apply_manifest",
        "base_commit": base_commit, "checks": checks or [],
        "patch": {"path": f"{REQUESTS}/{job_id}.patch", "sha256": hashlib.sha256(patch).hexdigest(),
                  "base_manifest_blob": git_blob(before), "result_sha256": hashlib.sha256(after).hexdigest()},
    }
    directory.mkdir(parents=True, exist_ok=True)
    # 使用独占创建，防止续接时覆盖另一个已经交接的同名请求。
    with patch_path.open("xb") as stream:
        stream.write(patch)
    try:
        with request_path.open("x", encoding="utf-8") as stream:
            stream.write(json.dumps(request, ensure_ascii=False, indent=2) + "\n")
    except BaseException:
        patch_path.unlink()
        raise
    return {"job_id": job_id, "request": str(request_path.resolve()), "patch": str(patch_path.resolve()),
            "patch_bytes": len(patch), "manifest_bytes": len(after), "sent": False}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-commit", required=True)
    parser.add_argument("--base-file", type=Path, required=True, help="本轮固定提交中完整还原、尚未修改的清单")
    parser.add_argument("--updated-file", type=Path, required=True, help="仅合入真实新事实的完整清单")
    parser.add_argument("--job-id", required=True)
    parser.add_argument("--output-root", type=Path, required=True)
    parser.add_argument("--checks-json", type=Path, help="可选正式检查对象列表；没有时仍运行结构检查")
    parser.add_argument("--repo-root", type=Path, help="真实账本、返修原图和审核证据所在的仓库根目录，默认使用 --output-root")
    args = parser.parse_args()
    checks = json.loads(args.checks_json.read_bytes()) if args.checks_json else []
    if not isinstance(checks, list):
        parser.error("checks 须为列表")
    print(json.dumps(prepare(args.base_commit, args.base_file, args.updated_file, args.job_id,
                             args.output_root, checks), ensure_ascii=False))


if __name__ == "__main__":
    main()
