"""把固定 Git 提交中的模型原件及精选登记精确暂存到隔离发布工作树。"""
import argparse
from hashlib import sha256
import json
from pathlib import Path, PurePosixPath
import re
import struct
import subprocess
from urllib.parse import unquote

from 漫画清单存储 import read_bytes, read_git


AREA = "OC_Twilight_Observer/04_制作"
MANIFEST = f"{AREA}/漫画生产清单.json"
STORIES = "OC_Twilight_Observer/02_故事"
COLLECTION = "精选作品"
RECORDS = "精选收录记录"
INDEX = "curated-images.json"
GALLERY = "精选画廊.md"
README = "README.md"
JOB_ID = r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}"
SHA1 = r"[0-9a-f]{40}"
PNG = b"\x89PNG\r\n\x1a\n"
LINK = re.compile(r"!?\[[^\]\n]*\]\((<?[^)\n]+>?)\)")
MAX_BLOB_BYTES = 100_000_000


def require(condition, message):
    if not condition:
        raise ValueError(message)


def git(work, *args, data=None):
    result = subprocess.run(["git", "--literal-pathspecs", *args], cwd=work, input=data, capture_output=True)
    require(result.returncode == 0, f"候选发布 git {args[0]} 失败（{result.returncode}）")
    return result.stdout


def path_value(value):
    require(isinstance(value, str) and value and not value.startswith("/")
            and all(not (ord(c) < 32 or c in "\\:") for c in value)
            and all(p and p not in {".", ".."} and p.casefold() != ".git" for p in value.split("/")),
            "候选发布路径无效")
    return PurePosixPath(value)


def tree_blob(work, tip, path):
    row = git(work, "ls-tree", "-z", tip, "--", path)
    if not row:
        return None
    meta, _, name = row.rstrip(b"\0").partition(b"\t")
    mode, kind, oid = meta.decode().split()
    require(name == path.encode() and (mode, kind) == ("100644", "blob"), f"需要 Git 普通文件：{path}")
    return oid


def blob_bytes(work, oid):
    require(oid is not None and int(git(work, "cat-file", "-s", oid)) <= MAX_BLOB_BYTES,
            "候选文件缺失或超过 Git 允许的大小")
    return git(work, "cat-file", "blob", oid)


def object_rows(rows, key):
    require(isinstance(rows, list), f"候选 {key} 登记必须是列表")
    result = {}
    for row in rows:
        value = row.get(key) if isinstance(row, dict) else None
        require(isinstance(value, str) and value and value not in result, f"候选 {key} 缺失或重复")
        result[value] = row
    return result


def page_ids(story, key):
    ids = story.get(key, [])
    require(isinstance(ids, list) and all(isinstance(i, str) and i for i in ids),
            f"故事页位登记格式错误：{key}")
    return ids


def target_kind(target):
    if target.name in {INDEX, GALLERY, README} and len(target.parts) == 1:
        return "index" if target.name == INDEX else "markdown"
    if target.parent == PurePosixPath(RECORDS) and target.suffix == ".json":
        return "record"
    if target.parent == PurePosixPath(COLLECTION) and target.suffix == ".png":
        return "gallery"
    if target.is_relative_to(STORIES) and target.parent.name == "AI同意" and target.suffix == ".png":
        return "story"
    raise ValueError(f"目标超出正式发布范围：{target}")


def readable_target(work, path, old_blob):
    target = work / path
    for component in target.relative_to(work).parents:
        parent = work / component
        require(not parent.is_symlink() and (not parent.exists() or parent.is_dir()),
                f"发布目标的父目录不是普通目录：{path}")
    require(not target.is_symlink() and (not target.exists() or target.is_file()),
            f"发布目标不是普通文件：{path}")
    require(target.exists() == (old_blob is not None), f"工作树的目标与固定 Git 提交不同：{path}")


def check_png(raw, image, path):
    identity = image.get("identity")
    size = (image.get("width"), image.get("height"))
    digest = sha256(raw).hexdigest()
    require(isinstance(identity, dict) and type(identity.get("bytes")) is int
            and all(type(side) is int and side > 0 for side in size)
            and len(raw) >= 33 and raw[:16] == PNG + b"\x00\x00\x00\x0dIHDR"
            and (identity.get("sha256"), identity.get("bytes")) == (digest, len(raw))
            and struct.unpack(">II", raw[16:24]) == size,
            f"PNG 字节、SHA-256 或尺寸与候选清单不符：{path}")
    return digest, len(raw)


