#!/usr/bin/env python3
"""TaskSpec、Provider 探针和角色变体契约的回归测试。"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[4]
TOOL_ROOT = PROJECT_ROOT / "04_制作" / "工具"
if str(TOOL_ROOT) not in sys.path:
    sys.path.insert(0, str(TOOL_ROOT))

import 视觉任务规格 as TASK_SPEC  # noqa: E402


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法加载测试模块：{path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


CLIENT = load_module(
    "aipai_task_spec_contract_test_client",
    TOOL_ROOT / "自助生图" / "AI-PAI直连生图.py",
)
PROBE = load_module(
    "multi_reference_probe_contract_test",
    TOOL_ROOT / "多参考图能力探针.py",
)


TASKSPEC_V035 = PROJECT_ROOT / "02_故事" / "S004_伞下谈判" / "审核" / "TaskSpec_最终四格_v035_设计稿.json"
TASKSPEC_PROBE_V002 = (
    PROJECT_ROOT
    / "04_制作"
    / "能力探针"
    / "多参考图上限"
    / "审核"
    / "TaskSpec_两参考图能力探针_v002.json"
)
V034_STATE = PROJECT_ROOT / "02_故事" / "S004_伞下谈判" / "审核" / "执行状态_v034.json"
V034_REGISTRY = PROJECT_ROOT / "04_制作" / "协议" / "视觉生产" / "视觉状态注册表.json"
V034_OUTPUT = PROJECT_ROOT / "02_故事" / "S004_伞下谈判" / "图片" / "拒绝" / "S004_伞下谈判_v034.png"


def read_json(path: Path) -> dict[str, object]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise AssertionError(f"测试文件顶层不是对象：{path}")
    return value


def copy_json(value: dict[str, object]) -> dict[str, object]:
    return json.loads(json.dumps(value, ensure_ascii=False))


class TaskSpecContractTests(unittest.TestCase):
    def _minimal_spec(self, *, quality_bar: str | None = None) -> dict[str, object]:
        item: dict[str, object] = {
            "id": "REQ-DETAIL",
            "description": "局部细节整体可辨认",
            "source": "fixture",
        }
        spec: dict[str, object] = {
            "schema": "twilight.visual-task-spec/v1",
            "task_id": "fixture.task.v001",
            "version": "v001",
            "user_intent": {
                "goal": "生成一张整体可用的测试图",
                "non_goals": [],
                "success_test": ["主体可直接理解"],
            },
            "approval_evidence": [
                {
                    "path": "fixture/approval.txt",
                    "sha256": "0" * 64,
                    "kind": "other",
                    "claim": "测试批准证据",
                }
            ],
            "panels": [],
            "must_show": [item],
            "must_hide": [],
            "out_of_frame": [],
            "not_focus": [],
            "position_anchors": [],
            "relations": [],
            "allowed_state_changes": [],
            "provenance": {"canon": [], "assets": [], "feedback": [], "owner": "test"},
            "route": {
                "selected": "exploration",
                "exploration": {
                    "purpose": "test",
                    "allowed": True,
                    "required_capabilities": [],
                    "delivery_claim": "test route",
                },
                "controlled": {
                    "purpose": "test",
                    "allowed": True,
                    "required_capabilities": [],
                    "delivery_claim": "test route",
                },
            },
        }
        if quality_bar is not None:
            spec["quality_bar"] = quality_bar
        return spec

    def test_derived_check_fixture_uses_the_requested_quality_bar(self) -> None:
        for quality_bar, expected in (("overall-usable", "soft"), ("strict", "hard")):
            with self.subTest(quality_bar=quality_bar):
                checks = TASK_SPEC.derive_binary_checks(
                    self._minimal_spec(quality_bar=quality_bar)
                )
                self.assertEqual(checks[0]["severity"], expected)

    def test_overall_usable_defaults_unmarked_checks_to_soft(self) -> None:
        checks = TASK_SPEC.derive_binary_checks(self._minimal_spec())
        self.assertEqual([item["severity"] for item in checks], ["soft"])

    def test_explicit_hard_check_remains_hard_in_overall_usable(self) -> None:
        spec = self._minimal_spec()
        item = spec["must_show"][0]
        assert isinstance(item, dict)
        item["severity"] = "hard"
        checks = TASK_SPEC.derive_binary_checks(spec)
        self.assertEqual([item["severity"] for item in checks], ["hard"])

    def test_sanitized_binary_check_id_collision_is_rejected(self) -> None:
        spec = self._minimal_spec()
        spec["must_show"] = [
            {"id": "A:B", "description": "第一项", "source": "fixture"},
            {"id": "A-B", "description": "第二项", "source": "fixture"},
        ]
        with self.assertRaisesRegex(TASK_SPEC.TaskSpecError, "binary_check ID 碰撞"):
            TASK_SPEC.derive_binary_checks(spec)

    def test_panel_local_item_cannot_claim_another_panel(self) -> None:
        spec = self._minimal_spec()
        spec["panels"] = [
            {"panel_id": "P1", "summary": "第一格", "must_show": [{"id": "X", "description": "主体", "panel_id": "P2"}]},
            {"panel_id": "P2", "summary": "第二格"},
        ]
        with self.assertRaisesRegex(TASK_SPEC.TaskSpecError, "声明了冲突的 panel_id"):
            TASK_SPEC.visibility_items(spec)

    def test_strict_promotes_unmarked_detail_check_to_hard(self) -> None:
        checks = TASK_SPEC.derive_binary_checks(self._minimal_spec(quality_bar="strict"))
        self.assertEqual([item["severity"] for item in checks], ["hard"])

    def _kb_fixture(self, applications: list[dict[str, object]]) -> tuple[dict[str, object], Path]:
        temp_root = Path(tempfile.mkdtemp(prefix="kb_application_contract_"))
        receipt_path = temp_root / "receipt.json"
        receipt = {
            "schema": "personal-kb.retrieval-receipt/v1",
            "retrieval_id": "fixture-retrieval",
            "hits": [
                {"entry_id": f"entry-{index}", "record_rev": "r1"}
                for index in range(1, 6)
            ],
        }
        receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
        spec = self._minimal_spec()
        spec["kb_application"] = {
            "retrieval_receipt": {
                "path": "receipt.json",
                "sha256": hashlib.sha256(receipt_path.read_bytes()).hexdigest().upper(),
                "retrieval_id": "fixture-retrieval",
            },
            "applications": applications,
        }
        return spec, temp_root

    def test_kb_allows_four_entries_and_shared_plan_and_check(self) -> None:
        check_id = TASK_SPEC.derive_binary_checks(self._minimal_spec())[0]["id"]
        applications = [
            {
                "entry_id": f"entry-{index}",
                "record_rev": "r1",
                "adoption": "used-fix",
                "plan_change_ref": "user_intent.goal",
                "check_ids": [check_id],
            }
            for index in range(1, 5)
        ]
        spec, temp_root = self._kb_fixture(applications)
        try:
            TASK_SPEC.validate_kb_application(spec, project_root=temp_root)
        finally:
            receipt_path = temp_root / "receipt.json"
            receipt_path.unlink()
            temp_root.rmdir()

    def test_kb_rejects_fake_plan_reference_and_duplicate_check_within_entry(self) -> None:
        check_id = TASK_SPEC.derive_binary_checks(self._minimal_spec())[0]["id"]
        cases = [
            [
                {
                    "entry_id": "entry-1",
                    "adoption": "used-decide",
                    "plan_change_ref": "user_intent.made_up",
                    "check_ids": [check_id],
                }
            ],
            [
                {
                    "entry_id": "entry-1",
                    "adoption": "used-decide",
                    "plan_change_ref": "user_intent.goal",
                    "check_ids": [check_id, check_id],
                }
            ],
        ]
        for applications in cases:
            with self.subTest(applications=applications):
                spec, temp_root = self._kb_fixture(applications)
                try:
                    with self.assertRaises(TASK_SPEC.TaskSpecError):
                        TASK_SPEC.validate_kb_application(spec, project_root=temp_root)
                finally:
                    (temp_root / "receipt.json").unlink()
                    temp_root.rmdir()

    def test_v035_schema_and_provenance_hashes_are_current(self) -> None:
        spec, digest = TASK_SPEC.load_task_spec(
            TASKSPEC_V035,
            expected_task_id="S004.final-comic.v035",
            expected_version="v035",
        )
        self.assertEqual(digest, "6DECF40E05C7F3C20BBC834EF851445C6D5BC36C44F0790D12F5728FCE58A7FD")
        self.assertEqual(len(spec["panels"]), 4)

    def test_v035_downstream_hash_bindings_are_current(self) -> None:
        review_root = TASKSPEC_V035.parent
        task_path = review_root / "AI-PAI任务_最终四格_v035.json"
        card_path = review_root / "批准功能卡_最终四格_v035.json"
        package_path = review_root / "PromptPackage_最终四格_v035.json"
        review_path = review_root / "FreshContextReview_最终四格_v035.json"
        state_path = review_root / "执行状态_v035.json"

        def digest(path: Path) -> str:
            return hashlib.sha256(path.read_bytes()).hexdigest().upper()

        task = read_json(task_path)
        card = read_json(card_path)
        package = read_json(package_path)
        review = read_json(review_path)
        state = read_json(state_path)
        task_digest = digest(TASKSPEC_V035)
        card_digest = digest(card_path)
        package_digest = digest(package_path)
        review_digest = digest(review_path)
        task_file_digest = digest(task_path)

        self.assertEqual(task["task_spec_sha256"], task_digest)
        self.assertEqual(card["task_spec"]["sha256"], task_digest)
        self.assertEqual(package["task_spec"]["sha256"], task_digest)
        self.assertEqual(package["approved_function_card"]["sha256"], card_digest)
        self.assertEqual(task["approved_function_card_sha256"], card_digest)
        self.assertEqual(task["prompt_package_sha256"], package_digest)
        self.assertEqual(review["approved_function_card"]["sha256"], card_digest)

        protocol_files = state["binding"]["protocol_files"]
        self.assertEqual(protocol_files["task_spec"]["sha256"], task_digest)
        self.assertEqual(protocol_files["approved_function_card"]["sha256"], card_digest)
        self.assertEqual(protocol_files["prompt_package"]["sha256"], package_digest)
        self.assertEqual(state["projections"]["task_sha256"], task_file_digest)
        self.assertEqual(state["projections"]["review_sha256"], review_digest)
        binding_json = json.dumps(
            state["binding"], ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
        self.assertEqual(
            state["binding_sha256"],
            hashlib.sha256(binding_json.encode("utf-8")).hexdigest().upper(),
        )

    def test_binary_checks_reject_missing_task_spec_coverage(self) -> None:
        spec, _ = TASK_SPEC.load_task_spec(TASKSPEC_V035)
        checks = TASK_SPEC.derive_binary_checks(spec)
        checks.pop()
        with self.assertRaisesRegex(TASK_SPEC.TaskSpecError, "未覆盖"):
            TASK_SPEC.validate_binary_check_coverage(spec, checks)

    def test_binary_checks_reject_panel_visibility_and_position_drift(self) -> None:
        spec, _ = TASK_SPEC.load_task_spec(TASKSPEC_V035)
        checks = TASK_SPEC.derive_binary_checks(spec)
        position_check = next(check for check in checks if "position_anchor" in check)
        mutations = {
            "panel_id": lambda check: check.update({"panel_id": "P99"}),
            "visibility_expectation": lambda check: check.update({"visibility_expectation": "must_hide"}),
            "position_anchor": lambda check: check.update({"position_anchor": "wrong-anchor"}),
        }
        for field, mutate in mutations.items():
            with self.subTest(field=field):
                candidate = [dict(check) for check in checks]
                target = next(item for item in candidate if item["id"] == position_check["id"])
                mutate(target)
                with self.assertRaisesRegex(TASK_SPEC.TaskSpecError, field):
                    TASK_SPEC.validate_binary_check_coverage(spec, candidate)

    def test_visibility_ids_cannot_be_reused_across_sets(self) -> None:
        spec, _ = TASK_SPEC.load_task_spec(TASKSPEC_V035)
        duplicate = copy_json(spec["panels"][0]["must_show"][0])
        spec["must_hide"] = [duplicate]
        with self.assertRaisesRegex(TASK_SPEC.TaskSpecError, "可见性要求重复"):
            TASK_SPEC.visibility_items(spec)

    def test_approved_function_card_must_cover_task_spec_items(self) -> None:
        spec, _ = TASK_SPEC.load_task_spec(TASKSPEC_PROBE_V002)
        card_path = TASKSPEC_PROBE_V002.parent / "批准功能卡_两参考图能力探针_v002.json"
        card = read_json(card_path)
        TASK_SPEC.validate_function_card_coverage(spec, card)
        broken = copy_json(card)
        requirements = broken["requirements"]
        assert isinstance(requirements, list)
        requirements.pop()
        with self.assertRaisesRegex(TASK_SPEC.TaskSpecError, "未覆盖"):
            TASK_SPEC.validate_function_card_coverage(spec, broken)

    def test_client_requires_one_immutable_task_spec_binding(self) -> None:
        task_path = TASKSPEC_PROBE_V002.parent / "多参考图能力探针任务_v002.json"
        raw_task = read_json(task_path)
        package_path = TASKSPEC_PROBE_V002.parent / "PromptPackage_两参考图能力探针_v002.json"
        package = read_json(package_path)
        card_path = TASKSPEC_PROBE_V002.parent / "批准功能卡_两参考图能力探针_v002.json"
        bound_path, _ = CLIENT.validate_task_spec_contract(raw_task, package, card_path)
        self.assertEqual(bound_path, TASKSPEC_PROBE_V002.resolve())

        broken_task = copy_json(raw_task)
        broken_task["task_spec_sha256"] = "0" * 64
        with self.assertRaisesRegex(CLIENT.ConfigError, "TaskSpec SHA-256"):
            CLIENT.validate_task_spec_contract(broken_task, package, card_path)

    def test_v034_execution_state_matches_rejected_registry_record(self) -> None:
        state = read_json(V034_STATE)
        registry = read_json(V034_REGISTRY)
        assets = registry.get("assets")
        self.assertIsInstance(assets, list)
        record = next(
            (
                item
                for item in assets
                if isinstance(item, dict) and item.get("path") ==
                "02_故事/S004_伞下谈判/图片/拒绝/S004_伞下谈判_v034.png"
            ),
            None,
        )
        self.assertIsNotNone(record)
        assert isinstance(record, dict)

        self.assertEqual(state["state"], "CLOSED")
        self.assertFalse(state["model_call_allowed"])
        self.assertEqual(state["model_review_verdict"], "passed")
        self.assertEqual(state["user_verdict"], "rejected")
        self.assertEqual(state["current_delivery_state"], "rejected-not-delivered")

        output_path = record["path"]
        self.assertEqual(state["binding"]["archive_output"], output_path)
        self.assertEqual(state["projections"]["output_path"], output_path)
        image_sha256 = hashlib.sha256(V034_OUTPUT.read_bytes()).hexdigest().upper()
        self.assertEqual(record["image_sha256"], image_sha256)
        self.assertEqual(state["projections"]["output_sha256"], image_sha256)
        self.assertEqual(record["status"], "rejected")
        self.assertEqual(record["review_verdict"], "passed")
        self.assertEqual(record["user_verdict"], "rejected")


class ProbeAndProviderContractTests(unittest.TestCase):
    class FakeResponse:
        status_code = 500
        text = ""
        headers: dict[str, str] = {}

        def json(self) -> dict[str, object]:
            return {
                "error": {
                    "message": "图片 base64 数据不正确",
                    "type": "api_error",
                    "code": "internal_error",
                }
            }

    def test_probe_base64_error_is_non_retryable_request_parameter_error(self) -> None:
        fields = PROBE.response_error_fields(self.FakeResponse())
        self.assertEqual(PROBE.classify_http_failure(self.FakeResponse(), fields), "request-parameter-error")

        temp_root = PROJECT_ROOT / "临时文件"
        temp_root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="探针审计测试_", dir=str(temp_root)) as directory:
            audit_path = Path(directory) / "request.jsonl"
            task = {
                "task_path": TASKSPEC_PROBE_V002.parent / "多参考图能力探针任务_v002.json",
                "provider_id": "ai-pai-build-42",
                "model": "gpt-image-2",
                "prompt": PROJECT_ROOT
                / "04_制作"
                / "能力探针"
                / "多参考图上限"
                / "提示词"
                / "两参考图能力探针_v002.txt",
                "references": [
                    PROJECT_ROOT / "04_制作" / "能力探针" / "多参考图上限" / "输入" / "Q版三视图_256.png",
                    PROJECT_ROOT / "04_制作" / "能力探针" / "多参考图上限" / "输入" / "书包v096_256.png",
                ],
                "request_audit_path": audit_path,
            }
            PROBE.append_audit(
                task,
                outcome="request-parameter-error",
                http_status=500,
                request_id_value="probe-test-request",
                error_fields=fields,
                remote_observation="http-response-received",
            )
            record = json.loads(audit_path.read_text(encoding="utf-8").splitlines()[0])
            self.assertFalse(record["retryable"])
            self.assertEqual(record["outcome"], "request-parameter-error")

    def test_provider_profile_keeps_documented_and_stable_limits_separate(self) -> None:
        capabilities = CLIENT.provider_capabilities("ai-pai-build-42")
        self.assertEqual(capabilities.max_reference_images, 1)
        self.assertIsNone(capabilities.documented_max_reference_images)
        self.assertEqual(capabilities.observed_request_accepted_max_reference_images, 1)
        self.assertEqual(capabilities.stable_production_max_reference_images, 1)
        self.assertEqual(capabilities.edit_max_reference_images, 10)
        self.assertEqual(capabilities.edit_observed_request_accepted_max_reference_images, 10)
        self.assertEqual(capabilities.edit_stable_production_max_reference_images, 0)
        self.assertEqual(capabilities.multi_reference_probe_attempts, 2)
        self.assertEqual(capabilities.multi_reference_probe_successes, 0)

        profile = read_json(PROJECT_ROOT / "04_制作" / "协议" / "视觉生产" / "ProviderCapabilities.ai-pai-build-42.json")
        limits = profile["request"]["reference_limits"]
        assert isinstance(limits, dict)
        self.assertIn(2, limits["tested_reference_counts"])
        self.assertIn(4, limits["tested_reference_counts"])


class CharacterVariantContractTests(unittest.TestCase):
    def test_variant_index_matches_registry_and_role_boundaries(self) -> None:
        character_root = PROJECT_ROOT / "03_资产" / "角色" / "未央"
        registry_path = character_root / "角色锚点库" / "变体注册表.json"
        index_path = character_root / "参考图" / "变体参考索引.json"
        registry = read_json(registry_path)
        index = read_json(index_path)
        registry_hash = hashlib.sha256(registry_path.read_bytes()).hexdigest().upper()
        self.assertEqual(index["registry_sha256"], registry_hash)

        variants = {registry["normal_variant"]["variant_id"]: registry["normal_variant"]}
        variants.update({item["variant_id"]: item for item in registry["variants"]})
        for item in index["items"]:
            variant_id = item["variant_id"]
            self.assertIn(variant_id, variants)
            variant = variants[variant_id]
            path = (index_path.parent / item["path"]).resolve()
            self.assertTrue(path.is_file(), path)
            self.assertEqual(
                hashlib.sha256(path.read_bytes()).hexdigest().upper(),
                item["sha256"].upper(),
            )
            allowed_roles = set(variant["allowed_roles"])
            self.assertEqual(item["allowed_for_surface_print"], "surface-print-source" in allowed_roles)
            self.assertEqual(item["allowed_for_story_actor"], "story-character" in allowed_roles)

        contract = registry["surface_print_contracts"][0]
        self.assertEqual(contract["source_variant_id"], "WEIYANG_CHIBI")
        self.assertEqual(contract["host_prop_id"], "PROP-WY-BAG-001")
        self.assertEqual(contract["position_anchor"], "v096_flap_print")
        self.assertIn("independent person", contract["must_not_be"])


if __name__ == "__main__":
    raise SystemExit(unittest.main())
