"""Offline text-policy regression tests. No workflow/provider, network or credentials.
Run from the repository root:
  python OC_Twilight_Observer/04_制作/工具/tests/test_comic_text_policy.py
Requires the project's existing jsonschema dependency.
"""
from pathlib import Path
import copy
import hashlib
import json
import sys
import unittest

TOOLS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOLS))
from 视觉任务规格 import normalize_task_spec, review_items, derive_binary_checks
from 视觉提示词编译器 import render_prompt
from jsonschema import validate, ValidationError

# Golden bytes from the pre-change compiler blob
# 545b8205cb62639f3e5a8cac41bff38ab6a9def3 with schema Python
# 4b7858012fde1d6e37c8f8dd2d46dd818f4d53eb, using only BASE below.
GOLDEN = {'zh-comic-v2:none': 'b728af8196819d49a79f67444a4a1081a3238e80c9cb4b1bc72d213821756b60', 'zh-comic-v2:exact': '5e0ec03c4a89f76a8f75e998ad24790279e45f623fa85bdcb77e5db8d88c8bd8', 'zh-comic-v2:extra': '1349757636ff623b53a97770cf969d628a11b69b86930540497bebe6bddb3cd8', 'zh-comic-v1:none': 'e64fd79f8e8ed275153df753d83a5e8b20ef8c1d1325ebe9e488d6e49cdebe35', 'zh-comic-v1:exact': '7b681b5678417681e9aa1a1f29a04145d5f932611bb376f1a7e1d533fb4daeec', 'zh-comic-v1:extra': 'e63e4c1748995e2b03d3452c6c2d69aa9d025ac42060c3cbb9992e7284481f93', 'structured:none': '4de6b3c4d498fc0cf634b61f59ad3cca7b585ad98daecb9c5c06a934904073a2', 'structured:exact': '1a3071973563c28d374821e3e440d77e5bed0d4e7883debc128bdbb4515b83e8', 'structured:extra': '516d374b7ceaae4e60d5ae80f885600df65554074bc22724315cdbc8b939d411', 'legacy': '0cc1ecf9c0a4b3d243381a97f538c5ec6924ad9c21f8153d9afc2d4865247f98'}
BASE = {'user_intent': {'goal': '单人普通漫画。', 'non_goals': []}, 'production': {'composition': '一页五格，自由主次，依次可读。', 'style': '黑白墨线。', 'references': []}, 'panels': [{'panel_id': 'P1', 'summary': '动作1', 'relations': []}, {'panel_id': 'P2', 'summary': '动作2', 'relations': []}, {'panel_id': 'P3', 'summary': '动作3', 'relations': []}, {'panel_id': 'P4', 'summary': '动作4', 'relations': []}, {'panel_id': 'P5', 'summary': '动作5', 'relations': []}], 'prompt_design': {'profile': 'zh-comic-v2'}, 'relations': [], 'position_anchors': [], 'allowed_state_changes': []}

def spec(policy=None, text=None, profile="zh-comic-v2"):
    value = copy.deepcopy(BASE)
    value["prompt_design"]["profile"] = profile
    if policy is not None:
        value["prompt_design"]["text_policy"] = policy
    if text is not None:
        value["prompt_design"]["text"] = text
    return normalize_task_spec(value)


def policy_items(value):
    return [x for x in review_items(value) if x.get("check_type") == "text-policy"]