def check_image(work, file, image, story, previous_path=None):
    source = PurePosixPath(file["source"])
    story_body = path_value(story.get("source_story"))
    require(story_body.is_relative_to(STORIES), "故事正文不在项目故事目录")
    root = story_body.parent
    working_original = (source.is_relative_to(root / "制作素材")
                        and source.parent.name.startswith("工作原图") and source.suffix == ".png")
    already_production = source.parent == root / "AI同意" and str(source) == previous_path
    require(working_original or already_production, f"图片来源须为同篇 Git 工作原图或原正式页：{source}")
    return check_png(blob_bytes(work, file["source_blob"]), image, file["target"])


def additions_only(before, candidate, path):
    """允许插入发布项目，同时保证旧 Markdown 的所有行按序保留。"""
    originals = iter(before.decode("utf-8").splitlines())
    pending = next(originals, None)
    added = []
    for line in candidate.decode("utf-8").splitlines():
        if pending is not None and line == pending:
            pending = next(originals, None)
        else:
            added.append(line)
    require(pending is None, f"不得移除或改写已有发布内容：{path}")
    return added


def check_gallery(work, staged, gallery, stories, images, old_images):
    if not gallery:
        require(not any(item["kind"] in {"index", "record", "markdown"} for item in staged.values()),
                "精选登记和画廊只能随本次正式精选图发布")
        return set()

    require({INDEX, GALLERY, README} <= staged.keys(), "精选图须一起提交索引、画廊和 README")
    index_item = staged[INDEX]
    old_rows = json.loads(blob_bytes(work, index_item["old_blob"]))
    index_rows = json.loads(blob_bytes(work, index_item["source_blob"]))
    object_rows(index_rows, "id")
    require(isinstance(old_rows, list) and index_rows[:len(old_rows)] == old_rows,
            "精选索引只能追加本次条目，已有登记须原样保留")
    known_paths = {row.get("path") for row in old_rows if isinstance(row, dict)}
    rows_by_path = object_rows(index_rows[len(old_rows):], "path")
    require(rows_by_path.keys() == gallery.keys() and not rows_by_path.keys() & known_paths,
            "新增精选索引须逐一对应本次图片，已发布路径不可重复登记")

    record_paths = set()
    associated = set()
    covered = set()
    for path, file in staged.items():
        if file["kind"] != "record":
            continue
        record = json.loads(blob_bytes(work, file["source_blob"]))
        story_id = record.get("story_id") if isinstance(record, dict) else None
        story = stories.get(story_id) if isinstance(story_id, str) else None
        require(story is not None and story["story_id"] not in associated, "收录记录须绑定唯一真实故事")
        page_count = story.get("page_count")
        finals = page_ids(story, "final_4k_image_ids")
        require(type(page_count) is int and page_count > 0 and len(finals) == len(set(finals)) == page_count
                and record.get("story_title") == story.get("title") and record.get("page_count") == page_count,
                "收录记录须匹配登记故事及其整篇 4K 页位")
        record_rows = object_rows(record.get("images"), "path")
        require(len(record_rows) == page_count, "收录记录未覆盖整篇页图")
        page_numbers = set()
        for target, row in record_rows.items():
            require(target in gallery and target not in covered and row == rows_by_path[target],
                    "逐篇收录记录须和本次精选索引、图片一一对应")
            page_number = row.get("story_page")
            require(type(page_number) is int and 1 <= page_number <= page_count and page_number not in page_numbers,
                    "精选页序缺失或重复")
            page_numbers.add(page_number)
            image_id = finals[page_number - 1]
            image = images.get(image_id) or {}
            require(image.get("story_id") == story["story_id"] and image.get("kind") == "4k"
                    and image.get("path") == target,
                    "精选目标必须是本篇当前 4K 图位的候选清单路径")
            previous = old_images.get(image_id) or {}
            require(previous and all(previous.get(key) == image.get(key)
                                     for key in ("story_id", "version", "kind", "width", "height", "identity")),
                    "精选只迁移同一已登记 4K 图的发布路径，须保留原版本和身份")
            digest, count = check_image(work, gallery[target], image, story, previous.get("path"))
            require(row.get("sha256") == digest and row.get("bytes") == count
                    and row.get("blob") == gallery[target]["source_blob"]
                    and row.get("story_title") == story.get("title") and row.get("story_page_count") == page_count
                    and row.get("destination") == target and row.get("selected") is True
                    and row.get("asset_kind") == "model_original",
                    "精选索引没有绑定本篇当前原图及真实 Git 身份")
            covered.add(target)
        associated.add(story["story_id"])
        record_paths.add(path)
    require(covered == gallery.keys(), "精选图须全部关联本次逐篇收录记录")
    for path in (GALLERY, README):
        file = staged[path]
        lines = additions_only(blob_bytes(work, file["old_blob"]), blob_bytes(work, file["source_blob"]), path)
        links = {unquote(m.group(1).strip("<>")) for line in lines for m in LINK.finditer(line)}
        require(links <= gallery.keys() | record_paths and set(gallery) <= links,
                f"{path} 新链接须覆盖本次精选图，目标限本次精选图和收录记录")
    return associated


