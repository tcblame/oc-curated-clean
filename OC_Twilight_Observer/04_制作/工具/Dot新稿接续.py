#!/usr/bin/env python3
"""核对私库指定提交中的 DS 修订稿，逐篇接到原图位，私稿不进入生产仓。"""
import argparse
from datetime import datetime
from functools import lru_cache
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys

import 漫画清单存储 as storage
from Dot本轮待办 import storyboard_handoff_error
from 漫画生产清单 import ROOT, check_manifest, reader_recheck_status


def require(value, why):
    if not value:
        raise ValueError(why)


def timestamp(value):
    stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    require(stamp.utcoffset() is not None, "时间缺少时区")
    return stamp


def git_files(repo):
    """每篇一次批读私库固定提交的五份原件，拒绝改用工作区文件。"""
    def git(*args):
        return subprocess.check_output(["git", "-C", repo, *args], stderr=subprocess.DEVNULL)
    origin = git("remote", "get-url", "origin").decode().strip().removesuffix(".git")
    require(origin in {"https://github.com/tcblame/oc-curated", "git@github.com:tcblame/oc-curated"},
            "请指定 oc-curated 私库")

    @lru_cache(maxsize=16)
    def read(commit, record):
        require(re.fullmatch(r"[a-f0-9]{40}", commit), "私库版本不合法")
        directory = str(PurePosixPath(record).parent)
        tree = git("ls-tree", "-rz", commit, "--", directory + "/")
        files = {}
        for line in tree.split(b"\0"):
            if line:
                attr, path = line.split(b"\t", 1)
                mode, kind, oid = attr.split()
                if mode in (b"100644", b"100755") and kind == b"blob":
                    files[path.decode()] = oid.decode()
        return files

    @lru_cache(maxsize=16)
    def content(oid):
        return git("cat-file", "blob", oid)

    def load(ref, names):
        files = read(ref["commit"], ref["record"])
        require(all(name in files for name in names), "固定私库提交缺少交接原件")
        if len(names) == 1:
            return [content(files[names[0]])]
        ids = [files[name] for name in names]
        raw = subprocess.check_output(["git", "-C", repo, "cat-file", "--batch"],
                                      input=("\n".join(ids) + "\n").encode(), stderr=subprocess.DEVNULL)
        parts = []
        pos = 0
        for oid in ids:
            end = raw.index(b"\n", pos)
            got, kind, length = raw[pos:end].decode().split()
            require((got, kind) == (oid, "blob"), "交接对象身份不符")
            pos = end + 1
            parts.append(raw[pos:pos + int(length)])
            pos += int(length) + 1
        return parts
    return load


