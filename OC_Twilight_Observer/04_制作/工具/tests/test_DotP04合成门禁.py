import copy
from io import BytesIO
from pathlib import Path
import sys
import unittest

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import DotP06合成门禁 as composite
from Dot仓库执行器 import private_composite_request


class P04CompositeTests(unittest.TestCase):
    def setUp(self):
        self.base = Image.new("RGBA", (1024, 1536), (10, 20, 30, 255))
        self.samples = [(967, 1226), (972, 1230)]
        self.targets = [(971, 1231), (975, 1237), (972, 1234)]
        colors = [(121, 50, 33, 255), (122, 51, 34, 255)]
        for point, color in zip(self.samples, colors, strict=True):
            self.base.putpixel(point, color)
        self.output = self.base.copy()
        indices = [0, 1, 0]
        self.proof = {
            "image_id": composite.P04,
            "source_box_half_open": list(composite.P04_SOURCE_BOX),
            "pixel_map": [[*target, *self.samples[index]] for target, index in zip(self.targets, indices, strict=True)],
            "mapped_rgb": [colors[index][:3] for index in indices],
        }
        for point, index in zip(self.targets, indices, strict=True):
            self.output.putpixel(point, colors[index])
        self.raw = {}
        self.record("base", self.base, "v014")
        self.record("output", self.output, "v015")

    def record(self, role, image, version):
        buffer = BytesIO()
        image.save(buffer, "PNG")
        self.raw[role] = buffer.getvalue()
        self.proof[role] = {**composite.digest(self.raw[role]), "version": version, "width": 1024, "height": 1536}

    def test_same_handle_can_use_distinct_offsets_and_reuse_source(self):
        composite.verify_pixels(self.proof, self.raw)

    def test_only_authorized_targets_and_nearby_source_pass(self):
        for point in ([976, 1237, 971, 1229], [971, 1231, 901, 1225], [975, 1237, 970, 1230]):
            bad = copy.deepcopy(self.proof)
            bad["pixel_map"].append(point)
            with self.assertRaisesRegex(ValueError, "超出授权短柄框或重复修改"):
                composite.same_page_mapping(bad)

        oversized_source = {**self.proof, "source_box_half_open": [900, 1225, 974, 1231]}
        with self.assertRaisesRegex(ValueError, "已核实邻近取样位置"):
            composite.same_page_mapping(oversized_source)

    def test_detects_wrong_source_color_and_unreported_alpha_change(self):
        with self.assertRaisesRegex(ValueError, "真实来源颜色"):
            composite.verify_pixels({**self.proof, "mapped_rgb": [(0, 0, 0)] * 3}, self.raw)

        self.output.putpixel((10, 10), (10, 20, 30, 0))
        self.record("output", self.output, "v015")
        with self.assertRaisesRegex(ValueError, "掩膜外"):
            composite.verify_pixels(self.proof, self.raw)

    def test_worker_forbids_foreign_or_mixed_composite_registrations(self):
        pages = [{"image_id": iid, "review_batch": {}} for iid in (composite.P04, composite.IMAGE)]
        before = {"images": pages}
        after = {"images": [{**page, "review_batch": {composite.KEY: "proof.json"}} for page in pages]}
        with self.assertRaisesRegex(ValueError, "一个图位"):
            private_composite_request(None, None, before, after, {"image_id": composite.P04}, True)
        with self.assertRaisesRegex(ValueError, "一个图位"):
            private_composite_request(None, None, before, after, {"image_id": "DS20261126-05-P05"}, True)
        with self.assertRaisesRegex(ValueError, "私有原件"):
            private_composite_request(None, None, before, after, None, True)