def prepare_base_publication(data, work_order, base, job_id, when):
    """只从已封账的生产清单推导整组路径，不接收调用方指定的图片或改审记录。"""
    from 漫画生产清单 import formal_base_path, pending_base_publications

    orders = data["schedule"]["dot"]["batch_workflow"]["incremental_work_orders"]
    order = next((o for o in orders if o["work_order_id"] == work_order), None)
    require(order and order.get("rounds") and order["rounds"][-1].get("closed_at"), "找不到工单或最新轮尚未封账")
    images = object_rows(data["images"], "image_id")
    sources = pending_base_publications(order, images)
    if not sources:
        return None
    require(all(sources.values()), "达标图缺少原轮处置，请从真实回执补齐")
    files, stories = [], set()
    for iid in sources:
        image = images[iid]
        target = formal_base_path(image)
        files.append({"source": image["path"], "target": target,
                      "source_blob": image["identity"].get("git_blob") or image["work_order_candidate"]["git_blob"]})
        stories.add(image["story_id"])
        image.update(path=target, release_eligible=True, state="dot_review_passed_committed")
    order["rounds"].append({"round_id": job_id, "members": {}, "opened_at": when, "closed_at": when,
                            "deferred_publication": {"source_kind": "production_base",
                                                     "source_revision": base, "sources": sources}})
    return {"operation": "publish", "files": files, "stories": sorted(stories),
            "checks": [{"gate": "staged", "work_order": work_order}]}


def private_base_blob(work, old_data, original, image, file):
    from Dot审核身份 import private_review_root
    from 漫画生产清单 import formal_base_path, image_record_errors

    source, target, oid = file["source"], file["target"], file["source_blob"]
    batch = original.get("review_batch") or {}
    require(original.get("kind") == "comic" and batch.get("status") == "completed"
            and original.get("release_eligible") is False and original.get("path") == source
            and source == f".cache/dot-private/{original['image_id']}_{original['version']}.png"
            and target == formal_base_path(original) and oid == original["identity"].get("git_blob")
            and image == dict(original, path=target, state="dot_review_passed_committed", release_eligible=True),
            "只可将已完成的同版私档原件转入本篇正式基础页")
    errors = image_record_errors(old_data, original, root=work)
    require(not errors, f"私档页未达标：{errors[:3]}")
    with private_review_root(work, old_data, original) as root:
        require(root != work, "私档正式发布须设置 OC_DOT_REPAIR_CACHE")
        raw = (root / source).read_bytes()
    check_png(raw, original, target)
    require(git(work, "hash-object", "-w", "--stdin", data=raw).decode().strip() == oid,
            "已验收原件的 Git 对象不符")