def verify(entry, story, opened_at, load):
    ref = entry["author_handoff"]
    sid = story["story_id"]
    record, = load(ref, [ref["record"]])
    matches = [r for r in json.loads(record)["stories"] if r["story_id"] == sid]
    require(len(matches) == 1, "交接条目缺失或重复")
    row = matches[0]
    require(row["cycle_id"] == story["cycle_id"] and row["text_owner"] == "DS"
            and row["state"] == "ready_for_dot_storyboard"
            and row["board_status"] == "prepared_for_visual_reference_check", "未完成 DS 审稿和分镜交接")
    require(timestamp(opened_at) < timestamp(row["reviewed_at"]) <= datetime.now().astimezone(),
            "须在本次整读之后完成文字核验")
    folder = PurePosixPath(ref["record"]).parent / sid
    keys = ("story", "task", "storyboard", "task_spec")
    names = [row[k + "_path"] for k in keys] + [row["source_receipt"]]
    require(len(set(names)) == 5 and all(PurePosixPath(n).parent == folder for n in names),
            "须绑定同篇独立文件")
    raw = load(ref, names)
    for k, buf in zip(keys, raw):
        require(buf.strip() and hashlib.sha256(buf).hexdigest() == row[k + "_sha256"], f"{k} 摘要不符")
    require(ref["story_sha256"] == row["story_sha256"], "正文与生产交接不符")
    receipt = json.loads(raw[4])
    spec = json.loads(raw[3])
    require(receipt["story_id"] == sid and receipt["text_owner"] == "DS"
            and receipt["story_sha256"] == row["story_sha256"] and receipt["task_sha256"] == row["task_sha256"],
            "DS 回执与文稿不符")
    attempts = receipt["attempts"]
    require(attempts and all(a["attempt"].startswith(sid + "_") and a["content"].strip()
            and a["model"].lower().startswith("deepseek")
            and timestamp(a["completed_at"]) <= timestamp(row["reviewed_at"]) for a in attempts)
            and spec["source_revision"] == attempts[-1]["attempt"], "DS 原始回稿或修订号不符")
    require(spec["task_id"] == sid == spec["budget_id"] and spec["source_sha256"] == row["story_sha256"]
            and spec["source_prose_unchanged"] is True and spec["quoted_source_text_complete"] is True
            and spec["story_title"] == row["title"] and spec["source_story"] == names[0]
            and spec["author_task"] == names[1] and spec["source_receipt"] == names[4],
            "分镜未绑定本篇正文、制作任务与回执")
    pages = spec["pages"]
    require([p["image_id"] for p in pages] == story["base_image_ids"]
            and len(pages) == row["page_count"] == spec["page_count"], "页序与原图位不符")
    panels = [panel for page in pages for panel in page["panels"]]
    require(len(panels) == row["panel_count"] == spec["total_panels"] and all(p["panels"] for p in pages),
            "分镜格数不符")
    lines = raw[0].decode().splitlines()
    text_count = 0
    for panel in panels:
        for quote in panel["dialogue"] + panel["signs"]:
            line = quote["source_line"]
            require(type(line) is int and 1 <= line <= len(lines) and quote["text"].strip()
                    and quote["text"] in lines[line - 1], "入画文字无法在 DS 原文指定行复核")
            text_count += 1
    proof = {k: row[k] for k in ("story_path", "task_path", "source_receipt", "storyboard_path",
                                  "task_spec_path", "story_sha256", "task_sha256", "storyboard_sha256",
                                  "task_spec_sha256", "reviewed_at", "page_count", "panel_count")}
    return dict(proof, commit=ref["commit"], source_revision=spec["source_revision"],
                source_receipt_sha256=hashlib.sha256(raw[4]).hexdigest(), text_count=text_count,
                new_story=row["title"] != story["title"])


def advance(data, load, only=None):
    result = {"accepted": [], "blocked": {}, "pages": 0, "panels": 0, "texts": 0}
    task = data["reader_recheck"]
    stories = {s["story_id"]: s for s in data["stories"]}
    images = {i["image_id"]: i for i in data["images"]}
    for entry in task["stories"]:
        sid = entry["story_id"]
        if (only and sid not in only) or "author_handoff" not in entry or entry["text_status"] != "revision_required":
            continue
        try:
            story = stories[sid]
            status = reader_recheck_status(data, story, images)
            error = storyboard_handoff_error(entry, story, status, images)
            require(not error, error)
            receipt = verify(entry, story, task["opened_at"], load)
        except (OSError, ValueError, TypeError, KeyError, AttributeError, subprocess.CalledProcessError) as exc:
            result["blocked"][sid] = str(exc) if type(exc) is ValueError else "私库文件、格式或回执不可核验"
            continue
        # 旧 source_story 是原图、调用账本和发布路径的锚点；现行私稿独立绑定，不能覆盖原件。
        entry.update(text_status="revised", revised_at=receipt["reviewed_at"], verified_revision=receipt)
        result["accepted"].append(sid)
        for key, name in (("pages", "page_count"), ("panels", "panel_count"), ("texts", "text_count")):
            result[key] += receipt[name]
    return result


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--archive", type=Path, required=True)
    p.add_argument("--story", action="append", help="仅接续指定篇，可重复")
    p.add_argument("--apply", action="store_true", help="写入清单并同步镜像，默认只核对")
    args = p.parse_args()
    path = ROOT / storage.MANIFEST
    before = storage.read_bytes(path)
    data = json.loads(before)
    if args.story:
        require(set(args.story) <= {e["story_id"] for e in data["reader_recheck"]["stories"] if "author_handoff" in e},
                "未找到指定篇目的作者交接")
    result = advance(data, git_files(args.archive), args.story)
    if result["accepted"] and args.apply:
        errors = check_manifest(data)
        require(not errors, str(errors[:2]))
        require(storage.read_bytes(path) == before, "核对期间清单已更新，请从最新提交重试")
        result["changed"] = storage.write(ROOT, (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode())
    print(json.dumps(result, ensure_ascii=False))
    return 1 if result["blocked"] else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        sys.exit(str(error))
