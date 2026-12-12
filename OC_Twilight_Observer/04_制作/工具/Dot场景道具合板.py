#!/usr/bin/env python3
"""只在本地合并本页已核验的空景、关键道具，输出两个预检入口的单个上传位。"""
import argparse
import hashlib
import io
import json
import re
import subprocess

from Dot本轮待办 import repository_file
from 漫画清单存储 import read_bytes
from 漫画提示词留档 import MANIFEST_PATH
from 漫画生产清单 import ROOT, private_reference_batch, published_versions

CACHE = ".cache/dot-private"
IDENTITY = ("bytes", "sha256", "git_blob")
ROLE = "本页场景与关键道具合板"
EXCLUDE = "仅作输入参考，不继承合板分区、留白、边框、文字、人物、相对尺寸或写实画风。"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def identity(raw):
    return {"bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest(),
            "git_blob": hashlib.sha1(b"blob %d\0" % len(raw) + raw).hexdigest()}


def read_source(path, size, modified):
    # 预检可按文件状态缓存整组原件。校核身份与排版本次使用同一份字节。
    raw = path.read_bytes()
    return raw, identity(raw)


def page_ids(page, story, second=None):
    sid = page["story_id"]
    require(sid == story["story_id"] and page["kind"] == "comic" and page["image_id"] in story["base_image_ids"],
            "合板只能用于本篇基础页")
    required = page["initial_reference_preparation"]["required_image_ids"]
    scenes = [k for k in required if k.startswith(sid + "-SCENE-")]
    props = [k for k in required if k.startswith(sid + "-PROP-")]
    if second is not None:
        require(len(scenes) == 1 and second.startswith(sid + "-SCENE-"), "第二场景须为本篇另一已核对场景")
        scenes.append(second)
    ids = scenes + props
    require(1 <= len(scenes) <= 2 and len(props) == 1 and len(set(ids)) == len(ids)
            and set(ids) <= set(story["reference_image_ids"]) and page["image_id"] not in ids
            and all(re.fullmatch(r"[A-Za-z0-9_-]+", k) and "-PROP-WY-BAG-" not in k for k in ids),
            "只接受本页一个或两个场景和一件关键道具，禁止身份、原设单肩包及编辑底图")
    return ids


def board_ids(ref, page, story):
    board = ref["input_board"]
    ids = page_ids(page, story, board.get("second_scene"))
    require([r["image_id"] for r in board["sources"]] == ids and "image_id" not in ref,
            "合板来源与本页登记的场景、道具不符")
    return ids


def cache_path(root, name):
    path = repository_file(root, name)
    require(path == root.resolve() / name and path.parent == root.resolve() / CACHE and not path.is_symlink(),
            "合板和私档原件须在 .cache/dot-private 内，不能使用链接")
    return path


def render(root, page, story, assets, second=None, *, private=True, read=read_source):
    # 两个入口均从生产记录取原件；预检按同一规则重建，不信任请求内的文件路径和分区。
    try:
        from PIL import Image, ImageOps
    except ImportError as exc:
        raise ValueError("合板需要已安装 Pillow 的项目解释器") from exc
    ids = page_ids(page, story, second)
    regions = ([("上区", (0, 0, 1536, 760)), ("下区", (0, 776, 1536, 1536))] if len(ids) == 2 else
               [("左上区", (0, 0, 1016, 760)), ("左下区", (0, 776, 1016, 1536)), ("右区", (1032, 0, 2048, 1536))])
    board = Image.new("RGB", (regions[-1][1][2], 1536), "#eeeeee")
    sources = []
    for key, (region, (x, y, right, bottom)) in zip(ids, regions, strict=True):
        asset = assets.get(key)
        require(asset and asset["image_id"] == key and asset["kind"] == "reference"
                and asset["story_id"] == story["story_id"] and re.fullmatch(r"v[0-9]+", asset["version"]),
                f"未取得本篇审核通过的参考 {key}")
        name = asset["path"]
        if private:
            require(name == f"{CACHE}/{key}_{asset['version']}.png", "合板私档来源路径与版本不符")
            path = cache_path(root, name)
        else:
            path = repository_file(root, name)
            require(path == root.resolve() / name and not name.startswith(".cache/"), "公开来源不能指向私档或链接")
        stat = path.stat()
        raw, frozen = read(path, stat.st_size, stat.st_mtime_ns)
        # 旧公开原件登记了字节数和 SHA-256，私档还登记了原始 Git blob。
        registered = asset["identity"]
        require(all(registered[k] == frozen[k] for k in (IDENTITY if private else IDENTITY[:2]))
                and registered.get("git_blob", frozen["git_blob"]) == frozen["git_blob"],
                f"合板来源字节、摘要或 Git blob 不符：{key}")
        require(all(s["sha256"] != frozen["sha256"] for s in sources), "合板不能重复使用同一原件")
        with Image.open(io.BytesIO(raw)) as im:
            require(im.format == "PNG" and im.size == (asset["width"], asset["height"])
                    and not getattr(im, "is_animated", False), f"合板原件类型或尺寸不符：{key}")
            tile = ImageOps.contain(im.convert("RGBA"), (right - x, bottom - y), Image.Resampling.LANCZOS)
        left, top = x + (right - x - tile.width) // 2, y + (bottom - y - tile.height) // 2
        board.paste(tile, (left, top), tile)
        scene = key != ids[-1]
        sources.append({"image_id": key, "version": asset["version"], "path": name, **frozen,
                        "dimensions": list(im.size), "region": region,
                        "box_xyxy": [left, top, left + tile.width, top + tile.height],
                        "role": "场景空间、光线、方位与陈设" if scene else "关键道具的形状、材质与配色",
                        "do_not_inherit": "不照搬镜位、人物和动作。" if scene else "不照搬摆位、背景和状态。"})
    output = io.BytesIO()
    board.save(output, format="PNG")
    raw = output.getvalue()
    proof = {"schema": "twilight.input-board/v1", "story_id": story["story_id"], "page_id": page["image_id"],
             "dimensions": list(board.size), "sources": sources}
    if second is not None:
        proof["second_scene"] = second
    frozen = identity(raw)
    return {"role": ROLE, "input_board": proof, "path": f"{CACHE}/board-{frozen['sha256']}.png", **frozen}, raw