def stage_publication(work: Path, tip: str, job_id: str, files: list, stories: list) -> tuple[list[str], list[str]]:
    """验证全部候选后暂存，返回实际改动文件及待执行整篇门禁的故事。"""
    require(isinstance(tip, str) and re.fullmatch(SHA1, tip) and git(work, "rev-parse", "HEAD").decode().strip() == tip,
            "候选工作树须固定到请求处理时的生产提交")
    require(isinstance(job_id, str) and re.fullmatch(JOB_ID, job_id), "发布任务 ID 无效")
    require(isinstance(stories, list) and stories and all(isinstance(s, str) and s for s in stories)
            and len(stories) == len(set(stories)), "发布须登记不重复的有效故事 ID")
    require(isinstance(files, list) and files, "发布候选为空")
    data = json.loads(read_git(work, ""))
    old_data = json.loads(read_git(work, tip))
    require(isinstance(data, dict) and isinstance(old_data, dict), "生产清单必须为 JSON 对象")
    old_images = object_rows(old_data.get("images"), "image_id")
    story_rows = object_rows(data.get("stories"), "story_id")
    images = object_rows(data.get("images"), "image_id")
    require(set(stories) <= story_rows.keys(), "发布须绑定真实登记的故事")
    by_path = {}
    for image in images.values():
        path = image.get("path")
        if isinstance(path, str) and path.endswith(".png") and image.get("story_id") in stories:
            require(path not in by_path, "候选图的清单路径有多个图位")
            by_path[path] = image

    staged = {}
    gallery = {}
    affected = set()
    seen = set()
    for item in files:
        require(isinstance(item, dict) and item.keys() == {"source", "target", "source_blob"}, "候选文件字段不符")
        source = path_value(item["source"])
        target = path_value(item["target"])
        path = str(target)
        require(path not in seen, "候选目标路径重复")
        seen.add(path)
        oid = item["source_blob"]
        kind = target_kind(target)
        private = kind == "story" and source.parent == PurePosixPath(".cache/dot-private")
        require(isinstance(oid, str) and re.fullmatch(SHA1, oid)
                and (private or tree_blob(work, tip, str(source)) == oid),
                "候选来源不是固定 Git 提交中的指定普通 blob")
        old_blob = tree_blob(work, tip, path)
        readable_target(work, path, old_blob)
        if kind in {"index", "record", "markdown"}:
            require(str(source) == f"{AREA}/Dot执行请求/候选/{job_id}/{target}",
                    "精选文字须来自本次任务提交的同名候选")
        if kind in {"story", "gallery", "record"}:
            require(old_blob is None or old_blob == oid, f"已有正式文件不得覆盖：{path}")
        file = dict(item, old_blob=old_blob, kind=kind)
        if kind == "story":
            image = by_path.get(path)
            require(image is not None, f"正式图位未在候选生产清单登记：{path}")
            story = story_rows[image["story_id"]]
            root = path_value(story.get("source_story")).parent
            require(target.parent == root / "AI同意" and image["image_id"] in (
                page_ids(story, "base_image_ids") + page_ids(story, "final_4k_image_ids")),
                f"正式图位不属于该篇已登记页图：{path}")
            if private:
                require(old_blob is None and image["image_id"] in page_ids(story, "base_image_ids"),
                        "私档只可新增已登记的基础页")
                private_base_blob(work, old_data, old_images[image["image_id"]], image, file)
            else:
                check_image(work, file, image, story)
            if oid != old_blob:
                affected.add(image["story_id"])
        if oid == old_blob:
            continue
        if kind == "gallery":
            gallery[path] = file
        staged[path] = file
    affected |= check_gallery(work, staged, gallery, {sid: story_rows[sid] for sid in stories}, images, old_images)
    require(affected and affected == set(stories), "发布故事须与本次全部实际改动的候选图完全一致")

    index_rows = []
    for path, file in staged.items():
        target = work / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(blob_bytes(work, file["source_blob"]))
        target.chmod(0o644)
        index_rows.append(f"100644 {file['source_blob']}\t{path}\0".encode())
    git(work, "update-index", "-z", "--index-info", data=b"".join(index_rows))
    return sorted(staged), sorted(affected)


def precheck_manifest(request, previous_raw, candidate_raw):
    """用与执行器相同的清单迁移检查核对发布请求，不读取或暂存图片。"""
    from Dot仓库执行器 import protect_manifest_history
    from Dot准备清单回写 import git_blob

    require(request.get("operation") == "publish", "请提供现有 publish 请求")
    base_commit = request.get("base_commit")
    require(isinstance(base_commit, str) and re.fullmatch(SHA1, base_commit), "发布基线须为完整生产提交")
    files = request.get("files")
    require(isinstance(files, list) and files, "发布候选为空")
    targets = {str(path_value(item["target"])) for item in files}
    require(len(targets) == len(files), "候选目标路径重复")
    for target in targets:
        target_kind(PurePosixPath(target))
    patch = request.get("patch")
    if patch is not None:
        require(isinstance(patch, dict) and patch.get("base_manifest_blob") == git_blob(previous_raw),
                "原清单与发布请求的基线 blob 不一致，请恢复实际已登记候选的生产版本")
        require(patch.get("result_sha256") == sha256(candidate_raw).hexdigest(),
                "待发布清单与该请求的补丁目标不一致")
    else:
        require(previous_raw == candidate_raw, "发布请求未附清单补丁")
    stages = protect_manifest_history(json.loads(previous_raw), json.loads(candidate_raw), targets)
    return {"ok": True, "base_commit": base_commit, "publication_targets": sorted(targets), "transition_checks": stages}


def main():
    parser = argparse.ArgumentParser(description="本地核对候选发布请求的清单迁移")
    parser.add_argument("--request-file", required=True, type=Path)
    parser.add_argument("--base-file", required=True, type=Path)
    parser.add_argument("--updated-file", type=Path, help="补丁生成时的目标清单；原清单未改可省略")
    args = parser.parse_args()
    try:
        previous = read_bytes(args.base_file)
        result = precheck_manifest(json.loads(args.request_file.read_bytes()), previous,
                                   read_bytes(args.updated_file) if args.updated_file else previous)
    except (AttributeError, KeyError, OSError, TypeError, ValueError) as exc:
        result = {"ok": False, "error": str(exc)}
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
