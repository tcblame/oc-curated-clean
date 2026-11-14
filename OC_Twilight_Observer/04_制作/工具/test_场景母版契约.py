#!/usr/bin/env python3
"""场景母版与显式文字资产的离线契约回归；不加载生图客户端或历史图片。"""

from __future__ import annotations

import base64
import copy
import json
import tempfile
import unittest
from pathlib import Path

import 世界台账 as WORLD_LEDGER
import 视觉任务规格 as TASK_SPEC
import 视觉工作流 as WORKFLOW


class ScenePlateContractTests(unittest.TestCase):
    LOCATION_ID = "LOC-FIXTURE-ROOM"
    PLATE = "参考/已认可空景.png"
    CHARACTER = "参考/角色.png"
    APPROVAL = "证据/用户确认.txt"
    CARD = "地点/地点卡.md"
    BIBLE = "地点/空间圣经.md"
    CANON = "设定/世界观.md"
    REGISTRY = "03_资产/地点/_注册表/地点注册表.json"

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="scene_plate_contract_")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        for path, text in {
            self.APPROVAL: "离线测试夹具：认可空景，并同意在原机位加入角色。\n",
            self.CARD: "离线测试地点卡：已认可的卧室。\n",
            self.BIBLE: "离线测试空间圣经：窗与门固定在相对的两面墙。\n",
            self.CANON: "离线测试世界边界：和平、当代、低魔。\n",
        }.items():
            target = self.root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
        # 两张极小的 PNG 仅供文件路径检查，不依赖历史资产或图像解码器。
        pixel = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+j4uoAAAAASUVORK5CYII="
        )
        for path in (self.PLATE, self.CHARACTER):
            target = self.root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(pixel)
        ledger = self.root / WORLD_LEDGER.LEDGER_RELATIVE
        ledger.parent.mkdir(parents=True, exist_ok=True)
        ledger.write_text(json.dumps({
            "schema": WORLD_LEDGER.SCHEMA,
            "entries": [{
                "id": self.LOCATION_ID,
                "kind": "location",
                "name": "测试卧室",
                "status": "approved",
                "look": "窗与门位于相对的两面墙。",
                "reference": self.PLATE,
                "role": "scene-reference",
                "purpose": "地点空间关系",
                "prohibited_inheritance": ["不继承其他机位的画面位置"],
            }],
        }, ensure_ascii=False), encoding="utf-8")
        registry = self.root / self.REGISTRY
        registry.parent.mkdir(parents=True, exist_ok=True)
        registry.write_text(json.dumps({
            "locations": [{
                "id": self.LOCATION_ID,
                "name": "测试卧室",
                "category": "character_home",
                "status": "approved",
                "folder": "地点",
                "approved_plate": self.PLATE,
            }],
        }, ensure_ascii=False), encoding="utf-8")

    def _spec(self) -> dict:
        references = [
            {"path": self.PLATE, "role": "edit-target"},
            {"path": self.CHARACTER, "role": "identity-reference"},
        ]
        return {
            "workflow_id": "edit-existing",
            "approval_evidence": [{
                "path": self.APPROVAL,
                "sha256": TASK_SPEC.sha256_file(self.root / self.APPROVAL),
                "kind": "other",
                "claim": "离线测试批准证据",
            }],
            "panels": [{"panel_id": "P1"}],
            "production": {
                "mode": "edit",
                "method": "edit-existing",
                "references": references,
            },
            "request_contract": {
                "evidence_path": self.APPROVAL,
                "baseline_path": self.PLATE,
                "required_references": [
                    {**references[0], "purpose": "已认可空景及原机位", "prohibited_inheritance": []},
                    {**references[1], "purpose": "角色身份", "prohibited_inheritance": ["背景、动作、构图"]},
                ],
                "preserve": [{
                    "id": "KEEP-ROOM", "panel_id": "P1", "feature": "房间构图",
                    "description": "保持已认可空景的机位与固定空间关系。",
                }],
                "changes": [{
                    "id": "ADD-PERSON", "panel_id": "P1", "feature": "人物",
                    "description": "在空景中添加一名角色。",
                }],
            },
            "prompt_design": {
                "world_context": {"world_id": "测试世界", "canon_refs": [self.CANON]},
                "assets": [{"id": self.LOCATION_ID}],
                "scene_binding": {
                    "location_id": self.LOCATION_ID,
                    "location_status": "approved",
                    "location_card": self.CARD,
                    "space_bible": self.BIBLE,
                    "approved_plate": self.PLATE,
                },
            },
        }

    def _scene_reference_spec(self) -> dict:
        spec = self._spec()
        spec["workflow_id"] = "new-canvas"
        spec["production"]["method"] = "reference-multipart"
        spec["production"]["references"][0]["role"] = "scene-reference"
        contract = spec["request_contract"]
        contract["required_references"][0]["role"] = "scene-reference"
        contract["required_references"][0]["prohibited_inheritance"] = ["原机位画面位置"]
        contract.pop("baseline_path")
        contract["preserve"] = []
        contract["changes"] = []
        return spec

    def _text_location_spec(self, *, with_character: bool = False) -> dict:
        spec = self._scene_reference_spec()
        design = spec["prompt_design"]
        design["assets"] = [{"id": self.LOCATION_ID, "reference": False}]
        design["scene_binding"].pop("approved_plate")
        spec["production"]["references"] = spec["production"]["references"][1:] if with_character else []
        contract = spec["request_contract"]
        contract["required_references"] = contract["required_references"][1:] if with_character else []
        if not with_character:
            spec["production"]["mode"] = "generate"
            spec["production"].pop("method")
        return spec

    def _validate(self, spec: dict) -> None:
        TASK_SPEC.validate_task_spec_evidence(spec, project_root=self.root)
        TASK_SPEC.validate_prompt_design_contract(spec, self.root)
        TASK_SPEC.validate_request_contract(spec, self.root)

    def test_same_camera_plate_is_first_edit_target_and_baseline(self) -> None:
        spec = self._spec()
        spec["prompt_design"]["scene_binding"].pop("approved_plate")
        WORLD_LEDGER.expand_assets(spec, self.root)
        WORKFLOW.bind_registered_location(spec, self.root)
        self._validate(spec)
        self.assertEqual(len(spec["production"]["references"]), 2)
        self.assertEqual(spec["production"]["references"][0]["role"], "edit-target")

    def test_existing_scene_reference_still_works_in_any_upload_position(self) -> None:
        for reverse in (False, True):
            with self.subTest(reverse=reverse):
                spec = self._scene_reference_spec()
                if reverse:
                    spec["production"]["references"].reverse()
                    spec["request_contract"]["required_references"].reverse()
                self._validate(spec)

    def test_edit_target_requires_matching_workflow_method_and_mode(self) -> None:
        for field, value in (
            ("workflow_id", "new-canvas"), ("workflow_id", None),
            ("method", "reference-multipart"), ("method", None),
            ("mode", "generate"), ("mode", None),
        ):
            with self.subTest(field=field, value=value):
                spec = self._spec()
                target = spec if field == "workflow_id" else spec["production"]
                if value is None:
                    target.pop(field)
                else:
                    target[field] = value
                with self.assertRaisesRegex(TASK_SPEC.TaskSpecError, "approved_plate"):
                    TASK_SPEC.validate_prompt_design_contract(spec, self.root)

    def test_edit_target_cannot_move_behind_another_reference(self) -> None:
        spec = self._spec()
        spec["production"]["references"].reverse()
        spec["request_contract"]["required_references"].reverse()
        with self.assertRaisesRegex(TASK_SPEC.TaskSpecError, "首张 edit-target"):
            TASK_SPEC.validate_prompt_design_contract(spec, self.root)

    def test_edit_target_requires_the_same_explicit_contract_baseline(self) -> None:
        for value in (self.CHARACTER, None):
            with self.subTest(baseline=value):
                spec = self._spec()
                spec["request_contract"]["baseline_path"] = value
                with self.assertRaisesRegex(TASK_SPEC.TaskSpecError, "baseline_path"):
                    TASK_SPEC.validate_prompt_design_contract(spec, self.root)
        spec = self._spec()
        spec.pop("request_contract")
        with self.assertRaisesRegex(TASK_SPEC.TaskSpecError, "baseline_path"):
            TASK_SPEC.validate_prompt_design_contract(spec, self.root)

    def test_plate_cannot_be_disguised_as_another_reference_role(self) -> None:
        for role in ("identity-reference", "object-reference"):
            with self.subTest(role=role):
                spec = self._spec()
                spec["production"]["references"][0]["role"] = role
                spec["request_contract"]["required_references"][0]["role"] = role
                with self.assertRaisesRegex(TASK_SPEC.TaskSpecError, "approved_plate"):
                    TASK_SPEC.validate_prompt_design_contract(spec, self.root)

    def test_plate_still_requires_an_existing_canonical_project_path(self) -> None:
        for path in ("参考/不存在.png", "../外部.png", "参考/../参考/已认可空景.png", ""):
            with self.subTest(path=path):
                spec = self._spec()
                spec["prompt_design"]["scene_binding"]["approved_plate"] = path
                spec["production"]["references"][0]["path"] = path
                spec["request_contract"]["required_references"][0]["path"] = path
                spec["request_contract"]["baseline_path"] = path
                with self.assertRaisesRegex(TASK_SPEC.TaskSpecError, "approved_plate"):
                    TASK_SPEC.validate_prompt_design_contract(spec, self.root)

    def test_explicit_location_text_works_without_the_plate_file(self) -> None:
        spec = self._text_location_spec()
        (self.root / self.PLATE).unlink()
        WORLD_LEDGER.expand_assets(spec, self.root)
        self._validate(spec)
        self.assertEqual(spec["production"]["references"], [])
        self.assertEqual(spec["request_contract"]["required_references"], [])
        self.assertIs(spec["prompt_design"]["assets"][0]["reference"], False)
        self.assertEqual(spec["prompt_design"]["assets"][0]["look"], "窗与门位于相对的两面墙。")
        self.assertEqual(spec["prompt_design"]["scene_binding"]["location_status"], "approved")

    def test_location_text_option_keeps_character_references(self) -> None:
        spec = self._text_location_spec(with_character=True)
        WORLD_LEDGER.expand_assets(spec, self.root)
        self._validate(spec)
        self.assertEqual(spec["production"]["references"], [{"path": self.CHARACTER, "role": "identity-reference"}])
        self.assertEqual(len(spec["request_contract"]["required_references"]), 1)

    def test_registered_text_location_still_binds_card_and_bible_without_plate(self) -> None:
        spec = self._text_location_spec()
        binding = spec["prompt_design"]["scene_binding"]
        binding.pop("location_card")
        binding.pop("space_bible")
        (self.root / self.PLATE).unlink()
        WORLD_LEDGER.expand_assets(spec, self.root)
        WORKFLOW.bind_registered_location(spec, self.root)
        self._validate(spec)
        self.assertEqual(binding["location_card"], self.CARD)
        self.assertEqual(binding["space_bible"], self.BIBLE)
        self.assertEqual(binding["location_status"], "approved")
        self.assertNotIn("approved_plate", binding)

    def test_registry_keeps_plate_default_without_a_matching_boolean_opt_out(self) -> None:
        for assets in (
            [], [{"id": self.LOCATION_ID}], [{"id": "LOC-OTHER", "reference": False}],
            [{"id": self.LOCATION_ID, "reference": "false"}],
            [{"id": self.LOCATION_ID, "reference": 0}],
        ):
            with self.subTest(assets=assets):
                spec = self._scene_reference_spec()
                spec["prompt_design"]["assets"] = assets
                binding = spec["prompt_design"]["scene_binding"]
                binding.pop("approved_plate")
                WORKFLOW.bind_registered_location(spec, self.root)
                self.assertEqual(binding["approved_plate"], self.PLATE)
                self._validate(spec)

    def test_registry_keeps_explicit_plate_for_contradiction_check(self) -> None:
        spec = self._text_location_spec()
        binding = spec["prompt_design"]["scene_binding"]
        binding["approved_plate"] = self.PLATE
        WORKFLOW.bind_registered_location(spec, self.root)
        self.assertEqual(binding["approved_plate"], self.PLATE)
        with self.assertRaisesRegex(TASK_SPEC.TaskSpecError, "不得同时声明 approved_plate"):
            self._validate(spec)

    def test_text_option_cannot_override_registered_approval_status(self) -> None:
        registry_path = self.root / self.REGISTRY
        registry = json.loads(registry_path.read_text(encoding="utf-8"))
        registry["locations"][0]["status"] = "provisional"
        registry_path.write_text(json.dumps(registry), encoding="utf-8")
        spec = self._text_location_spec()
        with self.assertRaisesRegex(TASK_SPEC.TaskSpecError, "地点状态冲突"):
            WORKFLOW.bind_registered_location(spec, self.root)

    def test_text_option_cannot_claim_an_unregistered_approved_location(self) -> None:
        (self.root / self.REGISTRY).write_text('{"locations": []}', encoding="utf-8")
        spec = self._text_location_spec()
        with self.assertRaisesRegex(TASK_SPEC.TaskSpecError, "不在地点注册表中"):
            WORKFLOW.bind_registered_location(spec, self.root)

    def test_omitted_unrelated_or_non_boolean_opt_out_cannot_remove_plate(self) -> None:
        for assets in (
            None, [], [self.LOCATION_ID], [{"id": self.LOCATION_ID}],
            [{"id": "LOC-OTHER", "reference": False}],
            [{"id": self.LOCATION_ID, "reference": "false"}],
            [{"id": self.LOCATION_ID, "reference": 0}],
            [{"id": self.LOCATION_ID, "reference": None}],
            [{"id": self.LOCATION_ID, "reference": False}, {"id": self.LOCATION_ID}],
            [{"id": self.LOCATION_ID, "reference": False}, {"id": self.LOCATION_ID, "reference": True}],
            [{"id": self.LOCATION_ID, "reference": False}, self.LOCATION_ID],
        ):
            with self.subTest(assets=assets):
                spec = self._text_location_spec()
                if assets is None:
                    spec["prompt_design"].pop("assets")
                else:
                    spec["prompt_design"]["assets"] = assets
                with self.assertRaisesRegex(TASK_SPEC.TaskSpecError, "必须绑定 approved_plate"):
                    TASK_SPEC.validate_prompt_design_contract(spec, self.root)

    def test_empty_or_missing_location_id_cannot_opt_out(self) -> None:
        for location_id in ("", "   ", None):
            with self.subTest(location_id=location_id):
                spec = self._text_location_spec()
                spec["prompt_design"]["scene_binding"]["location_id"] = location_id
                spec["prompt_design"]["assets"] = [{"id": location_id, "reference": False}]
                with self.assertRaisesRegex(TASK_SPEC.TaskSpecError, "必须绑定 approved_plate"):
                    TASK_SPEC.validate_prompt_design_contract(spec, self.root)
        spec = self._text_location_spec()
        spec["prompt_design"]["scene_binding"].pop("location_id")
        spec["prompt_design"]["assets"] = [{"reference": False}]
        with self.assertRaisesRegex(TASK_SPEC.TaskSpecError, "必须绑定 approved_plate"):
            TASK_SPEC.validate_prompt_design_contract(spec, self.root)

    def test_location_text_option_and_approved_plate_are_contradictory(self) -> None:
        for plate in (self.PLATE, "", None):
            with self.subTest(plate=plate):
                spec = self._text_location_spec()
                spec["prompt_design"]["scene_binding"]["approved_plate"] = plate
                with self.assertRaisesRegex(TASK_SPEC.TaskSpecError, "不得同时声明 approved_plate"):
                    TASK_SPEC.validate_prompt_design_contract(spec, self.root)

    def test_location_text_still_requires_card_and_spatial_bible(self) -> None:
        for key in ("location_card", "space_bible"):
            for path in (None, "", "地点/不存在.md", "../外部.md"):
                with self.subTest(key=key, path=path):
                    spec = self._text_location_spec()
                    spec["prompt_design"]["scene_binding"][key] = path
                    with self.assertRaisesRegex(TASK_SPEC.TaskSpecError, key):
                        TASK_SPEC.validate_prompt_design_contract(spec, self.root)

    def test_location_text_still_checks_canon_paths_and_world_identity(self) -> None:
        for path in ("设定/不存在.md", "../外部.md", "设定/../设定/世界观.md"):
            with self.subTest(path=path):
                spec = self._text_location_spec()
                spec["prompt_design"]["world_context"]["canon_refs"] = [path]
                with self.assertRaisesRegex(TASK_SPEC.TaskSpecError, "Canon"):
                    TASK_SPEC.validate_prompt_design_contract(spec, self.root)
        spec = self._text_location_spec()
        spec["prompt_design"]["world_context"].pop("world_id")
        with self.assertRaisesRegex(TASK_SPEC.TaskSpecError, "world_id"):
            TASK_SPEC.validate_prompt_design_contract(spec, self.root)

    def test_location_text_does_not_suppress_blocking_coverage_gaps(self) -> None:
        spec = self._text_location_spec()
        gap = {"description": "新机位背后的墙面关系尚未确认。", "blocks_generation": True}
        spec["prompt_design"]["reference_coverage_gaps"] = [gap]
        with self.assertRaisesRegex(TASK_SPEC.TaskSpecError, "参考覆盖缺口阻断生成"):
            TASK_SPEC.validate_prompt_design_contract(spec, self.root)
        gap["blocks_generation"] = False
        self._validate(spec)

    def test_request_contract_still_rejects_upload_reordering(self) -> None:
        spec = self._scene_reference_spec()
        spec["production"]["references"].reverse()
        TASK_SPEC.validate_prompt_design_contract(spec, self.root)
        with self.assertRaisesRegex(TASK_SPEC.TaskSpecError, "不得漏传、替换或换序"):
            TASK_SPEC.validate_request_contract(spec, self.root)

    def test_request_contract_still_rejects_duplicate_uploads(self) -> None:
        spec = self._spec()
        spec["production"]["references"].append(copy.deepcopy(spec["production"]["references"][0]))
        contract = spec["request_contract"]
        contract["required_references"].append(copy.deepcopy(contract["required_references"][0]))
        TASK_SPEC.validate_prompt_design_contract(spec, self.root)
        with self.assertRaisesRegex(TASK_SPEC.TaskSpecError, "重复引用同一文件"):
            TASK_SPEC.validate_request_contract(spec, self.root)

    def test_request_contract_still_requires_approval_evidence(self) -> None:
        for spec in (self._spec(), self._text_location_spec()):
            with self.subTest(workflow=spec["workflow_id"]):
                spec["approval_evidence"] = []
                TASK_SPEC.validate_prompt_design_contract(spec, self.root)
                with self.assertRaisesRegex(TASK_SPEC.TaskSpecError, "用户批准证据"):
                    TASK_SPEC.validate_request_contract(spec, self.root)

    def test_approval_evidence_hash_must_still_match_the_file(self) -> None:
        spec = self._text_location_spec()
        (self.root / self.APPROVAL).write_text("批准证据已被改变。\n", encoding="utf-8")
        with self.assertRaisesRegex(TASK_SPEC.TaskSpecError, "证据 SHA-256 与当前文件不一致"):
            self._validate(spec)

    def test_edit_request_still_requires_explicit_changes(self) -> None:
        spec = self._spec()
        spec["request_contract"]["changes"] = []
        TASK_SPEC.validate_prompt_design_contract(spec, self.root)
        with self.assertRaisesRegex(TASK_SPEC.TaskSpecError, "编辑任务必须明确本次修改范围"):
            TASK_SPEC.validate_request_contract(spec, self.root)

    def test_location_text_option_does_not_relax_actual_reference_contract(self) -> None:
        spec = self._text_location_spec(with_character=True)
        spec["request_contract"]["required_references"] = []
        TASK_SPEC.validate_prompt_design_contract(spec, self.root)
        with self.assertRaisesRegex(TASK_SPEC.TaskSpecError, "不得漏传、替换或换序"):
            TASK_SPEC.validate_request_contract(spec, self.root)


if __name__ == "__main__":
    unittest.main()