def prompt_line(ref):
    details = "，".join(f"{s['region']}只取{s['role']}" for s in ref["input_board"]["sources"])
    return f"附件{ref.get('index', ref.get('order'))}为{ROLE}，{details}。{EXCLUDE}"


def check_prompt(ref, body):
    require(prompt_line(ref) in body, "拟发全文须逐字包含合板的 prompt_line，按实际上传顺序说明分区")


def check_cache(root, ref, raw, *, write=False):
    path = cache_path(root, ref["path"])
    require(subprocess.run(["git", "check-ignore", "-q", "--", ref["path"]], cwd=root).returncode == 0,
            "合板须位于 Git 已忽略、未跟踪的私档缓存")
    if write and not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as out:
            out.write(raw)
    require(path.read_bytes() == raw, "合板实际字节与按当前原件重新拼出的结果不符")
    return path


def slot_ref(ref, slot, *, repair):
    return {**ref, **({"index": slot, "do_not_inherit": EXCLUDE} if repair else {"order": slot, "inheritance": EXCLUDE})}


def verify_board(root, page, story, assets, ref, *, repair, private=True, read=read_source):
    board_ids(ref, page, story)
    expected, raw = render(root, page, story, assets, ref["input_board"].get("second_scene"),
                           private=private, read=read)
    require(ref == slot_ref(expected, ref["index" if repair else "order"], repair=repair),
            "合板身份、分区或来源职责已变更")
    check_cache(root, expected, raw)


def prepare(root, data, iid, second=None, slot=5, *, scene=None, prop=None):
    images = {r["image_id"]: r for r in data["images"]}
    page = images[iid]
    story, = [s for s in data["stories"] if s["story_id"] == page["story_id"]]
    legacy = "initial_reference_preparation" not in page
    if legacy:
        # 旧页只有篇级资产队列。显式选当页场景和道具，仍以实际同篇入库图位为准。
        sid = story["story_id"]
        require(not story.get("reference_image_ids") and story.get("reference_preparation_queue")
                and scene and prop and scene.startswith(sid + "-SCENE-") and prop.startswith(sid + "-PROP-"),
                "旧页须按分镜显式提供同篇已入库的 --scene 和 --prop")
        keys = [scene, prop] + ([second] if second else [])
        require(all(k in images and images[k]["story_id"] == sid and images[k]["kind"] == "reference"
                    for k in keys), "旧页参考必须是本篇真实图位")
        page = dict(page, initial_reference_preparation={"required_image_ids": [scene, prop]})
        story = dict(story, reference_image_ids=keys)
    else:
        require(scene is None and prop is None, "不能覆盖新页已登记的场景与物件")
    ids = page_ids(page, story, second)
    archive = {} if legacy else private_reference_batch(data, root, story["cycle_id"])
    refs = archive or {key: images[key] for key in story["reference_image_ids"]}
    if not archive:
        _, published = published_versions(refs, root)
        require(all(k in published and refs[k].get("release_eligible") is True
                    and refs[k]["review_batch"]["status"] == "completed" for k in ids), "合板来源尚未审齐并入库")
    ref, raw = render(root, page, story, refs, second, private=bool(archive))
    path = check_cache(root, ref, raw, write=True)
    draft = slot_ref(ref, slot, repair=False)
    return {"draft_reference": draft, "repair_reference": slot_ref(ref, slot, repair=True),
            "prompt_line": prompt_line(draft)}, path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", required=True, help="生产清单中的基础页图位")
    parser.add_argument("--scene", help="仅旧页使用，明确当页的场景图位")
    parser.add_argument("--prop", help="仅旧页使用，明确当页的道具图位")
    parser.add_argument("--second-scene", help="另需的同篇第二场景图位，已在本页登记两个场景时不用传")
    parser.add_argument("--slot", type=int, choices=(3, 4, 5), default=5, help="实际上传序号，默认 5")
    args = parser.parse_args()
    try:
        data = json.loads(read_bytes(ROOT / MANIFEST_PATH))
        result, path = prepare(ROOT, data, args.image, args.second_scene, args.slot, scene=args.scene, prop=args.prop)
    except (OSError, KeyError, ValueError, TypeError, AttributeError, ImportError, subprocess.SubprocessError) as exc:
        parser.error(str(exc))
    print(json.dumps(result, ensure_ascii=False))
    print(path)


if __name__ == "__main__":
    main()
