"""页级简报离线回归。仅测试纯函数，不读真实台账、经验、授权或调用 provider。
在仓库中使用项目解释器执行本文件；依赖项目已有 jsonschema。
"""
from pathlib import Path
import copy
import json
import sys
import unittest
from unittest.mock import patch

TOOLS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOLS))
from 视觉任务规格 import normalize_task_spec, review_items, derive_binary_checks
from 视觉提示词编译器 import render_prompt, prompt_lint
import 世界台账 as ledger
import 视觉经验 as lessons
from jsonschema import Draft202012Validator


def page(policy="silent"):
    return {
        "workflow_id": "new-canvas",
        "user_intent": {"goal": "绘制一页漫画。", "non_goals": []},
        "production": {"composition": "单页，自由分格。", "style": "黑白墨线。", "references": []},
        "panels": [], "relations": [], "position_anchors": [], "allowed_state_changes": [],
        "prompt_design": {"profile": "zh-comic-v2", "text_policy": policy,
                          "page_brief": "人物打开空袋，看见袋底，合上袋子。"},
    }


class ComicPageBriefTests(unittest.TestCase):
    def test_single_narrative_and_page_audit(self):
        value = normalize_task_spec(page())
        prompt = render_prompt(value)
        self.assertEqual(prompt.count(value["prompt_design"]["page_brief"]), 1)
        self.assertIn("【整页叙事简报（自由分格，不按句数计格）】", prompt)
        self.assertNotIn("【第1格】", prompt)
        items = review_items(value)
        self.assertTrue(any(x["id"] == "PROMPT-PAGE-BRIEF" for x in items))
        self.assertTrue(any(x["id"] == "PROMPT-TEXT-POLICY-PAGE" for x in items))
        self.assertFalse(any(x.get("panel_id") for x in items))
        self.assertTrue(derive_binary_checks(value))

    def test_conflicting_inputs_rejected_at_all_entrypoints(self):
        mutations = {
            "mixed panels": lambda s: s.update(panels=[{"panel_id": "P1", "summary": "一格"}]),
            "blank": lambda s: s["prompt_design"].update(page_brief="  "),
            "nonstring": lambda s: s["prompt_design"].update(page_brief=42),
            "wrong profile": lambda s: s["prompt_design"].update(profile="zh-comic-v1"),
            "missing profile": lambda s: s["prompt_design"].pop("profile"),
            "missing policy": lambda s: s["prompt_design"].pop("text_policy"),
            "invalid policy": lambda s: s["prompt_design"].update(text_policy="unknown"),
            "silent exact": lambda s: s["prompt_design"].update(text=[{"exact": "嗯", "carrier": "气泡"}]),
            "duplicate story": lambda s: s["prompt_design"].update(story_logic=["第二份剧情"]),
            "edit existing": lambda s: s.update(workflow_id="edit-existing"),
            "edit mode": lambda s: s["production"].update(mode="edit"),
            "panel text": lambda s: s["prompt_design"].update(text_policy="exact_only", text=[{"exact": "嗯", "carrier": "气泡", "panel_id": "P1"}]),
            "panel continuity": lambda s: s["prompt_design"].update(continuity={"per_panel": [{"panel_id": "P1", "state": "封闭"}]}),
            "relations": lambda s: s.update(relations=[{"id": "REL", "description": "连接"}]),
            "state": lambda s: s.update(allowed_state_changes=[{"id": "STATE", "allowed_panels": ["P1"]}]),
            "preserve": lambda s: s.update(request_contract={"preserve": [{"panel_id": "P1"}]}),
            "visibility": lambda s: s.update(must_show=[{"id": "SHOW", "description": "可见", "panel_id": "P1"}]),
        }
        for name, mutate in mutations.items():
            value = page()
            mutate(value)
            for fn in (normalize_task_spec, render_prompt, review_items):
                with self.subTest(case=name, entrypoint=fn.__name__):
                    with self.assertRaises((ValueError, TypeError)):
                        fn(copy.deepcopy(value))

    def test_natural_text_render_and_review_agree(self):
        for flag in (None, True, False):
            value = page("natural_dialogue_and_sfx")
            item = {"exact": "嗯。", "carrier": "人物的小气泡", "placement": "打开袋子之前", "occurrences": 1}
            if flag is not None:
                item["allow_extra_text"] = flag
            value["prompt_design"]["text"] = [item]
            prompt = render_prompt(value)
            policies = [x for x in review_items(value) if x.get("check_type") == "text-policy"]
            self.assertEqual(len(policies), 1)
            self.assertEqual(policies[0]["allow_extra_text"], flag is not False)
            self.assertEqual("可添加少量自然" in prompt, flag is not False)
            self.assertEqual(prompt.count("嗯。"), 1)

    def test_reference_multipart_is_still_new_canvas(self):
        value = page()
        value["production"].update(mode="edit", method="reference-multipart")
        normalize_task_spec(value)
        render_prompt(value)

    def test_schema_keeps_opt_in_panel_requirement(self):
        schema = json.loads((TOOLS.parent / "协议/视觉生产/TaskSpec.schema.json").read_text(encoding="utf-8"))
        Draft202012Validator.check_schema(schema)
        # Full TaskSpec validation checks unrelated required fields too; select only
        # root conditional errors so this minimal pure-function fixture stays non-executable.
        value = normalize_task_spec(page())
        errors = list(Draft202012Validator(schema).iter_errors(value))
        self.assertFalse(any(e.validator == "minItems" and list(e.path) == ["panels"] for e in errors))
        value["prompt_design"].pop("page_brief")
        errors = list(Draft202012Validator(schema).iter_errors(value))
        self.assertTrue(any(e.validator == "minItems" and list(e.path) == ["panels"] for e in errors))

    def test_asset_scanner_preserves_existing_semantics(self):
        entry = {"id": "TEST-BAG", "kind": "object", "name": "测试布袋", "aliases": [], "reference": "fixture-only.png", "status": "provisional"}
        # Mocked data is never persisted, registered, approved or used for preparation.
        with patch.object(ledger, "load_ledger", return_value={"entries": [entry]}):
            for narrative in ("画面中有测试布袋。", "不要测试布袋。", "不要测试布袋。后来画面中有测试布袋。"):
                value = page()
                value["prompt_design"]["page_brief"] = narrative
                old_mode = copy.deepcopy(value)
                old_mode["prompt_design"].pop("page_brief")
                old_mode["panels"] = [{"summary": narrative}]
                self.assertEqual(ledger.missing_asset_references(value, TOOLS), ledger.missing_asset_references(old_mode, TOOLS))
            value = page()
            value["prompt_design"]["page_brief"] = "画面中有测试布袋。"
            self.assertEqual(len(ledger.missing_asset_references(value, TOOLS)), 1)
            for asset in ("TEST-BAG", {"id": "TEST-BAG", "reference": False}):
                value["prompt_design"]["assets"] = [asset]
                self.assertEqual(ledger.missing_asset_references(value, TOOLS), [])

    def test_identity_consumers_see_page_only_subject(self):
        value = page()
        value["prompt_design"]["page_brief"] = "未央坐下。"
        rule = {"requires": "identity-reference", "type": "isolated test", "count": 2, "rule": "test only"}
        with patch.object(lessons, "promoted_rules", return_value=[rule]):
            self.assertEqual(len(lessons.promoted_rule_violations(TOOLS, value)), 1)
            self.assertTrue(any("identity-reference" in x for x in prompt_lint(value, render_prompt(value))))
            value["production"]["references"] = [{"role": "identity-reference"}]
            self.assertEqual(lessons.promoted_rule_violations(TOOLS, value), [])

    def test_omitted_brief_does_not_enter_scanner(self):
        value = {"user_intent": {"goal": "目标"}, "production": {"composition": "构图"}, "panels": [{"summary": "剧情", "action": "动作", "layout": ["位置"]}], "prompt_design": {"scene_lock": ["空间"], "story_logic": ["故事"]}}
        self.assertEqual(ledger._positive_text(value), "目标\n构图\n剧情\n动作\n位置\n空间\n故事")


if __name__ == "__main__":
    unittest.main()
