from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path


SCRIPT = Path(__file__).with_name("面板路线判定.py")
spec = importlib.util.spec_from_file_location("panel_route", SCRIPT)
assert spec and spec.loader
MODULE = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = MODULE
spec.loader.exec_module(MODULE)


class PanelRouteDecisionTests(unittest.TestCase):
    def test_panel_words_and_combine_route_to_pixel_composite(self) -> None:
        result = MODULE.classify_user_instruction("图二图三没什么问题，其他的你自己组合一下就好了。")
        self.assertEqual(result.route, MODULE.PANEL_COMPOSITE)
        self.assertEqual(result.user_method_decision, MODULE.PANEL_COMPOSITE)
        self.assertEqual(result.user_result_verdict, "not_provided")

    def test_version_replacement_routes_to_pixel_composite(self) -> None:
        result = MODULE.classify_user_instruction("把第二版的图二换进第一版，直接替换原图。")
        self.assertEqual(result.route, MODULE.PANEL_COMPOSITE)

    def test_explicit_redraw_routes_to_model_full_page(self) -> None:
        result = MODULE.classify_user_instruction("保留 P2、P3 的动作和内容要求，再让模型重新生成一张完整页面。")
        self.assertEqual(result.route, MODULE.MODEL_FULL_PAGE)

    def test_result_acceptance_does_not_override_locked_method(self) -> None:
        result = MODULE.classify_user_instruction(
            "这个很可以，全正确，保留。",
            locked_method=MODULE.PANEL_COMPOSITE,
        )
        self.assertEqual(result.route, MODULE.PANEL_COMPOSITE)
        self.assertEqual(result.user_method_decision, MODULE.PANEL_COMPOSITE)
        self.assertEqual(result.user_result_verdict, "accepted")
        self.assertTrue(result.method_locked)

    def test_result_only_without_locked_method_does_not_invent_route(self) -> None:
        result = MODULE.classify_user_instruction("这张很好，全正确，保留。")
        self.assertEqual(result.route, MODULE.UNRESOLVED)
        self.assertEqual(result.user_method_decision, "not_provided")
        self.assertEqual(result.user_result_verdict, "accepted")

    def test_composite_without_all_sources_blocks_complete_output(self) -> None:
        result = MODULE.classify_user_instruction("图二图三没问题，其他组合一下。", panel_sources={"P2": {}})
        self.assertEqual(result.route, MODULE.PANEL_COMPOSITE)
        self.assertTrue(result.blocking_reasons)

    def test_frozen_sources_require_current_hash_and_consistent_square_size(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sources = {}
            for panel in ("P1", "P2", "P3", "P4"):
                path = root / f"{panel}.png"
                path.write_bytes(panel.encode("ascii"))
                sources[panel] = {
                    "status": "locked",
                    "path": str(path),
                    "sha256": hashlib.sha256(path.read_bytes()).hexdigest().upper(),
                    "width": 627,
                    "height": 627,
                }
            result = MODULE.classify_user_instruction("图二图三没问题，其他组合一下。", panel_sources=sources)
            self.assertEqual(result.blocking_reasons, ())
            sources["P4"]["sha256"] = "0" * 64
            result = MODULE.classify_user_instruction("图二图三没问题，其他组合一下。", panel_sources=sources)
            self.assertIn("P4 SHA-256 与当前文件不一致。", result.blocking_reasons)

    def test_panel_composite_hard_guard_rejects_model_call(self) -> None:
        with self.assertRaisesRegex(ValueError, "PANEL_COMPOSITE 路线禁止模型调用"):
            MODULE.assert_model_call_allowed(MODULE.PANEL_COMPOSITE, model_call_count=1)
        MODULE.assert_model_call_allowed(MODULE.PANEL_COMPOSITE, model_call_count=0)


if __name__ == "__main__":
    raise SystemExit(unittest.main())
