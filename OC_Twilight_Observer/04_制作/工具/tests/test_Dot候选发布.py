import copy
from hashlib import sha256
import json
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from contextlib import nullcontext
import zlib

import test_漫画生产清单 as production_fixtures

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from Dot候选发布 import AREA, GALLERY, INDEX, MANIFEST, README, RECORDS, STORIES, precheck_manifest, stage_publication
from Dot准备清单回写 import git_blob
from Dot候选发布 import prepare_base_publication
from 漫画清单存储 import encode


JOB = "publish-fixture"
ROOT = f"{STORIES}/样例批/第一篇"
ORIGINAL = f"{ROOT}/制作素材/一轮/工作原图_待门禁/P01_v003_模型原图.png"
STORY_TARGET = f"{ROOT}/AI同意/P01_v003_模型原图.png"
GALLERY_TARGET = "精选作品/FIXTURE_01.png"
RECORD = f"{RECORDS}/20261202_第一篇.json"


def png(rgba, width=1):
    def chunk(name, data):
        return struct.pack(">I", len(data)) + name + data + struct.pack(">I", zlib.crc32(name + data))

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, 1, 8, 6, 0, 0, 0)) +
            chunk(b"IDAT", zlib.compress(b"\x00" + rgba * width)) + chunk(b"IEND", b""))


class DotPublicationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.git("init", "-q")
        self.git("config", "user.name", "fixture")
        self.git("config", "user.email", "fixture@example.invalid")
        self.raw = png(b"\x00\x00\x00\xff")
        self.write(ORIGINAL, self.raw)
        self.image = {"image_id": "P01", "story_id": "story", "path": STORY_TARGET, "version": "v003",
                      "width": 1, "height": 1,
                      "identity": {"bytes": len(self.raw), "sha256": sha256(self.raw).hexdigest()}}
        self.story = {"story_id": "story", "title": "第一篇", "page_count": 1,
                      "source_story": f"{ROOT}/故事正文_DS原文.md", "base_image_ids": ["P01"],
                      "final_4k_image_ids": []}
        self.manifest = {"stories": [self.story], "images": [self.image]}
        self.write(MANIFEST, self.manifest)
        self.write(INDEX, [{"id": "old", "path": "精选作品/old.png"}])
        self.write(README, b"# README\n\n[previous](\xe7\xb2\xbe\xe9\x80\x89\xe4\xbd\x9c\xe5\x93\x81/old.png)\n")
        self.write(GALLERY, b"# Gallery\n")
        self.tip = self.commit()

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.root, stderr=subprocess.PIPE)

    def write(self, path, data):
        output = self.root / path
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(data if isinstance(data, bytes) else json.dumps(data, ensure_ascii=False).encode())

    def commit(self):
        self.git("add", "--all")
        self.git("commit", "-qm", "fixture")
        return self.git("rev-parse", "HEAD").decode().strip()

    def candidate(self, source=ORIGINAL, target=STORY_TARGET):
        return {"source": source, "target": target, "source_blob": self.git("rev-parse", f"HEAD:{source}").decode().strip()}

    def stage(self, files, stories=None):
        return stage_publication(self.root, self.tip, JOB, files, stories if stories is not None else ["story"])

    def index_changes(self):
        return self.git("diff", "--cached", "--name-only", "-z").decode().split("\0")[:-1]

    def assert_rejected(self, files, expected, stories=None):
        before = self.index_changes()
        with self.assertRaisesRegex(ValueError, expected):
            self.stage(files, stories)
        self.assertEqual(self.index_changes(), before)

    def register_gallery(self, *, target=GALLERY_TARGET, record_story="story", index_path=GALLERY_TARGET,
                         preserve_history=True, extra_link=""):
        self.image.update(kind="4k", path=STORY_TARGET)
        self.story["base_image_ids"] = []
        self.story["final_4k_image_ids"] = ["P01"]
        self.write(MANIFEST, self.manifest)
        self.write(STORY_TARGET, self.raw)
        old = json.loads((self.root / INDEX).read_bytes())
        row = {"id": "new", "path": index_path, "destination": index_path, "story_title": "第一篇",
               "story_page": 1, "story_page_count": 1, "selected": True, "asset_kind": "model_original",
               "bytes": len(self.raw), "sha256": sha256(self.raw).hexdigest(),
               "blob": self.candidate()["source_blob"]}
        metadata = {
            INDEX: [*old, row] if preserve_history else [row],
            RECORD: {"story_id": record_story, "story_title": "第一篇", "page_count": 1, "images": [row]},
        }
        for path in (GALLERY, README):
            metadata[path] = ((self.root / path).read_bytes() +
                              f"\n[第 1 页]({target}) [核查]({RECORD})\n{extra_link}".encode())
        for path, content in metadata.items():
            self.write(f"{AREA}/Dot执行请求/候选/{JOB}/{path}", content)
        self.tip = self.commit()
        self.image["path"] = target
        self.write(MANIFEST, self.manifest)
        self.git("add", "--", MANIFEST)
        return [self.candidate(STORY_TARGET, target), *(
            self.candidate(f"{AREA}/Dot执行请求/候选/{JOB}/{path}", path) for path in metadata)]

    def test_registered_story_original_copies_committed_bytes_and_only_stages_target(self):
        file = self.candidate()
        result = self.stage([file])
        self.assertEqual(result, ([STORY_TARGET], ["story"]))
        self.assertEqual(self.index_changes(), [STORY_TARGET])
        self.assertEqual(self.git("show", f":{STORY_TARGET}"), self.raw)
        self.assertEqual((self.root / ORIGINAL).read_bytes(), self.raw)
        self.assertEqual(self.git("rev-parse", "HEAD").decode().strip(), self.tip)

    def private_candidate(self):
        source = ".cache/dot-private/P01_v003.png"
        self.image.update(kind="comic", path=source, page=1, layout_source=f"{ROOT}/分镜.json",
                          state="dot_review_pending", release_eligible=False,
                          review_batch={"batch_id": "b", "work_order_id": "A", "status": "completed"},
                          dot_repairs=[{"round": 3, "batch_id": "b", "batch_round_id": "R03"}])
        self.image["identity"]["git_blob"] = git_blob(self.raw)
        order = {"work_order_id": "A", "image_ids": ["P01"],
                 "rounds": [{"round_id": "R03", "closed_at": "2026-12-01T10:00:00Z"}]}
        self.manifest["schedule"] = {"dot": {"batch_workflow": {"incremental_work_orders": [order]}}}
        self.write(MANIFEST, self.manifest)
        self.tip = self.commit()
        args = ("A", self.tip, JOB, "2026-12-01T11:00:00Z")
        with patch.dict(order["rounds"][-1], closed_at=None), self.assertRaisesRegex(ValueError, "尚未封账"):
            prepare_base_publication(self.manifest, *args)
        spec = prepare_base_publication(self.manifest, *args)
        self.assertEqual(order["rounds"][-1]["deferred_publication"]["sources"], {"P01": "R03"})
        self.assertIsNone(prepare_base_publication(self.manifest, *args))
        self.write(MANIFEST, self.manifest)
        self.git("add", "--", MANIFEST)
        return spec["files"]

    def test_verified_private_original_only_stages_registered_formal_png(self):
        files = self.private_candidate()
        cache = self.root / "isolated"
        raw = cache / files[0]["source"]
        raw.parent.mkdir(parents=True)
        raw.write_bytes(self.raw)
        with patch("Dot审核身份.private_review_root", return_value=nullcontext(cache)), \
                patch("漫画生产清单.image_record_errors", return_value=[]):
            self.assert_rejected([dict(files[0], source=".cache/dot-private/other.png")], "同版私档")
            self.assert_rejected([dict(files[0], source_blob="1" * 40)], "同版私档")
            raw.write_bytes(self.raw[:-1] + b"x")
            self.assert_rejected(files, "PNG 字节")
            raw.write_bytes(self.raw)
            paths, _ = self.stage(files)
        self.assertEqual(paths, [f"{ROOT}/AI同意/P01_v003_阅读审核.png"])
        self.assertEqual(self.git("show", ":" + paths[0]), self.raw)
        self.assertEqual(set(self.index_changes()), {MANIFEST, paths[0]})

    def test_failed_review_cannot_read_or_stage_cached_pixels(self):
        files = self.private_candidate()
        with patch("Dot审核身份.private_review_root") as cache, \
                patch("漫画生产清单.image_record_errors", return_value=["未通过"]):
            self.assert_rejected(files, "未达标")
            cache.assert_not_called()

    def test_candidate_reads_split_staging_and_legacy_base(self):
        data = dict(self.manifest, schema_version=1, issues=[])
        index, parts = encode((json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode())
        self.write(MANIFEST, index)
        for name, raw in parts.items():
            self.write(name, raw)
        self.git("add", "--", MANIFEST, *parts)
        # The stage check must resolve fragments from the index, not from the worktree.
        self.write(next(iter(parts)), b"not the staged fragment")
        self.assertEqual(self.stage([self.candidate()]), ([STORY_TARGET], ["story"]))

    def test_candidate_uses_committed_source_even_when_worktree_source_changes(self):
        file = self.candidate()
        uncommitted = png(b"\xff\x00\x00\xff")
        self.write(ORIGINAL, uncommitted)
        self.stage([file])
        self.assertEqual(self.git("show", f":{STORY_TARGET}"), self.raw)
        self.assertEqual((self.root / ORIGINAL).read_bytes(), uncommitted)

    def test_local_precheck_requires_current_candidate_before_formal_publish(self):
        publication = dict(self.manifest, issues=[])
        final = json.dumps(publication).encode()
        pending = copy.deepcopy(publication)
        pending["images"][0].update(path=ORIGINAL, version="v002")
        previous = json.dumps(pending).encode()
        request = {
            "operation": "publish", "base_commit": self.tip, "files": [self.candidate()],
            "patch": {"base_manifest_blob": git_blob(previous), "result_sha256": sha256(final).hexdigest()},
        }
        with self.assertRaisesRegex(ValueError, "正式发布 P01.version"):
            precheck_manifest(request, previous, final)

        pending["images"][0]["version"] = "v003"
        registered = json.dumps(pending).encode()
        with self.assertRaisesRegex(ValueError, "基线 blob"):
            precheck_manifest(request, registered, final)
        request["patch"]["base_manifest_blob"] = git_blob(registered)
        self.assertTrue(precheck_manifest(request, registered, final)["ok"])
        self.assertEqual(self.index_changes(), [])

    def test_missing_image_wrong_blob_and_path_escape_are_rejected(self):
        file = self.candidate()
        cases = [
            (dict(file, source_blob="0" * 40), "固定 Git 提交"),
            (dict(file, target=f"{ROOT}/AI同意/未登记.png"), "正式图位未在候选"),
            (dict(file, target=f"{ROOT}/AI同意/../outside.png"), "路径无效"),
            (dict(file, target=f"{AREA}/工具/漫画生产清单.py"), "超出正式发布范围"),
            (dict(file, source=f"{ROOT}/制作素材/../../source.png"), "路径无效"),
            (dict(file, target=STORY_TARGET.replace("/AI同意/", "/意见/")), "超出正式发布范围"),
        ]
        for item, message in cases:
            with self.subTest(item=item):
                self.assert_rejected([item], message)
        self.assert_rejected([file, file], "目标路径重复")
        self.assert_rejected([file], "真实登记", ["missing"])
        self.assert_rejected([file], "故事 ID", [])
        self.assertFalse((self.root / STORY_TARGET).exists())

    def test_wrong_bytes_or_dimensions_against_candidate_manifest_are_rejected(self):
        file = self.candidate()
        for field, value in [("width", 4), ("identity", {"bytes": len(self.raw), "sha256": "0" * 64})]:
            with self.subTest(field=field):
                data = copy.deepcopy(self.manifest)
                data["images"][0][field] = value
                self.write(MANIFEST, data)
                self.git("add", "--", MANIFEST)
                self.assert_rejected([file], "SHA-256 或尺寸")
                self.assertFalse((self.root / STORY_TARGET).exists())

    def test_symlinks_and_wrong_story_material_are_rejected(self):
        alias = str(Path(ORIGINAL).with_name("alias.png"))
        (self.root / alias).symlink_to(Path(ORIGINAL).name)
        other = ORIGINAL.replace("/第一篇/", "/第二篇/")
        self.write(other, self.raw)
        self.tip = self.commit()
        self.assert_rejected([self.candidate(alias)], "普通文件")
        self.assert_rejected([self.candidate(other)], "同篇 Git 工作原图")
        target_parent = (self.root / STORY_TARGET).parent
        target_parent.symlink_to((self.root / ORIGINAL).parent)
        self.assert_rejected([self.candidate()], "父目录不是普通目录")

    def test_existing_formal_file_cannot_be_overwritten_or_count_as_change(self):
        alternate = png(b"\x00\x00\xff\xff")
        self.write(STORY_TARGET, alternate)
        self.tip = self.commit()
        self.assert_rejected([self.candidate()], "已有正式文件不得覆盖")
        self.assertEqual((self.root / STORY_TARGET).read_bytes(), alternate)
        self.write(STORY_TARGET, self.raw)
        self.tip = self.commit()
        self.assert_rejected([self.candidate()], "实际改动的候选图")
        self.assertEqual((self.root / STORY_TARGET).read_bytes(), self.raw)

    def test_gallery_stages_same_manifest_image_at_new_path_and_preserves_original(self):
        files = self.register_gallery()
        changed, stories = self.stage(files)
        self.assertEqual(set(changed), {GALLERY_TARGET, INDEX, GALLERY, README, RECORD})
        self.assertEqual(stories, ["story"])
        self.assertEqual(set(self.index_changes()), {*changed, MANIFEST})
        self.assertEqual(self.git("show", f":{GALLERY_TARGET}"), self.raw)
        self.assertEqual((self.root / STORY_TARGET).read_bytes(), self.raw)
        self.assertEqual((self.root / ORIGINAL).read_bytes(), self.raw)
        self.assertEqual(json.loads(self.git("show", f":{INDEX}"))[0]["id"], "old")

    def test_gallery_current_image_passes_real_staged_and_final_cli(self):
        self.raw = png(b"\x00\x00\x00\xff", width=3840)
        self.write(ORIGINAL, self.raw)
        self.tip = self.commit()
        fixtures = production_fixtures.GateTests()
        fixtures.setUp()
        self.addCleanup(fixtures.doCleanups)
        final = self.image
        final.update(fixtures.image, image_id="P01", story_id="story", path=STORY_TARGET,
                     width=3840, height=1, render_method="model_rerender", source_base_image_id="BASE")
        final["identity"] = {"bytes": len(self.raw), "sha256": sha256(self.raw).hexdigest()}
        final["review_batch"].update(image_sha256=final["identity"]["sha256"],
                                     start_image_sha256=final["identity"]["sha256"])
        for review in final["dot_reviews"] + [final["main_review"]]:
            review["image_sha256"] = final["identity"]["sha256"]
        final["dot_repairs"] = [fixtures.no_repair(r) for r in final["dot_reviews"]]
        base = copy.deepcopy(final)
        base["image_id"] = "BASE"
        base["path"] = str(Path(STORY_TARGET).with_name("BASE.png"))
        del base["source_base_image_id"]
        self.write(base["path"], self.raw)
        self.manifest.update(schema_version=1, issues=[])
        self.manifest["images"].append(base)
        tools = Path(__file__).resolve().parents[1]
        for name in ("漫画生产清单.py", "漫画提示词留档.py", "漫画清单存储.py", "DotP06合成门禁.py"):
            self.write(f"{AREA}/工具/{name}", (tools / name).read_bytes())
        files = self.register_gallery()
        self.story["base_image_ids"] = ["BASE"]
        self.write(MANIFEST, self.manifest)
        self.git("add", "--", MANIFEST)

        self.stage(files)
        for args in (("--gate", "staged"), ("--gate", "final", "--story", "story")):
            with self.subTest(args=args):
                result = subprocess.run([sys.executable, "-B", f"{AREA}/工具/漫画生产清单.py", *args],
                                        cwd=self.root, capture_output=True)
                self.assertEqual(result.returncode, 0, (result.stdout + result.stderr).decode())
                self.assertIs(json.loads(result.stdout)["ok"], True)

        # 候选字节一致也不能替代缺失的正式复核凭据。
        base["main_review"] = None
        self.write(MANIFEST, self.manifest)
        result = subprocess.run([sys.executable, "-B", f"{AREA}/工具/漫画生产清单.py",
                                 "--gate", "final", "--story", "story"], cwd=self.root, capture_output=True)
        self.assertEqual(result.returncode, 1)
        self.assertIn("实际独立复核", result.stdout.decode())

    def test_gallery_cannot_publish_different_story_or_unregistered_alias(self):
        files = self.register_gallery(record_story="other")
        self.assert_rejected(files, "收录记录须绑定")
        self.git("reset", "--hard", self.tip)
        files = self.register_gallery()
        self.image["version"] = "v004"
        self.write(MANIFEST, self.manifest)
        self.git("add", "--", MANIFEST)
        self.assert_rejected(files, "只迁移同一已登记 4K")
        self.git("reset", "--hard", self.tip)
        self.assert_rejected(files, "候选清单路径")

    def test_gallery_rejects_edits_to_index_history_and_unrelated_links(self):
        files = self.register_gallery(preserve_history=False)
        self.assert_rejected(files, "旧|已有登记")
        self.git("reset", "--hard", self.tip)
        files = self.register_gallery(extra_link="[无关](另一篇.png)\n")
        self.assert_rejected(files, "新链接须覆盖")

    def test_existing_same_bytes_general_target_does_not_affect_staged_scope(self):
        files = self.register_gallery()
        existing = self.candidate()
        self.image["path"] = GALLERY_TARGET
        unused = dict(self.image, image_id="P02", path=STORY_TARGET)
        self.manifest["images"].append(unused)
        self.story["base_image_ids"] = ["P02"]
        self.write(MANIFEST, self.manifest)
        self.git("add", "--", MANIFEST)
        changed, _ = self.stage([existing, *files])
        self.assertNotIn(STORY_TARGET, changed)
        self.assertNotIn(STORY_TARGET, self.index_changes())


if __name__ == "__main__":
    unittest.main()