class ComicTextPolicyTests(unittest.TestCase):
    def test_historical_prompt_bytes(self):
        variants = {
            "none": [],
            "exact": [{"exact": "嗯。", "carrier": "气泡"}],
            "extra": [{"exact": "嗯。", "carrier": "气泡", "allow_extra_text": True}],
        }
        for profile in ("zh-comic-v2", "zh-comic-v1", "structured"):
            for name, text in variants.items():
                with self.subTest(profile=profile, name=name):
                    actual = render_prompt(spec(text=text, profile=profile))
                    self.assertEqual(hashlib.sha256(actual.encode()).hexdigest(), GOLDEN[profile + ":" + name])
        value = copy.deepcopy(BASE)
        value.pop("prompt_design")
        self.assertEqual(hashlib.sha256(render_prompt(normalize_task_spec(value)).encode()).hexdigest(), GOLDEN["legacy"])

    def test_default_does_not_add_policy(self):
        value = spec()
        self.assertNotIn("text_policy", value["prompt_design"])
        self.assertEqual(policy_items(value), [])
        self.assertEqual(render_prompt(value).count("除指定文字外"), 5)

    def test_new_modes_keep_page_number_ban_and_review(self):
        for mode in ("silent", "exact_only", "natural_dialogue_and_sfx"):
            with self.subTest(mode=mode):
                value = spec(mode, [])
                self.assertIn("不要添加标题、页码、格号或水印", render_prompt(value))
                items = policy_items(value)
                self.assertEqual(len(items), 5)
                self.assertTrue(all(x["allow_extra_text"] == (mode == "natural_dialogue_and_sfx") for x in items))
                checks = derive_binary_checks(value)
                self.assertEqual(len(checks), 5)
                self.assertTrue(all("是否符合文字策略" in x["question"] and "页码" in x["pass_condition"] for x in checks))

    def test_silent_explicit(self):
        self.assertIn("本页无文字", render_prompt(spec("silent", [])))

    def test_natural_requires_no_fake_exact(self):
        value = spec("natural_dialogue_and_sfx", [])
        actual = render_prompt(value)
        self.assertIn("可添加少量自然", actual)
        self.assertNotIn("除指定文字外", actual)
        self.assertFalse(any(x.get("check_type") == "exact-text" for x in review_items(value)))

    def test_page_exact_no_contradictory_legacy_phrase(self):
        for flag in (None, True, False):
            with self.subTest(flag=flag):
                item = {"exact": "借过。", "carrier": "小气泡"}
                if flag is not None:
                    item["allow_extra_text"] = flag
                value = spec("natural_dialogue_and_sfx", [item])
                actual = render_prompt(value)
                self.assertIn("借过。", actual)
                self.assertNotIn("no extra text in this panel", actual)
                self.assertNotIn("extra text is allowed only if separately specified", actual)
                self.assertTrue(all(x["allow_extra_text"] == (flag is not False) for x in policy_items(value)))
                exact = next(x for x in review_items(value) if x.get("check_type") == "exact-text")
                self.assertEqual(exact["allow_extra_text"], flag is not False)

    def test_panel_false_overrides_natural_policy(self):
        value = spec("natural_dialogue_and_sfx", [
            {"exact": "嗯", "carrier": "泡", "allow_extra_text": True},
            {"panel_id": "P2", "exact": "停", "carrier": "泡", "allow_extra_text": False},
        ])
        actual = render_prompt(value)
        self.assertEqual(actual.count("只保留指定文字，不添加其它文字"), 1)
        self.assertEqual({x["panel_id"]: x["allow_extra_text"] for x in policy_items(value)},
                         {"P1": True, "P2": False, "P3": True, "P4": True, "P5": True})

    def test_exact_only_overrides_item_true(self):
        value = spec("exact_only", [{"exact": "借过。", "carrier": "泡", "allow_extra_text": True}])
        self.assertIn("只使用指定的逐字文字", render_prompt(value))
        self.assertTrue(all(not x["allow_extra_text"] for x in review_items(value) if "allow_extra_text" in x))

    def test_render_cross_field_rejections(self):
        for mode, profile, text in [
            ("unknown", "zh-comic-v2", []),
            ("silent", "zh-comic-v2", [{"exact": "嗯", "carrier": "泡"}]),
            ("natural_dialogue_and_sfx", "structured", []),
        ]:
            with self.subTest(mode=mode, profile=profile):
                with self.assertRaises(ValueError):
                    render_prompt(spec(mode, text, profile))

    def test_schema_enum(self):
        path = TOOLS.parent / "协议" / "视觉生产" / "TaskSpec.schema.json"
        rule = json.loads(path.read_text(encoding="utf-8"))["$defs"]["promptDesign"]["properties"]["text_policy"]
        for mode in ("silent", "exact_only", "natural_dialogue_and_sfx"):
            validate(mode, rule)
        with self.assertRaises(ValidationError):
            validate("unknown", rule)

    def test_historical_review_and_binary_mapping(self):
        for flag in (None, True, False):
            item = {"exact": "嗯", "carrier": "泡"}
            if flag is not None:
                item["allow_extra_text"] = flag
            value = spec(text=[item])
            items = review_items(value)
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0]["id"], "PROMPT-TEXT-PAGE-01")
            self.assertEqual(items[0]["allow_extra_text"], flag is True)
            check = derive_binary_checks(value)[0]
            self.assertIn("是否逐字符合", check["question"])
            self.assertEqual("没有未声明的额外文字" in check["pass_condition"], flag is not True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
