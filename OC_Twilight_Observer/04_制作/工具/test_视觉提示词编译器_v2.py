"""纯文本编译回归；不调用图片 API、不读取密钥、不修改生产状态。"""
import copy
import unittest

from 视觉提示词编译器 import render_prompt


def fixture(profile="zh-comic-v2"):
    return {
        "user_intent": {"goal": "两格雨夜插画", "non_goals": []},
        "production": {"composition": "左右两格", "references": []},
        "panels": [{"panel_id": "P1", "summary": "走近窗边", "relations": []},
                   {"panel_id": "P2", "summary": "望向街道", "relations": []}],
        "request_contract": {"preserve": [], "changes": [], "required_references": []},
        "relations": [], "position_anchors": [], "allowed_state_changes": [],
        "must_show": [], "must_hide": [], "out_of_frame": [], "not_focus": [],
        "prompt_design": {"profile": profile},
    }


class ComicV2Tests(unittest.TestCase):
    def test_structured_visual_fields_reach_prompt_without_internal_location_metadata(self):
        spec = fixture()
        spec["prompt_design"].update({
            "scene": {"setting": "海边旧书店", "lighting": "单盏暖灯"},
            "world_context": {"world_id": "INTERNAL-WORLD", "rules": ["当代日常"], "canon_refs": ["secret/path.md"]},
            "scene_binding": {"location_id": "LOC-INTERNAL", "location_status": "provisional", "location_name": "旧书店", "location_constraints": ["门在左侧"]},
            "space_geometry": {"light_direction": "光从右侧落下"},
            "camera": {"framing": "留白占上半幅"},
            "continuity": {"invariants": ["同一件外套"], "state_chain": ["先靠近再停下"], "per_panel": [{"panel_id": "P2", "state": "右手已经放下"}]},
            "reference_evidence": [{"image_id": "Image 4", "description": "补充窗框形状"}],
        })
        result = render_prompt(spec)
        for text in ("海边旧书店", "单盏暖灯", "当代日常", "门在左侧", "光从右侧落下", "留白占上半幅", "同一件外套", "先靠近再停下", "第2格：右手已经放下", "补充窗框形状"):
            self.assertIn(text, result)
        for text in ("INTERNAL-WORLD", "LOC-INTERNAL", "provisional", "secret/path.md"):
            self.assertNotIn(text, result)

    def test_identical_visibility_in_different_panels_is_not_dropped(self):
        spec = fixture()
        for index, panel in enumerate(spec["panels"], 1):
            panel["must_show"] = [{"id": f"VISIBLE-{index}", "description": "左手握伞"}]
        result = render_prompt(spec)
        self.assertEqual(result.count("要画出：左手握伞"), 2)

    def test_contract_scope_and_kind_survive_identical_descriptions(self):
        spec = fixture()
        for kind, panel in (("preserve", "P1"), ("changes", "P2")):
            spec["request_contract"][kind] = [{"panel_id": panel, "feature": "眼睛", "description": "视线朝左"}]
        result = render_prompt(spec)
        self.assertIn("【保持不变】\n第1格 / 眼睛：视线朝左", result)
        self.assertIn("【本次要改】\n第2格 / 眼睛：视线朝左", result)

    def test_exact_text_occurrences_and_page_scope_survive(self):
        spec = fixture()
        spec["prompt_design"]["text"] = [
            {"panel_id": "P1", "carrier": "音效", "exact": "叮", "occurrences": 2},
            {"exact": "雨夜\n归途", "carrier": "标题", "occurrences": 1},
        ]
        result = render_prompt(spec)
        self.assertIn("逐字写“叮”，只出现2 次", result)
        self.assertIn("雨夜\n归途", result)
        self.assertIn("【页面文字】", result)

    def test_extra_text_permission_stays_panel_scoped(self):
        spec = fixture()
        spec["prompt_design"]["text"] = [
            {"panel_id": "P1", "carrier": "台词", "exact": "甲", "allow_extra_text": False},
            {"panel_id": "P2", "carrier": "台词", "exact": "乙", "allow_extra_text": True},
        ]
        result = render_prompt(spec)
        self.assertIn("第1格：除指定文字外", result)
        self.assertNotIn("第2格：除指定文字外", result)
        self.assertNotIn("除上面列出的台词外，画面中不要出现任何文字", result)

    def test_reference_responsibilities_survive(self):
        spec = fixture()
        spec["production"]["references"] = [{"role": "identity-reference", "prompt_role": "只管脸", "responsibilities": ["identity"], "prohibited_inheritance": ["站姿"]}]
        result = render_prompt(spec)
        self.assertIn("图1：只管脸；负责：identity；不要照搬图1的站姿", result)

    def test_v1_minimal_output_is_byte_compatible(self):
        self.assertEqual(render_prompt(fixture("zh-comic-v1")),
            "两格雨夜插画\n左右两格\n\n【第1格】走近窗边\n\n【第2格】望向街道\n\n除上面列出的台词外，画面中不要出现任何文字、编号或水印。\n")


if __name__ == "__main__":
    unittest.main()
