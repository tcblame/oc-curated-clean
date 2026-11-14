"""离线行为回归：从一个规格到真实协议/状态/归档，不请求模型。"""
from __future__ import annotations

import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from PIL import Image

import 视觉工作流 as workflow
import 视觉执行状态 as states
import 视觉请求预算 as budget
from 视觉状态 import save_registry, STATUS_SCHEMA
from 视觉任务规格 import TaskSpecError

CLIENT = workflow.client_module()


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "OC_Twilight_Observer"
        self.root.mkdir()
        (self.root / "01_设定/世界观").mkdir(parents=True)
        (self.root / "01_设定/世界观/世界观设定.md").write_text("# 寻常人间\n", encoding="utf-8")
        (self.root / "01_设定/世界观/世界资产规则.md").write_text("# 世界资产规则\n", encoding="utf-8")
        save_registry(self.root, {"schema": STATUS_SCHEMA, "assets": []})
        self.logs = self.root / "04_制作/工具/自助生图/运行日志"
        for key, value in (("PROJECT_ROOT", self.root), ("RUNTIME_LOG_DIR", self.logs), ("MIN_GENERATION_INTERVAL_SECONDS", 0)):
            patch = mock.patch.object(CLIENT, key, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.approval = self.root / "用户批准.md"
        self.approval.write_text("用户要求生成一张桌上的红苹果静物图，使用默认站点。", encoding="utf-8")
        self.spec = {
            "schema": "twilight.visual-task-spec/v1", "task_id": "S900.apple", "version": "v001",
            "user_intent": {"goal": "生成一张桌上的红苹果静物图", "non_goals": ["不要添加人物"], "success_test": ["苹果形状自然，画面完整"]},
            "approval_evidence": [{"path": "用户批准.md", "kind": "user-feedback", "claim": "用户批准生成红苹果静物图"}],
            "request_contract": {"evidence_path": "用户批准.md", "required_references": [], "preserve": [], "changes": []},
            "panels": [{"panel_id": "P1", "summary": "单幅近景，苹果放在桌面"}],
            "must_show": [{"id": "APPLE", "description": "桌上有一个红苹果", "source": "用户要求"}],
            "production": {"directory": "02_故事/S900_静物", "filename": "红苹果.png", "composition": "单幅静物近景，柔和自然光"},
        }
        self.spec_path = self.root / "任务规格.json"
        self.save()

    def save(self):
        self.spec_path.write_bytes(workflow.encoded(self.spec))

    def prepare(self):
        return workflow.prepare(self.spec_path, self.root, client=CLIENT)

    def ready(self, task):
        states.transition_task_state(self.root, task, "READY", reason="离线回归批准", authorization_status="confirmed", authorization_evidence="用户批准.md")

    def generated(self, task):
        self.ready(task)
        task["output_path"].parent.mkdir(parents=True, exist_ok=True)
        # Synthetic pixels are test fixtures only, never model evidence for a real task.
        Image.new("RGB", (32, 32), (90, 40, 50)).save(task["output_path"])
        CLIENT.atomic_write_json(task["manifest"], {
            "schema": CLIENT.MANIFEST_SCHEMA, "output": task["output"], "prompt_sha256": task["prompt_sha256"],
            "reference_sha256": task["reference_sha256"], "image": {"sha256": CLIENT.sha256_file(task["output_path"])},
        })
        states.transition_task_state(self.root, task, "GENERATED", reason="离线合成测试夹具", output_path=task["output_path"])

    def review(self, task, *, hard_fail=False, soft_fail=False):
        checks = task["prompt_package"]["binary_checks"]
        sha = CLIENT.sha256_file(task["output_path"])
        path = task["task_path"].parent / "独立审核.json"
        value = {
            "schema": "twilight.fresh-context-visual-review/v2", "fresh_context": True, "prompt_visible": False,
            "original_image": {"path": CLIENT.relative_project_path(task["output_path"]), "sha256": sha, "role": "model-original"},
            "approved_function_card": {"path": CLIENT.relative_project_path(task["approved_function_card"]), "sha256": CLIENT.sha256_file(task["approved_function_card"]), "role": "approved-function-card"},
            "results": [{"check_id": item["id"], "result": "fail" if (hard_fail and item["severity"] == "hard") or (soft_fail and item["severity"] == "soft") else "pass", "visible_evidence": "离线测试夹具的明确像素观察，仅供测试"} for item in checks],
            "image_read_budget": {"source_sha256": sha, "full_image_reads": [{"read_id": "full-001", "source_sha256": sha, "check_ids": [item["id"] for item in checks], "coordinates": None}], "grid_crops": [], "micro_crops": []},
            "verdict": "blocked" if hard_fail else "passed",
        }
        path.write_bytes(workflow.encoded(value))
        return path

    def test_one_spec_compiles_without_kb_and_is_idempotent(self):
        prepared = self.prepare()
        task = prepared["task"]
        self.assertEqual(prepared["state"]["state"], "DESIGN")
        self.assertEqual(task["quality_bar"], "overall-usable")
        self.assertEqual(task["size_tier"], "1k")
        self.assertEqual(task["prompt_package"]["design_spec"]["size_tier"], "1k")
        self.assertIsNone(task["retrieval_receipt_path"])
        self.assertEqual([item["severity"] for item in task["prompt_package"]["binary_checks"]], ["hard", "soft"])
        self.assertEqual(CLIENT.load_json(task["approved_function_card"])["binary_checks"], task["prompt_package"]["binary_checks"])
        files = list(task["task_path"].parent.glob("*.*"))
        before = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in files}
        self.prepare()
        self.assertEqual(before, {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in files})
        self.assertFalse(list(self.logs.glob("交付预算_*.json")))

    def test_closed_user_delivery_allows_short_filename(self):
        task = self.prepare()["task"]
        task["visual_status"] = "user_accepted"
        task["output"] = "02_故事/S900_静物/图片/用户同意/苹果桌面.jpg"
        workflow.validate_compiled_task(task, self.root)

    def test_explicit_size_tier_overrides_aipai_default(self):
        self.spec["version"] = "v002"
        self.spec["production"]["size_tier"] = "2k"
        self.save()
        prepared = self.prepare()
        self.assertEqual(prepared["task"]["size_tier"], "2k")
        self.assertEqual(prepared["task"]["prompt_package"]["design_spec"]["size_tier"], "2k")

    def test_multiple_references_default_to_independent_multipart_edit(self):
        references = []
        for name, color, role, purpose in (
            ("身份.png", "blue", "identity-reference", "只提供人物身份和脸型"),
            ("物件.png", "green", "object-reference", "只提供物件几何和连接点"),
        ):
            path = self.root / "03_资产/用户同意" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            Image.new("RGB", (32, 32), color).save(path)
            CLIENT.archive_asset(
                self.root,
                path,
                "user_accepted",
                user_evidence="离线测试批准",
                dependency_basis="多参考图独立上传回归夹具",
            )
            references.append({
                "path": workflow.relative(self.root, path),
                "role": role,
                "purpose": purpose,
            })

        self.spec["production"]["references"] = [
            {"path": item["path"], "role": item["role"]} for item in references
        ]
        self.spec["production"].pop("mode", None)
        self.spec["production"].pop("method", None)
        self.spec["request_contract"]["required_references"] = references
        self.save()

        normalized, _warnings = workflow.read_spec(self.spec_path, self.root)
        self.assertEqual(normalized["production"]["mode"], "edit")
        self.assertEqual(normalized["production"]["method"], "reference-multipart")
        self.assertEqual(normalized["workflow_id"], "new-canvas")

        task = self.prepare()["task"]
        self.assertEqual(task["mode"], "edit")
        snapshot = CLIENT.capture_request_snapshot(task)
        form, files = CLIENT.build_edit_multipart_request(
            task,
            snapshot,
            CLIENT.provider_capabilities(task["provider_id"]),
        )
        self.assertEqual(form["response_format"], "url")
        self.assertEqual([field for field, _ in files], ["images", "images"])
        self.assertEqual([entry[1][0] for entry in files], ["身份.png", "物件.png"])
        self.assertEqual([entry[1][1] for entry in files], [path.read_bytes() for path in task["references"]])
        self.assertNotIn("base64", repr(files).lower())
        self.assertNotIn("构建参考板", repr(task))

    def test_structured_prompt_compiles_real_reference_and_continuity_patterns(self):
        self.spec["prompt_design"] = {
            "profile": "comic-page-v1",
            "subject": {
                "identity": "同一位未央",
                "count": "全页只出现一个人",
                "outfit": "批准的校服",
            },
            "scene": {
                "setting": "卧室书桌",
                "background_anchors": ["同一张书桌", "同一扇窗"],
            },
            "continuity": {
                "invariants": ["同一只书包跨四格连续存在"],
                "state_chain": ["耳机只从 P3 开始出现"],
            },
            "text": [{"panel_id": "P1", "carrier": "speech-bubble", "exact": "我回来了", "placement": "人物右侧"}],
            "avoid": ["额外人物", "镜像手"],
            "high_risk_boundaries": ["不得把书包画成第二个角色"],
            "uncertainties": [{"id": "U-TEXT", "description": "P4 的气泡位置仍待审核", "blocks_generation": False}],
        }
        self.spec["production"]["references"] = [{
            "path": "03_资产/用户同意/角色身份.png", "role": "identity-reference",
            "prohibited_inheritance": ["源图背景", "源图布局"],
        }]
        ref = self.root / "03_资产/用户同意/角色身份.png"
        ref.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (32, 32), "blue").save(ref)
        CLIENT.archive_asset(self.root, ref, "user_accepted", user_evidence="离线测试批准", dependency_basis="结构化提示词回归夹具")
        self.spec["request_contract"]["required_references"] = [{
            "path": "03_资产/用户同意/角色身份.png", "role": "identity-reference", "purpose": "只提供未央身份和脸型",
            "prohibited_inheritance": ["源图背景", "源图布局"],
        }]
        self.save()
        task = self.prepare()["task"]
        prompt = task["prompt"].read_text(encoding="utf-8")
        for expected in ("FINAL IMAGE", "Image 1 = identity-reference", "Image 1 must not inherit: 源图背景、源图布局",
                         "Image 1 responsibilities: identity、appearance", "CROSS-PANEL CONTINUITY",
                         "耳机只从 P3 开始出现", "EXACT IN-IMAGE TEXT", 'write exactly: "我回来了"',
                         "render exactly once", "no extra text in this panel", "HIGH-RISK BOUNDARIES", "额外人物"):
            self.assertIn(expected, prompt)
        self.assertNotIn("KB", prompt)
        self.assertEqual(task["prompt_package"]["design_spec"]["prompt_profile"], "comic-page-v1")
        self.assertEqual(task["prompt_package"]["high_risk_boundaries"], ["不得把书包画成第二个角色"])
        self.assertEqual(task["prompt_package"]["uncertainties"][0]["id"], "U-TEXT")
        self.assertEqual(task["prompt_package"]["reference_roles"][0]["prohibited_inheritance"], ["源图背景", "源图布局"])
        check_ids = {item["id"] for item in task["prompt_package"]["binary_checks"]}
        self.assertIn("CHK-TS-P1-must-show-PROMPT-TEXT-P1-01", check_ids)
        self.assertIn("CHK-TS-PAGE-must-show-PROMPT-STATE-CHAIN-01", check_ids)
        self.assertIn("CHK-TS-PAGE-must-show-PROMPT-HIGH-RISK-01", check_ids)

    def test_structured_prompt_projects_world_space_camera_and_preserves_exact_text(self):
        self.spec["prompt_design"] = {
            "profile": "space-v1",
            "world_context": {
                "world_id": "寻常人间",
                "rules": ["和平、当代、低魔"],
                "forbidden_drift": ["不要赛博结构"],
            },
            "scene_binding": {
                "location_id": "LOC-WY-BEDROOM-001",
                "location_status": "provisional",
                "location_name": "未央卧室",
            },
            "space_geometry": {
                "floor_plan": "窗在床的左后方，书桌靠右墙",
                "fixed_structures": ["门在画面左侧"],
                "camera_axis_180": "沿床头到窗户方向，不越轴",
                "vanishing_point": "窗下墙角",
                "light_direction": "从窗户向书桌",
            },
            "camera": {
                "position": "书桌前方",
                "orientation": "朝向窗户",
                "lens": "35mm 等效",
                "framing": "中景",
            },
            "text": [{"panel_id": "P1", "carrier": "sign", "exact": "第一行\n第二行  保留空格"}],
            "high_risk_boundaries": ["门窗不得换边"],
        }
        self.save()
        task = self.prepare()["task"]
        prompt = task["prompt"].read_text(encoding="utf-8")
        for expected in (
            "WORLD CONTEXT", "World: 寻常人间", "Canon rules: 和平、当代、低魔",
            "SCENE BINDING", "Location ID: LOC-WY-BEDROOM-001",
            "SPACE GEOMETRY", "180-degree axis: 沿床头到窗户方向，不越轴",
            "CAMERA", "Lens: 35mm 等效", "第一行\n第二行  保留空格",
        ):
            self.assertIn(expected, prompt)
        self.assertEqual(task["prompt_package"]["design_spec"]["world_id"], "寻常人间")
        self.assertEqual(task["prompt_package"]["design_spec"]["location_status"], "provisional")

    def test_new_scene_persists_provisional_location_for_reuse(self):
        self.spec["prompt_design"] = {
            "profile": "scene-control-v1",
            "scene_binding": {
                "location_id": "LOC-TEST-ROOM-001",
                "location_name": "测试房间",
                "location_category": "temporary",
                "location_status": "new",
                "allow_new_location_scaffold": True,
            },
        }
        self.save()
        prepared = self.prepare()
        folder = self.root / "03_资产/地点/规划中/LOC-TEST-ROOM-001_测试房间"
        self.assertTrue((folder / "地点卡.md").is_file())
        self.assertTrue((folder / "空间圣经.md").is_file())
        self.assertTrue((folder / "使用记录.md").is_file())
        self.assertTrue((folder / "场景板/AI同意").is_dir())
        self.assertTrue(prepared["scene_scaffold_created"])
        registry = json.loads((self.root / "03_资产/地点/_注册表/地点注册表.json").read_text(encoding="utf-8"))
        self.assertEqual(registry["locations"], [{
            "id": "LOC-TEST-ROOM-001",
            "name": "测试房间",
            "category": "temporary",
            "status": "provisional",
            "folder": "03_资产/地点/规划中/LOC-TEST-ROOM-001_测试房间",
        }])
        self.assertIn("项目资产，长期保留", (folder / "地点卡.md").read_text(encoding="utf-8"))
        second = self.prepare()
        self.assertEqual(second["scene_scaffold_created"], [])

    def test_character_home_new_scene_uses_permanent_residence_folder(self):
        self.spec["prompt_design"] = {
            "profile": "residence-scaffold-v1",
            "scene_binding": {
                "location_id": "LOC-TEST-HOME-001",
                "location_name": "测试住所",
                "location_category": "character_home",
                "location_status": "new",
                "allow_new_location_scaffold": True,
            },
        }
        self.save()
        self.prepare()
        folder = self.root / "03_资产/地点/角色住所/LOC-TEST-HOME-001_测试住所"
        self.assertTrue((folder / "地点卡.md").is_file())
        registry = json.loads((self.root / "03_资产/地点/_注册表/地点注册表.json").read_text(encoding="utf-8"))
        self.assertEqual(registry["locations"][0]["folder"], "03_资产/地点/角色住所/LOC-TEST-HOME-001_测试住所")

    def test_provisional_location_is_bound_from_persistent_registry(self):
        folder = self.root / "03_资产/地点/规划中/LOC-TEST-ROOM-001_测试房间"
        for name in ("地点卡.md", "空间圣经.md"):
            folder.mkdir(parents=True, exist_ok=True)
            (folder / name).write_text(f"# {name}\n", encoding="utf-8")
        registry = self.root / "03_资产/地点/_注册表/地点注册表.json"
        registry.parent.mkdir(parents=True, exist_ok=True)
        registry.write_text(json.dumps({"schema_version": "1.0.0", "locations": [{
            "id": "LOC-TEST-ROOM-001", "name": "测试房间", "category": "temporary",
            "status": "provisional", "folder": "03_资产/地点/规划中/LOC-TEST-ROOM-001_测试房间",
        }]}, ensure_ascii=False), encoding="utf-8")
        self.spec["prompt_design"] = {
            "profile": "provisional-location-v1",
            "scene_binding": {"location_id": "LOC-TEST-ROOM-001", "location_status": "provisional"},
        }
        self.save()
        normalized, _warnings = workflow.read_spec(self.spec_path, self.root)
        binding = normalized["prompt_design"]["scene_binding"]
        self.assertEqual(binding["location_folder"], "03_资产/地点/规划中/LOC-TEST-ROOM-001_测试房间")
        self.assertEqual(binding["location_card"], "03_资产/地点/规划中/LOC-TEST-ROOM-001_测试房间/地点卡.md")
        self.assertEqual(binding["space_bible"], "03_资产/地点/规划中/LOC-TEST-ROOM-001_测试房间/空间圣经.md")

    def test_provisional_location_does_not_inherit_registry_approved_plate(self):
        folder = self.root / "03_资产/地点/规划中/LOC-TEST-ROOM-001_测试房间"
        for name in ("地点卡.md", "空间圣经.md"):
            folder.mkdir(parents=True, exist_ok=True)
            (folder / name).write_text(f"# {name}\n", encoding="utf-8")
        plate = folder / "场景板/AI同意/旧四机位板.png"
        plate.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (32, 32), "gray").save(plate)
        registry = self.root / "03_资产/地点/_注册表/地点注册表.json"
        registry.parent.mkdir(parents=True, exist_ok=True)
        registry.write_text(json.dumps({"schema_version": "1.0.0", "locations": [{
            "id": "LOC-TEST-ROOM-001", "name": "测试房间", "category": "temporary",
            "status": "approved", "folder": "03_资产/地点/规划中/LOC-TEST-ROOM-001_测试房间",
            "approved_plate": workflow.relative(self.root, plate),
        }]}, ensure_ascii=False), encoding="utf-8")
        self.spec["prompt_design"] = {
            "profile": "provisional-replacement-v1",
            "scene_binding": {"location_id": "LOC-TEST-ROOM-001", "location_status": "provisional"},
        }
        self.save()
        normalized, _warnings = workflow.read_spec(self.spec_path, self.root)
        self.assertNotIn("approved_plate", normalized["prompt_design"]["scene_binding"])

    def test_new_location_id_collision_does_not_leave_orphan_scaffold(self):
        registry = self.root / "03_资产/地点/_注册表/地点注册表.json"
        registry.parent.mkdir(parents=True, exist_ok=True)
        registry.write_text(json.dumps({"schema_version": "1.0.0", "locations": [{
            "id": "LOC-TEST-ROOM-001", "name": "旧目录房间", "category": "temporary",
            "status": "provisional", "folder": "03_资产/地点/规划中/旧目录房间",
        }]}, ensure_ascii=False), encoding="utf-8")
        self.spec["prompt_design"] = {
            "profile": "collision-v1",
            "scene_binding": {
                "location_id": "LOC-TEST-ROOM-001",
                "location_name": "新目录房间",
                "location_category": "temporary",
                "location_status": "new",
                "allow_new_location_scaffold": True,
            },
        }
        self.save()
        with self.assertRaisesRegex(TaskSpecError, "地点 ID 已绑定其他目录"):
            self.prepare()
        self.assertFalse((self.root / "03_资产/地点/规划中/LOC-TEST-ROOM-001_新目录房间").exists())

    def test_approved_location_is_bound_from_registry_and_requires_plate(self):
        folder = self.root / "03_资产/地点/测试/LOC-TEST-ROOM-001_测试房间"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "地点卡.md").write_text("# 测试房间\n", encoding="utf-8")
        (folder / "空间圣经.md").write_text("# 空间圣经\n", encoding="utf-8")
        plate = folder / "场景板/AI同意/LOC-TEST-ROOM-001_四机位场景板_v001.png"
        plate.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (32, 32), "gray").save(plate)
        CLIENT.archive_asset(self.root, plate, "ai_accepted", dependency_basis="地点绑定测试")
        registry = self.root / "03_资产/地点/_注册表/地点注册表.json"
        registry.parent.mkdir(parents=True, exist_ok=True)
        registry.write_text(json.dumps({"locations": [{
            "id": "LOC-TEST-ROOM-001", "name": "测试房间", "category": "test",
            "status": "approved", "folder": workflow.relative(self.root, folder),
            "approved_plate": workflow.relative(self.root, plate),
        }]}, ensure_ascii=False), encoding="utf-8")
        self.spec["prompt_design"] = {
            "profile": "approved-location-v1",
            "scene_binding": {"location_id": "LOC-TEST-ROOM-001", "location_status": "approved"},
        }
        self.spec["production"]["references"] = [{"path": workflow.relative(self.root, plate), "role": "scene-reference"}]
        self.spec["request_contract"]["required_references"] = [{
            "path": workflow.relative(self.root, plate), "role": "scene-reference", "purpose": "只提供测试房间平面、机位和固定结构",
            "prohibited_inheritance": ["人物身份", "对白文字"],
        }]
        self.save()
        normalized, _ = workflow.read_spec(self.spec_path, self.root)
        binding = normalized["prompt_design"]["scene_binding"]
        self.assertEqual(binding["location_card"], workflow.relative(self.root, folder / "地点卡.md"))
        self.assertEqual(binding["space_bible"], workflow.relative(self.root, folder / "空间圣经.md"))
        self.assertEqual(binding["approved_plate"], workflow.relative(self.root, plate))
        task = self.prepare()["task"]
        self.assertIn("SCENE BINDING", task["prompt"].read_text(encoding="utf-8"))

    def test_blocking_reference_coverage_gap_stops_prepare(self):
        self.spec["prompt_design"] = {
            "profile": "gap-v1",
            "reference_coverage_gaps": [{"description": "缺少挂点和开合几何参考", "blocks_generation": True}],
        }
        self.save()
        with self.assertRaisesRegex(TaskSpecError, "参考覆盖缺口阻断生成"):
            self.prepare()

    def test_legacy_prompt_layout_is_unchanged_without_prompt_design(self):
        prompt = workflow.render_prompt(workflow.normalize_task_spec(copy.deepcopy(self.spec)))
        self.assertTrue(prompt.startswith("PRIMARY REQUEST\n"))
        self.assertIn("COMPOSITION\n单幅静物近景，柔和自然光", prompt)
        self.assertIn("VIEWS / PANELS\nP1: 单幅近景，苹果放在桌面", prompt)
        self.assertNotIn("FINAL IMAGE", prompt)

    def test_prompt_lint_flags_patterns_behind_user_rejections(self):
        from 视觉提示词编译器 import prompt_lint
        spec = workflow.normalize_task_spec(copy.deepcopy(self.spec))
        self.assertEqual(prompt_lint(spec, workflow.render_prompt(spec)), [])
        spec["user_intent"]["goal"] = "重新生成 S008 未央四格页"
        spec["panels"] = [{**spec["panels"][0], "panel_id": f"P{i}"} for i in range(1, 7)]
        spec["production"]["references"] = [{
            "path": "旧页.jpg", "role": "edit-target",
            "prompt_role": "仅作旧页修正目标；只提取白紫魔法门，不继承旧房间。",
        }]
        warnings = "\n".join(prompt_lint(spec, "P" * 2100 + " 连续执行两次得到候选 v014"))
        self.assertIn("超过 2000", warnings)
        self.assertIn("v014", warnings)
        self.assertIn("6 格", warnings)
        self.assertIn("object-reference", warnings)
        self.assertIn("identity-reference", warnings)

    def test_world_ledger_assets_add_reference_and_look_and_freeze_after_compile(self):
        import 世界台账 as ledger
        room = self.root / "03_资产/地点/用户同意/卧室板.png"
        room.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (32, 32), "green").save(room)
        CLIENT.archive_asset(self.root, room, "user_accepted", user_evidence="离线测试批准", dependency_basis="台账回归夹具")
        (self.root / "03_资产/世界台账.json").write_text(json.dumps({"schema": ledger.SCHEMA, "entries": [{
            "id": "LOC-TEST-ROOM-001", "kind": "location", "name": "测试卧室", "status": "approved",
            "reference": "03_资产/地点/用户同意/卧室板.png", "role": "scene-reference",
            "purpose": "只管卧室布局", "prohibited_inheritance": ["四宫格排版"],
            "look": "左窗蓝帘，中间单人床，右侧木门", "world": "测试"}]}, ensure_ascii=False), encoding="utf-8")
        self.spec["prompt_design"] = {"profile": "zh-comic-v1", "assets": [{"id": "LOC-TEST-ROOM-001"}]}
        self.save()
        prepared = self.prepare()
        prompt = prepared["task"]["prompt"].read_text(encoding="utf-8")
        self.assertIn("【固定设定（与以前的画面保持一致）】", prompt)
        self.assertIn("测试卧室：左窗蓝帘，中间单人床，右侧木门", prompt)
        self.assertIn("图1：只管卧室布局；不要照搬图1的四宫格排版", prompt)
        self.assertTrue(str(prepared["task"]["reference_images"][0]).endswith("卧室板.png"))
        # 台账后来改了描述：已编译版本保持原样，状态查询不报漂移。
        data = json.loads((self.root / "03_资产/世界台账.json").read_text(encoding="utf-8"))
        data["entries"][0]["look"] = "改过的描述"
        (self.root / "03_资产/世界台账.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        self.spec["version"] = "v002"
        self.save()
        self.assertIn("改过的描述", self.prepare()["task"]["prompt"].read_text(encoding="utf-8"))

    def test_mentioned_ledger_thing_must_bring_its_reference(self):
        import 世界台账 as ledger
        room = self.root / "03_资产/地点/用户同意/卧室板.png"
        room.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (32, 32), "green").save(room)
        CLIENT.archive_asset(self.root, room, "user_accepted", user_evidence="离线测试批准", dependency_basis="台账回归夹具")
        (self.root / "03_资产/世界台账.json").write_text(json.dumps({"schema": ledger.SCHEMA, "entries": [{
            "id": "LOC-TEST-ROOM-001", "kind": "location", "name": "测试卧室", "aliases": ["卧室"], "status": "approved",
            "reference": "03_资产/地点/用户同意/卧室板.png", "role": "scene-reference", "purpose": "只管卧室布局",
            "look": "左窗蓝帘，中间单人床", "world": "测试"}]}, ensure_ascii=False), encoding="utf-8")
        self.spec["user_intent"]["goal"] = "苹果放在卧室的桌子上"
        self.save()
        with self.assertRaisesRegex(TaskSpecError, "提到了“卧室”.*LOC-TEST-ROOM-001"):
            self.prepare()
        self.spec["user_intent"]["goal"] = "苹果放在桌子上，没有卧室背景"
        self.save()
        self.prepare()
        self.spec["version"] = "v002"
        self.spec["user_intent"]["goal"] = "苹果放在卧室的桌子上"
        self.spec["prompt_design"] = {"assets": [{"id": "LOC-TEST-ROOM-001", "reference": False}]}
        self.save()
        self.prepare()

    def test_world_ledger_unknown_asset_is_reported(self):
        self.spec["prompt_design"] = {"profile": "zh-comic-v1", "assets": [{"id": "LOC-NOPE-001"}]}
        self.save()
        with self.assertRaisesRegex(TaskSpecError, "世界台账里没有 LOC-NOPE-001"):
            self.prepare()

    def test_zh_comic_profile_writes_scene_once_and_panels_as_shot_action_expression(self):
        ref = self.root / "03_资产/用户同意/未央三视图.png"
        ref.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (32, 32), "blue").save(ref)
        CLIENT.archive_asset(self.root, ref, "user_accepted", user_evidence="离线测试批准", dependency_basis="中文漫画回归夹具")
        self.spec["user_intent"]["goal"] = "一张竖版两格漫画：未央在卧室打响指，打开魔法门"
        self.spec["production"]["composition"] = "竖版 2:3，上下两格，黑色细分格线"
        self.spec["production"]["references"] = [{"path": "03_资产/用户同意/未央三视图.png", "role": "identity-reference"}]
        self.spec["request_contract"]["required_references"] = [{
            "path": "03_资产/用户同意/未央三视图.png", "role": "identity-reference",
            "purpose": "只管未央的脸、发型、校服和身材比例", "prohibited_inheritance": ["白色背景", "三视图站姿"]}]
        self.spec["panels"] = [
            {"panel_id": "P1", "summary": "未央站在卧室中央，想去魔法世界",
             "shot": "中景平视", "action": "右手抬到胸前，拇指和中指捏在一起准备打响指", "expression": "眼睛弯起，嘴角上扬"},
            {"panel_id": "P2", "summary": "响指后，床右侧空地打开白紫色魔法门",
             "shot": "全景平视，同一机位", "action": "右手完成响指，左手自然下垂", "expression": "睁大眼睛，惊喜地张嘴"},
        ]
        self.spec["must_show"] = []
        self.spec["prompt_design"] = {
            "profile": "zh-comic-v1",
            "scene_lock": ["左侧窗户挂蓝色窗帘，中央一张单人床，右侧普通木门；两格机位相同"],
            "story_logic": ["P1 准备响指", "P2 响指后门才出现"],
            "text": [{"panel_id": "P2", "carrier": "对话框", "exact": "啪。", "placement": "人物右上方"}],
            "avoid": ["第二个未央"],
        }
        self.save()
        prepared = self.prepare()
        prompt = prepared["task"]["prompt"].read_text(encoding="utf-8")
        self.assertTrue(prompt.startswith("一张竖版两格漫画"))
        self.assertIn("图1：只管未央的脸、发型、校服和身材比例；不要照搬图1的白色背景、三视图站姿", prompt)
        self.assertEqual(prompt.count("蓝色窗帘"), 1)
        self.assertIn("【第2格】响指后", prompt)
        self.assertIn("神态：睁大眼睛，惊喜地张嘴", prompt)
        self.assertIn("逐字写“啪。”", prompt)
        self.assertNotIn("FINAL IMAGE", prompt)
        self.assertNotIn("S900", prompt)
        checks = {item["id"]: item for item in prepared["task"]["prompt_package"]["binary_checks"]}
        self.assertEqual(checks["CHK-TS-P2-must-show-PROMPT-PANEL-ACTION-P2"]["severity"], "hard")
        self.assertEqual(checks["CHK-TS-P1-must-show-PROMPT-PANEL-EXPRESSION-P1"]["severity"], "soft")
        self.assertIn("CHK-TS-PAGE-must-show-PROMPT-SCENE-LOCK-01", checks)
        self.assertIn("CHK-TS-PAGE-must-show-PROMPT-STORY-LOGIC-02", checks)
        self.assertEqual(prepared["warnings"], [])

    def test_status_discloses_uploaded_references_and_prompt_file(self):
        self.prepare()
        result = workflow.status(self.spec_path, self.root)
        refs = self.spec["production"].get("references", [])
        self.assertEqual(len(result["references"]), max(1, len(refs)))
        if refs:
            self.assertTrue(result["references"][0].startswith("图1｜"))
            self.assertIn(str((self.root / refs[0]["path"]).resolve()), result["references"][0])
        self.assertTrue(result["prompt_file"].endswith(".txt"))
        self.assertGreater(result["prompt_chars"], 0)
        self.assertEqual(workflow.reference_brief(self.spec, {"reference_roles": []}, self.root),
                         ["本次没有上传任何参考图，画面完全靠文字生成。"])

    def test_repeated_direction_rejections_promote_layout_rule(self):
        from 视觉经验 import append_lesson, promoted_rules
        for index, quote in enumerate(("图三传送门方向有问题，人在左", "图4传送门应该在人物背后，也就是左侧")):
            append_lesson(self.root, {"problem": quote, "tags": ["门"], "source": {"event_id": f"dir-{index}"}})
        self.assertEqual([rule["type"] for rule in promoted_rules(self.root)], ["方位"])
        self.spec["panels"] = [
            {"panel_id": "P1", "summary": "未央站在卧室，准备响指", "action": "右手抬起", "expression": "微笑"},
            {"panel_id": "P2", "summary": "门打开，未央走进去", "action": "向左迈步", "expression": "期待",
             "layout": ["未央在画面右侧，面朝左", "魔法门在未央身后、画面左侧"]},
        ]
        self.save()
        with self.assertRaisesRegex(TaskSpecError, "方位.*P1"):
            self.prepare()
        self.spec["panels"][0]["layout"] = ["未央在画面中央，面朝读者"]
        self.save()
        prepared = self.prepare()
        prompt = prepared["task"]["prompt"].read_text(encoding="utf-8")
        self.assertIn("位置：未央在画面右侧，面朝左；魔法门在未央身后、画面左侧", prompt)
        checks = {item["id"]: item for item in prepared["task"]["prompt_package"]["binary_checks"]}
        self.assertEqual(checks["CHK-TS-P2-must-show-PROMPT-PANEL-LAYOUT-P2-02"]["severity"], "hard")
        self.assertTrue(prepared["lessons"][0].startswith("通用规则（“方位”类问题已退回 2 次）"))

    def test_three_consecutive_rejections_stop_until_user_alignment(self):
        from 视觉经验 import append_lesson
        for index in range(3):
            append_lesson(self.root, {"problem": f"第{index}版还是不对", "verdict": "rejected",
                                      "source": {"event_id": f"stop-{index}", "task_id": self.spec["task_id"]}})
        with self.assertRaisesRegex(TaskSpecError, "连续 3 次被用户退回"):
            self.prepare()
        (self.root / "对齐确认.md").write_text("对，就是要一个红苹果放在桌子正中间。", encoding="utf-8")
        self.spec["approval_evidence"].append({"path": "对齐确认.md", "kind": "user-feedback", "claim": "对齐：用户确认只要桌子正中间一个红苹果"})
        self.save()
        self.assertEqual(self.prepare()["state"]["state"], "DESIGN")

    def test_repeated_missing_reference_rejections_require_identity_reference(self):
        from 视觉经验 import append_lesson
        for index, quote in enumerate(("你传入了哪些参考图？", "图3衣服错了，可能是参考图少了，搞成文字生成了")):
            append_lesson(self.root, {"problem": quote, "source": {"event_id": f"ref-{index}"}})
        self.spec["user_intent"]["goal"] = "未央站在桌边看苹果"
        self.save()
        with self.assertRaisesRegex(TaskSpecError, "参考缺失.*identity-reference"):
            self.prepare()

    def test_new_multi_panel_task_defaults_to_zh_comic_but_compiled_versions_do_not_drift(self):
        self.spec["panels"] = [{**self.spec["panels"][0], "panel_id": f"P{i}"} for i in (1, 2)]
        self.save()
        spec, _ = workflow.read_spec(self.spec_path, self.root)
        self.assertEqual(spec["prompt_design"]["profile"], "zh-comic-v2")
        self.assertTrue(workflow.render_prompt(spec).startswith("生成一张桌上的红苹果静物图\n"))
        # 已编译的版本：状态文件存在时不再套用默认值，旧 Prompt 字节保持不变。
        legacy = copy.deepcopy(self.spec)
        legacy["version"] = "v002"
        (workflow.package_paths(workflow.normalize_task_spec(legacy), self.root)["state"]).parent.mkdir(parents=True)
        (workflow.package_paths(workflow.normalize_task_spec(legacy), self.root)["state"]).write_text("{}", encoding="utf-8")
        self.spec_path.write_bytes(workflow.encoded(legacy))
        spec, _ = workflow.read_spec(self.spec_path, self.root)
        self.assertNotIn("prompt_design", spec)
        self.assertTrue(workflow.render_prompt(spec).startswith("PRIMARY REQUEST\n"))

    def test_prepare_surfaces_prompt_lint_as_warning_not_error(self):
        self.spec["panels"] = [{**self.spec["panels"][0], "panel_id": f"P{i}"} for i in range(1, 6)]
        self.save()
        prepared = self.prepare()
        self.assertTrue(any("5 格" in item for item in prepared["warnings"]), prepared["warnings"])
        self.assertEqual(prepared["state"]["state"], "DESIGN")

    def _add_kb_application(self, *, entry_id="entry-1"):
        receipt = self.root / "KB回执.json"
        receipt.write_text(json.dumps({
            "schema": "personal-kb.retrieval-receipt/v1", "retrieval_id": "receipt-1",
            "query": "offline test query", "repo": "oc", "branch": "main",
            "scope_anchors": ["test"],
            "hits": [{"entry_id": entry_id, "record_rev": "rev-1", "freshness_state": "fresh"}],
            "created_at": "2026-09-19T00:00:00Z",
        }, ensure_ascii=False), encoding="utf-8")
        self.spec["kb_application"] = {
            "retrieval_receipt": {"path": "KB回执.json", "sha256": CLIENT.sha256_file(receipt), "retrieval_id": "receipt-1"},
            "applications": [{
                "entry_id": entry_id, "record_rev": "rev-1", "adoption": "used-fix",
                "effect": "把历史失败归因落实到本次构图计划",
                "plan_change_ref": "production.composition",
                "check_ids": ["CHK-TS-PAGE-must-show-APPLE"],
            }],
        }
        self.save()

    def test_kb_application_binds_receipt_and_check_without_prompt_leak(self):
        self._add_kb_application()
        task = self.prepare()["task"]
        self.assertEqual(task["kb_application"]["retrieval_receipt"]["retrieval_id"], "receipt-1")
        self.assertEqual(task["prompt_package"]["kb_application"]["applications"][0]["entry_id"], "entry-1")
        prompt = task["prompt"].read_text(encoding="utf-8")
        self.assertNotIn("receipt-1", prompt)
        self.assertNotIn("entry-1", prompt)

    def test_kb_application_requires_exact_receipt_hit(self):
        self._add_kb_application(entry_id="missing-entry")
        raw = json.loads(self.spec_path.read_text(encoding="utf-8"))
        raw["kb_application"]["applications"][0]["entry_id"] = "not-in-receipt"
        self.spec_path.write_bytes(workflow.encoded(raw))
        with self.assertRaisesRegex(TaskSpecError, "未精确命中回执"):
            self.prepare()

    def test_kb_application_rejects_fake_plan_reference(self):
        self._add_kb_application()
        raw = json.loads(self.spec_path.read_text(encoding="utf-8"))
        raw["kb_application"]["applications"][0]["plan_change_ref"] = "production.not_a_real_field"
        self.spec_path.write_bytes(workflow.encoded(raw))
        with self.assertRaisesRegex(TaskSpecError, "未定位到当前 TaskSpec 字段"):
            self.prepare()

    def test_kb_application_allows_stable_list_selector_and_multiple_sources(self):
        self._add_kb_application()
        raw = json.loads(self.spec_path.read_text(encoding="utf-8"))
        raw["kb_application"]["applications"][0]["plan_change_ref"] = "panels.P1.summary"
        self.spec_path.write_bytes(workflow.encoded(raw))
        self.prepare()

        raw["kb_application"]["applications"].append({
            "entry_id": "entry-2", "record_rev": "rev-2", "adoption": "used-decide",
            "effect": "第二条历史经验改变构图计划",
            "plan_change_ref": "panels.P1.summary",
            "check_ids": ["CHK-TS-PAGE-must-show-APPLE"],
        })
        receipt_path = self.root / "KB回执.json"
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        receipt["hits"].append({"entry_id": "entry-2", "record_rev": "rev-2", "freshness_state": "fresh"})
        receipt_path.write_text(json.dumps(receipt, ensure_ascii=False), encoding="utf-8")
        raw["kb_application"]["retrieval_receipt"]["sha256"] = CLIENT.sha256_file(receipt_path)
        raw["version"] = "v002"
        self.spec_path.write_bytes(workflow.encoded(raw))
        prepared = self.prepare()
        self.assertEqual(len(prepared["task"]["kb_application"]["applications"]), 2)

    def test_kb_application_allows_four_actual_uses_and_entry_ids_unique(self):
        self._add_kb_application()
        raw = json.loads(self.spec_path.read_text(encoding="utf-8"))
        base = raw["kb_application"]["applications"][0]
        raw["kb_application"]["applications"] = [
            dict(base, entry_id=f"entry-{index}", record_rev=f"rev-{index}",
                 plan_change_ref=f"production.composition" if index == 1 else f"panels.P1.summary")
            for index in range(1, 5)
        ]
        receipt_path = self.root / "KB回执.json"
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        receipt["hits"] = [
            {"entry_id": f"entry-{index}", "record_rev": f"rev-{index}", "freshness_state": "fresh"}
            for index in range(1, 5)
        ]
        receipt_path.write_text(json.dumps(receipt, ensure_ascii=False), encoding="utf-8")
        raw["kb_application"]["retrieval_receipt"]["sha256"] = CLIENT.sha256_file(receipt_path)
        raw["version"] = "v002"
        self.spec_path.write_bytes(workflow.encoded(raw))
        prepared = self.prepare()
        self.assertEqual(len(prepared["task"]["kb_application"]["applications"]), 4)

    def test_errors_are_reported_together_before_writing(self):
        self.spec.update(version="bad", panels=None, production=[])
        self.save()
        with self.assertRaises(TaskSpecError) as caught:
            self.prepare()
        for field in ("version", "panels", "production"):
            self.assertIn(field, str(caught.exception))
        self.assertFalse((self.root / "02_故事").exists())

    def reference_edit(self):
        refs = []
        for name, color, role, purpose in (
            ("基线.png", "red", "edit-target", "仅修P2苹果颜色，保留P1形状"),
            ("风格.png", "blue", "identity-reference", "保持同一绘画风格"),
        ):
            path = self.root / "03_资产/用户同意" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            Image.new("RGB", (32, 32), color).save(path)
            CLIENT.archive_asset(self.root, path, "user_accepted", user_evidence="离线测试批准",
                                 dependency_basis="离线测试合成资产")
            refs.append({"path": workflow.relative(self.root, path), "role": role, "purpose": purpose})
        self.spec["production"].update(mode="edit", method="edit-existing",
            references=[{"path": item["path"], "role": item["role"]} for item in refs])
        self.spec["panels"].append({"panel_id": "P2", "summary": "第二格苹果颜色改变"})
        self.spec["request_contract"].update(required_references=refs, baseline_path=refs[0]["path"],
            preserve=[{"id": "P1-SHAPE", "panel_id": "P1", "feature": "shape", "description": "红苹果形状保持圆润"}],
            changes=[{"id": "P2-COLOR", "panel_id": "P2", "feature": "color", "description": "苹果颜色改为绿色"}])
        self.save()

    def test_new_task_requires_explicit_user_request_contract(self):
        del self.spec["request_contract"]
        self.save()
        with self.assertRaisesRegex(TaskSpecError, "新任务必须填写"):
            self.prepare()

    def test_legacy_compiled_task_remains_readable(self):
        del self.spec["request_contract"]
        self.save()
        spec, _ = workflow.read_spec(self.spec_path, self.root)
        paths, documents = workflow.derive_documents(spec, self.root)
        for key, content in documents.items():
            paths[key].parent.mkdir(parents=True, exist_ok=True)
            paths[key].write_bytes(content)
        paths["preflight"].write_text("# 历史预检\n", encoding="utf-8")
        task = CLIENT.load_task(paths["task"], require_archive_target=True)
        states.initialize_task_state(self.root, task, reason="历史兼容夹具")
        self.assertEqual(self.prepare()["state"]["state"], "DESIGN")

    def test_missing_reference_or_wrong_role_rejected_before_network(self):
        self.reference_edit()
        for refs in (self.spec["production"]["references"][:1],
                     [{**item, "role": "scene-reference"} for item in self.spec["production"]["references"]]):
            self.spec["production"]["references"] = refs
            self.save()
            with mock.patch.object(CLIENT, "request_generation") as request:
                with self.assertRaisesRegex(TaskSpecError, "必需参考清单|edit-target"):
                    self.prepare()
                request.assert_not_called()
            self.assertFalse(list(self.logs.glob("交付预算_*.json")))

    def test_preservation_and_changes_are_compiled_to_hard_checks(self):
        self.reference_edit()
        task = self.prepare()["task"]
        prompt = task["prompt"].read_text(encoding="utf-8")
        # 多格新任务默认 zh-comic-v2：保留/修改须带上对应格与特征，避免作用域丢失。
        self.assertIn("【保持不变】\n第1格 / shape：红苹果形状保持圆润", prompt)
        self.assertIn("【本次要改】\n第2格 / color：苹果颜色改为绿色", prompt)
        self.assertIn("保持同一绘画风格", prompt)
        checks = [item for item in task["prompt_package"]["binary_checks"]
                  if any(key.startswith("CONTRACT-") for key in item.get("task_spec_item_ids", []))]
        self.assertEqual(len(checks), 2)
        self.assertTrue(all(item["severity"] == "hard" for item in checks))
        snapshot = CLIENT.capture_request_snapshot(task)
        self.assertEqual(snapshot.reference_bytes, tuple(path.read_bytes() for path in task["references"]))

    def test_preserve_change_conflict_is_rejected(self):
        self.reference_edit()
        self.spec["request_contract"]["changes"][0].update(panel_id="P1", feature="shape")
        self.save()
        with self.assertRaisesRegex(TaskSpecError, "同时保留与修改"):
            self.prepare()

    def test_snapshot_rejects_changed_roles_missing_checks_and_missing_upload(self):
        self.reference_edit()
        task = self.prepare()["task"]
        variants = []
        role = copy.deepcopy(task)
        role["prompt_package"]["reference_roles"][1]["role"] = "scene-reference"
        variants.append(role)
        checks = copy.deepcopy(task)
        checks["prompt_package"]["binary_checks"] = checks["prompt_package"]["binary_checks"][:1]
        variants.append(checks)
        upload = copy.deepcopy(task)
        upload["references"] = upload["references"][:1]
        variants.append(upload)
        for variant in variants:
            with self.assertRaises(CLIENT.ConfigError):
                CLIENT.capture_request_snapshot(variant)
        self.assertFalse(list(self.logs.glob("交付预算_*.json")))

    def test_reference_swap_at_snapshot_spends_no_budget_and_makes_no_request(self):
        self.reference_edit()
        prepared = self.prepare()
        original = CLIENT.capture_request_snapshot
        def swap_then_capture(task):
            Image.new("RGB", (32, 32), "green").save(task["references"][1])
            return original(task)
        with mock.patch.object(CLIENT, "capture_request_snapshot", side_effect=swap_then_capture), \
             mock.patch.object(CLIENT, "request_generation") as request, \
             mock.patch.object(CLIENT, "query_balance") as balance:
            with self.assertRaisesRegex(CLIENT.ConfigError, "参考图已被替换"):
                workflow.run_prepared(prepared, {"AI_PAI_BASE_URL": "https://aipais.de/v1", "AI_PAI_API_KEY": "offline"}, self.root, CLIENT)
            request.assert_not_called()
            balance.assert_not_called()
        self.assertFalse(list(self.logs.glob("交付预算_*.json")))

    def test_show_hide_conflict_is_rejected(self):
        self.spec["must_show"][0]["object_id"] = "apple"
        self.spec["must_hide"] = [{"id": "HIDE", "object_id": "apple", "description": "苹果不能出现", "source": "冲突输入"}]
        self.save()
        with self.assertRaisesRegex(TaskSpecError, "同时要求可见和不可见"):
            self.prepare()

    def test_immutable_package_cannot_be_overwritten(self):
        original = self.prepare()["task"]
        old = original["prompt"].read_bytes()
        self.spec["production"]["composition"] = "换一个新构图，不覆盖上一版"
        self.save()
        with self.assertRaisesRegex(TaskSpecError, "递增 version"):
            self.prepare()
        self.assertEqual(original["prompt"].read_bytes(), old)
        self.spec["version"] = "v002"
        self.save()
        self.assertNotEqual(self.prepare()["task"]["prompt"], original["prompt"])

    def test_different_tasks_in_same_directory_do_not_collide(self):
        first = self.prepare()["task"]
        self.spec["task_id"] = "S900.other-apple"
        self.save()
        second = self.prepare()["task"]
        self.assertNotEqual(first["task_path"], second["task_path"])
        self.assertNotEqual(first["output_path"], second["output_path"])

    def test_status_rejects_source_spec_drift_after_compilation(self):
        self.prepare()
        self.spec["user_intent"]["goal"] = "改成一张桌上的蓝色梨子静物图"
        self.save()
        with self.assertRaisesRegex(TaskSpecError, "源 TaskSpec 与已编译生产材料不一致"):
            workflow.status(self.spec_path, self.root)

    def test_new_version_cannot_change_budget_id(self):
        self.prepare()
        self.spec["version"] = "v002"
        self.spec["production"]["budget_id"] = "fresh-budget"
        self.save()
        with self.assertRaisesRegex(budget.BudgetError, "身份已冻结"):
            self.prepare()

    def test_scoped_relations_and_state_changes_survive_compilation(self):
        self.spec["panels"].append({"panel_id": "P2", "summary": "第二幅近景，打开盒子", "allowed_state_changes": ["OPEN"]})
        self.spec["panels"][0]["relations"] = ["CONTACT"]
        self.spec["relations"] = [{"id": "CONTACT", "description": "苹果底部与桌面保持接触，不要悬空", "source": "批准要求", "endpoints": ["apple", "table"], "hard": True}]
        self.spec["allowed_state_changes"] = [{"id": "OPEN", "description": "盒子由闭合变为打开", "allowed_panels": ["P2"]}]
        self.save()
        task = self.prepare()["task"]
        prompt = task["prompt"].read_text(encoding="utf-8")
        self.assertIn("第1格：苹果底部", prompt)
        self.assertIn("只在第2格变化：盒子", prompt)
        checks = task["prompt_package"]["binary_checks"]
        relation = next(item for item in checks if "CONTACT" in item.get("task_spec_item_ids", []))
        self.assertEqual(relation["severity"], "hard")
        self.assertEqual(relation["panel_id"], "P1")
        self.assertIn("CONTACT", {item["id"] for item in CLIENT.load_json(task["approved_function_card"])["requirements"]})

    def test_conflicting_panel_scope_is_rejected(self):
        self.spec["panels"][0]["allowed_state_changes"] = ["OPEN"]
        self.spec["panels"].append({"panel_id": "P2", "summary": "第二幅近景，打开盒子"})
        self.spec["allowed_state_changes"] = [{"id": "OPEN", "description": "盒子只在第二格打开", "allowed_panels": ["P2"]}]
        self.save()
        with self.assertRaisesRegex(TaskSpecError, "作用域冲突"):
            self.prepare()

    def test_compilation_failure_rolls_back_only_created_files(self):
        with mock.patch.object(CLIENT, "load_task", side_effect=CLIENT.ConfigError("injected validation failure")):
            with self.assertRaisesRegex(CLIENT.ConfigError, "injected"):
                self.prepare()
        self.spec["production"]["style"] = "水彩质感"
        self.save()
        self.assertEqual(self.prepare()["state"]["state"], "DESIGN")
        self.assertTrue(self.approval.is_file())

    def test_advisory_is_not_a_bypass_flag(self):
        task = self.prepare()["task"]
        raw = CLIENT.load_json(task["task_path"])
        raw["compiled_by"] = "handwritten"
        CLIENT.atomic_write_json(task["task_path"], raw)
        with self.assertRaisesRegex(CLIENT.ConfigError, "自动编译"):
            CLIENT.load_task(task["task_path"])

    def test_task_spec_cannot_switch_to_required_memory_to_skip_compiled_gate(self):
        task = self.prepare()["task"]
        raw = CLIENT.load_json(task["task_path"])
        raw["memory_policy"] = "required"
        CLIENT.atomic_write_json(task["task_path"], raw)
        with self.assertRaisesRegex(CLIENT.ConfigError, "必须使用 memory_policy=advisory"):
            CLIENT.load_task(task["task_path"])

    def test_forged_prompt_is_rejected_even_with_updated_hash(self):
        task = self.prepare()["task"]
        task["prompt"].write_text("unapproved prompt", encoding="utf-8")
        raw = CLIENT.load_json(task["task_path"])
        raw["prompt_sha256"] = CLIENT.sha256_file(task["prompt"])
        CLIENT.atomic_write_json(task["task_path"], raw)
        with self.assertRaisesRegex(CLIENT.ConfigError, "TaskSpec 不一致"):
            CLIENT.load_task(task["task_path"])

    def test_generated_resume_does_not_call_model(self):
        task = self.prepare()["task"]
        self.generated(task)
        prepared = self.prepare()
        with mock.patch.object(CLIENT, "execute") as execute:
            workflow.run_prepared(prepared, {}, self.root, CLIENT)
            execute.assert_not_called()
        self.assertEqual(workflow.status(self.spec_path, self.root)["next_action"], "show-user-or-pixel-review")

    def test_ready_preflight_without_retrieval_id(self):
        task = self.prepare()["task"]
        self.ready(task)
        self.assertEqual(CLIENT.validate_preflight_for_execute(task)["RETRIEVAL_ID"], "")

    def fake_download(self, _url, output, **_kwargs):
        output.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (32, 32), (90, 40, 50)).save(output)
        return CLIENT.ImageMetadata("PNG", 32, 32, "RGB", output.stat().st_size, CLIENT.sha256_file(output)), []

    def test_run_executes_once_and_full_review_closes(self):
        prepared = self.prepare()
        dotenv = {"AI_PAI_BASE_URL": "https://aipais.de/v1", "AI_PAI_API_KEY": "offline-fixture-key"}
        with mock.patch.object(CLIENT, "request_generation", return_value="https://example.invalid/original.png") as request:
            with mock.patch.object(CLIENT, "reliable_download", side_effect=self.fake_download):
                workflow.run_prepared(prepared, dotenv, self.root, CLIENT)
                workflow.run_prepared(self.prepare(), dotenv, self.root, CLIENT)
            request.assert_called_once()
        task = self.prepare()["task"]
        ledger = budget.read(self.logs, task)
        self.assertEqual(len(ledger["requests"]), 1)
        self.assertEqual(ledger["requests"][0]["status"], "downloaded")
        workflow.review_prepared(self.prepare(), self.review(task), self.root, CLIENT)
        self.assertEqual(workflow.status(self.spec_path, self.root)["state"], "CLOSED")

    def test_download_resume_does_not_reserve_another_model_request(self):
        dotenv = {"AI_PAI_BASE_URL": "https://aipais.de/v1", "AI_PAI_API_KEY": "offline-fixture-key"}
        with mock.patch.object(CLIENT, "request_generation", return_value="https://example.invalid/original.png"):
            with mock.patch.object(CLIENT, "reliable_download", side_effect=CLIENT.TransferError("offline download interrupted")):
                with self.assertRaises(CLIENT.TransferError):
                    workflow.run_prepared(self.prepare(), dotenv, self.root, CLIENT)
        self.assertEqual(workflow.status(self.spec_path, self.root)["next_action"], "resume-download")
        task = self.prepare()["task"]
        with mock.patch.object(CLIENT, "reliable_download", side_effect=self.fake_download):
            workflow.resume_prepared(self.prepare(), self.root, CLIENT)
        ledger = budget.read(self.logs, task)
        self.assertEqual(len(ledger["requests"]), 1)
        self.assertEqual(ledger["requests"][0]["status"], "downloaded")

    def test_bad_api_config_does_not_spend_budget(self):
        prepared = self.prepare()
        task_bytes = prepared["task"]["task_path"].read_bytes()
        state_path = self.root / prepared["state"]["state_file"]
        state_bytes = state_path.read_bytes()
        with self.assertRaisesRegex(TaskSpecError, "Base URL"):
            workflow.run_prepared(prepared, {"AI_PAI_BASE_URL": "https://unapproved.invalid/v1", "AI_PAI_API_KEY": "offline"}, self.root, CLIENT)
        self.assertFalse(list(self.logs.glob("交付预算_*.json")))
        self.assertEqual(prepared["task"]["task_path"].read_bytes(), task_bytes)
        self.assertEqual(state_path.read_bytes(), state_bytes)

    def test_unresolved_budget_does_not_detach_task_projection(self):
        prepared = self.prepare()
        task = prepared["task"]
        number = budget.reserve(self.logs, task, minimum_interval=0)
        budget.finish(self.logs, task, number, "remote-unknown")
        task_bytes = task["task_path"].read_bytes()
        state_path = self.root / prepared["state"]["state_file"]
        state_bytes = state_path.read_bytes()
        dotenv = {"AI_PAI_BASE_URL": "https://aipais.de/v1", "AI_PAI_API_KEY": "offline-fixture-key"}

        with self.assertRaisesRegex(TaskSpecError, "尚未核对"):
            workflow.run_prepared(prepared, dotenv, self.root, CLIENT)

        self.assertEqual(task["task_path"].read_bytes(), task_bytes)
        self.assertEqual(state_path.read_bytes(), state_bytes)

    def test_controlled_route_rejects_unsupported_capability(self):
        self.spec["route"] = copy.deepcopy(workflow.normalize_task_spec(self.spec)["route"])
        self.spec["route"]["selected"] = "controlled"
        self.spec["route"]["controlled"].update(allowed=True, required_capabilities=["mask"])
        self.save()
        with self.assertRaisesRegex((TaskSpecError, CLIENT.ConfigError), "能力不足"):
            self.prepare()

    def test_review_archives_and_closes_without_kb(self):
        task = self.prepare()["task"]
        self.generated(task)
        review = self.review(task, soft_fail=True)
        workflow.review_prepared(self.prepare(), review, self.root, CLIENT)
        result = workflow.status(self.spec_path, self.root)
        self.assertEqual(result["state"], "CLOSED")
        self.assertEqual(result["review_verdict"], "passed")
        self.assertEqual(result["user_verdict"], "not_provided")
        self.assertIn("/AI同意/", result["output"])
        before = (self.root / result["state_file"]).read_bytes()
        workflow.review_prepared(self.prepare(), review, self.root, CLIENT)
        self.assertEqual((self.root / result["state_file"]).read_bytes(), before)

    def test_failed_hard_check_remains_failed(self):
        task = self.prepare()["task"]
        self.generated(task)
        workflow.review_prepared(self.prepare(), self.review(task, hard_fail=True), self.root, CLIENT)
        result = workflow.status(self.spec_path, self.root)
        self.assertEqual(result["review_verdict"], "blocked")
        self.assertIn("/拒绝/", result["output"])

    def test_reviewed_resume_rechecks_bound_dependency_proof_before_close(self):
        task = self.prepare()["task"]
        self.generated(task)
        review = self.review(task)
        CLIENT.apply_fresh_context_review(task, review)
        self.assertEqual(self.prepare()["state"]["state"], "REVIEWED")
        with mock.patch.object(CLIENT, "prove_and_apply_generation_dependencies", side_effect=ValueError("dependency unavailable")) as proof:
            with self.assertRaisesRegex(ValueError, "dependency unavailable"):
                workflow.review_prepared(self.prepare(), self.root / "unrelated-review.json", self.root, CLIENT)
            self.assertEqual(proof.call_args.args[2], review)
        self.assertEqual(self.prepare()["state"]["state"], "REVIEWED")
        workflow.review_prepared(self.prepare(), review, self.root, CLIENT)
        self.assertEqual(self.prepare()["state"]["state"], "CLOSED")

    def closed_feedback(self):
        from 视觉用户反馈 import apply_feedback
        task = self.prepare()["task"]
        self.generated(task)
        workflow.review_prepared(self.prepare(), self.review(task), self.root, CLIENT)
        evidence = self.root / "用户裁决原文.md"
        evidence.write_text("这张通过。只认可第一格。后来发现错误，退回。", encoding="utf-8")
        result = workflow.status(self.spec_path, self.root)
        feedback = {"schema": "twilight.user-feedback/v1", "event_id": "accept-001",
            "task_id": self.spec["task_id"], "version": self.spec["version"],
            "output_sha256": CLIENT.sha256_file(self.root / result["output"]),
            "verdict": "accepted", "scope": ["PAGE"],
            "evidence": {"path": "用户裁决原文.md", "quote": "这张通过。"}}
        path = self.root / "反馈.json"
        path.write_bytes(workflow.encoded(feedback))
        return apply_feedback, path, feedback

    def test_user_feedback_syncs_archive_registry_state_and_is_idempotent(self):
        from 视觉状态 import load_registry
        apply, path, feedback = self.closed_feedback()
        with mock.patch.object(CLIENT, "request_generation") as request:
            first = apply(self.spec_path, path, self.root, CLIENT)
            second = apply(self.spec_path, path, self.root, CLIENT)
            request.assert_not_called()
        self.assertEqual(first, second)
        result = workflow.status(self.spec_path, self.root)
        self.assertEqual(result["state"], "CLOSED")
        self.assertEqual(result["user_verdict"], "accepted")
        self.assertEqual(result["next_action"], "complete")
        self.assertFalse(result["model_call_allowed"])
        self.assertIn("/用户同意/", result["output"])
        entry = next(item for item in load_registry(self.root)["assets"] if item["path"] == result["output"])
        self.assertEqual(entry["user_verdict"], "accepted")
        self.assertEqual(entry["dependency_state"], "current")
        self.assertEqual(len(entry["user_feedback_events"]), 1)

    def generated_feedback(self, verdict, quote, event_id):
        from 视觉用户反馈 import apply_feedback
        task = self.prepare()["task"]
        self.generated(task)
        (self.root / "用户裁决原文.md").write_text("可以。第三格不对，退回。", encoding="utf-8")
        feedback = {"schema": "twilight.user-feedback/v1", "event_id": event_id,
            "task_id": self.spec["task_id"], "version": self.spec["version"],
            "output_sha256": CLIENT.sha256_file(task["output_path"]),
            "verdict": verdict, "scope": ["PAGE"],
            "evidence": {"path": "用户裁决原文.md", "quote": quote}}
        path = self.root / "反馈.json"
        path.write_bytes(workflow.encoded(feedback))
        return apply_feedback, path

    def test_user_can_accept_generated_image_without_ai_review(self):
        from 视觉状态 import load_registry
        apply, path = self.generated_feedback("accepted", "可以。", "direct-ok")
        self.assertEqual(workflow.status(self.spec_path, self.root)["next_action"], "show-user-or-pixel-review")
        first = apply(self.spec_path, path, self.root, CLIENT)
        self.assertEqual(apply(self.spec_path, path, self.root, CLIENT), first)
        result = workflow.status(self.spec_path, self.root)
        self.assertEqual(result["state"], "CLOSED")
        self.assertEqual(result["review_verdict"], "not_run")
        self.assertEqual(result["user_verdict"], "accepted")
        self.assertEqual(result["next_action"], "complete")
        self.assertIn("/用户同意/", result["output"])
        entry = next(item for item in load_registry(self.root)["assets"] if item["path"] == result["output"])
        self.assertEqual(entry["review_verdict"], "not_run")
        self.assertEqual(len(entry["user_feedback_events"]), 1)

    def test_user_can_reject_generated_image_without_ai_review(self):
        apply, path = self.generated_feedback("rejected", "第三格不对，退回。", "direct-no")
        state = apply(self.spec_path, path, self.root, CLIENT)
        self.assertEqual(state["state"], "CLOSED")
        self.assertEqual(state["user_verdict"], "rejected")
        self.assertEqual(state["current_delivery_state"], "rejected-not-delivered")
        self.assertIn("/拒绝/", state["projections"]["output_path"])

    def test_next_version_copies_spec_with_user_verdict_evidence(self):
        apply, path = self.generated_feedback("rejected", "第三格不对，退回。", "direct-no")
        apply(self.spec_path, path, self.root, CLIENT)
        target = workflow.next_version(self.spec_path, self.root)
        draft = json.loads(target.read_text(encoding="utf-8"))
        self.assertEqual(draft["version"], "v002")
        self.assertEqual(draft["task_id"], self.spec["task_id"])
        self.assertTrue(any("第三格不对" in item["claim"] for item in draft["approval_evidence"]))
        with self.assertRaises(TaskSpecError):
            workflow.next_version(self.spec_path, self.root)
        self.assertEqual(workflow.prepare(target, self.root, client=CLIENT)["state"]["state"], "DESIGN")

    def test_partial_acceptance_does_not_accept_whole_page(self):
        apply, path, feedback = self.closed_feedback()
        feedback.update(scope=["P1"])
        feedback["evidence"]["quote"] = "只认可第一格。"
        path.write_bytes(workflow.encoded(feedback))
        result = apply(self.spec_path, path, self.root, CLIENT)
        self.assertEqual(result["user_verdict"], "mixed")
        self.assertEqual(result["current_delivery_state"], "pending")
        self.assertIn("/AI同意/", result["projections"]["output_path"])
        from 视觉状态 import load_registry
        entry = next(item for item in load_registry(self.root)["assets"] if item["path"] == result["projections"]["output_path"])
        self.assertEqual(entry["dependency_state"], "stale")

    def test_later_rejection_preserves_ai_review_and_prior_user_event(self):
        from 视觉状态 import load_registry
        apply, path, feedback = self.closed_feedback()
        apply(self.spec_path, path, self.root, CLIENT)
        feedback.update(event_id="reject-002", verdict="rejected")
        feedback["evidence"]["quote"] = "后来发现错误，退回。"
        path.write_bytes(workflow.encoded(feedback))
        with self.assertRaisesRegex(TaskSpecError, "supersedes"):
            apply(self.spec_path, path, self.root, CLIENT)
        feedback["supersedes"] = "accept-001"
        path.write_bytes(workflow.encoded(feedback))
        state = apply(self.spec_path, path, self.root, CLIENT)
        self.assertEqual(state["model_review_verdict"], "passed")
        self.assertEqual(state["user_verdict"], "rejected")
        entry = next(item for item in load_registry(self.root)["assets"] if item["path"] == state["projections"]["output_path"])
        self.assertEqual(entry["review_verdict"], "passed")
        self.assertEqual(len(entry["user_feedback_events"]), 2)

    def test_user_rejection_becomes_a_lesson_shown_at_next_prepare(self):
        from 视觉经验 import load_lessons
        apply, path, feedback = self.closed_feedback()
        feedback.update(event_id="reject-apple", verdict="rejected",
                        lesson={"rule": "苹果只画一个，放在桌面中央", "tags": ["苹果"]})
        feedback["evidence"]["quote"] = "后来发现错误，退回。"
        path.write_bytes(workflow.encoded(feedback))
        apply(self.spec_path, path, self.root, CLIENT)
        apply(self.spec_path, path, self.root, CLIENT)
        lessons = load_lessons(self.root)
        self.assertEqual(len(lessons), 1)
        self.assertIn("S900", lessons[0]["tags"])
        self.assertEqual(lessons[0]["rule"], "苹果只画一个，放在桌面中央")
        self.spec["version"] = "v002"
        self.save()
        prepared = self.prepare()
        self.assertTrue(any("后来发现错误" in item and "苹果只画一个" in item for item in prepared["lessons"]))

    def test_wrong_feedback_identity_or_quote_makes_no_change(self):
        apply, path, feedback = self.closed_feedback()
        original = workflow.status(self.spec_path, self.root)
        for update in ({"output_sha256": "0" * 64}, {"version": "v999"},
                       {"evidence": {"path": "用户裁决原文.md", "quote": "不存在的认可"}}):
            path.write_bytes(workflow.encoded({**feedback, **update}))
            with self.assertRaises(TaskSpecError):
                apply(self.spec_path, path, self.root, CLIENT)
            self.assertEqual(workflow.status(self.spec_path, self.root), original)

    def test_feedback_resumes_after_archive_without_reopening_execution(self):
        apply, path, feedback = self.closed_feedback()
        with mock.patch.object(states, "repair_delivery_path", side_effect=RuntimeError("中断夹具")):
            with self.assertRaisesRegex(RuntimeError, "中断夹具"):
                apply(self.spec_path, path, self.root, CLIENT)
        state = apply(self.spec_path, path, self.root, CLIENT)
        self.assertEqual(state["state"], "CLOSED")
        self.assertEqual(state["user_verdict"], "accepted")
        self.assertFalse(state["model_call_allowed"])

    def test_feedback_resumes_move_before_pointer_rewrite(self):
        import 视觉状态 as asset_states
        apply, path, feedback = self.closed_feedback()
        with mock.patch.object(asset_states, "rewrite_path_references", side_effect=RuntimeError("移动后中断")):
            with self.assertRaisesRegex(RuntimeError, "移动后中断"):
                apply(self.spec_path, path, self.root, CLIENT)
        result = apply(self.spec_path, path, self.root, CLIENT)
        self.assertEqual(result["user_verdict"], "accepted")
        self.assertEqual(result["state"], "CLOSED")

    def test_feedback_event_cannot_be_reused_with_changed_content(self):
        apply, path, feedback = self.closed_feedback()
        apply(self.spec_path, path, self.root, CLIENT)
        feedback["verdict"] = "rejected"
        path.write_bytes(workflow.encoded(feedback))
        with self.assertRaisesRegex(TaskSpecError, "重用"):
            apply(self.spec_path, path, self.root, CLIENT)

    def test_feedback_archive_is_applied_when_kb_is_unavailable_and_retry_only_relinks(self):
        apply, path, feedback = self.closed_feedback()
        unavailable = {"status": "unavailable", "reason": "missing KB script"}
        with mock.patch("视觉用户反馈._link_kb_feedback", return_value=unavailable):
            first = apply(self.spec_path, path, self.root, CLIENT)
        receipt_path = next(self.root.glob("02_故事/**/用户裁决_accept-001.json"))
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        self.assertEqual(first["user_verdict"], "accepted")
        self.assertEqual(receipt["status"], "applied")
        self.assertEqual(receipt["kb_outcome_link"]["status"], "unavailable")
        with mock.patch("视觉用户反馈._link_kb_feedback", return_value={"status": "linked", "event_id": "accept-001", "supersedes": ["generation-1"]}), \
             mock.patch("视觉状态.archive_asset", side_effect=AssertionError("retry must not move asset")):
            second = apply(self.spec_path, path, self.root, CLIENT)
        self.assertEqual(second["user_verdict"], "accepted")
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        self.assertEqual(receipt["kb_outcome_link"]["status"], "linked")

    def test_feedback_write_failure_remains_honest_local_success(self):
        apply, path, feedback = self.closed_feedback()
        result = {"status": "failed", "reason": "simulated write failure"}
        with mock.patch("视觉用户反馈._link_kb_feedback", return_value=result):
            state = apply(self.spec_path, path, self.root, CLIENT)
        receipt_path = next(self.root.glob("02_故事/**/用户裁决_accept-001.json"))
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        self.assertEqual(state["state"], "CLOSED")
        self.assertEqual(receipt["status"], "applied")
        self.assertEqual(receipt["kb_outcome_link"]["status"], "failed")


class BudgetTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.logs = Path(temporary.name)
        self.task = {"logical_task_id": "S900.apple.v001", "generation_identity": "route-1", "max_generation_attempts": 3}

    def test_budget_shared_by_version_mode_and_carrier(self):
        for index in range(3):
            task = {**self.task, "logical_task_id": f"S900.apple.v{index+1:03}", "mode": "edit" if index else "generate", "generation_identity": f"route-{index}"}
            number = budget.reserve(self.logs, task, minimum_interval=0)
            budget.finish(self.logs, task, number, "downloaded")
        with self.assertRaisesRegex(budget.BudgetError, "总预算已耗尽"):
            budget.reserve(self.logs, {**self.task, "logical_task_id": "S900.apple.v999"}, minimum_interval=0)

    def test_unknown_request_blocks_new_version(self):
        number = budget.reserve(self.logs, self.task, minimum_interval=0)
        budget.finish(self.logs, self.task, number, "remote-unknown")
        with self.assertRaisesRegex(budget.BudgetError, "先恢复原请求"):
            budget.reserve(self.logs, {**self.task, "logical_task_id": "S900.apple.v002"}, minimum_interval=0)

    def extension(self, previous=3, used=3, additional=30, evidence="用户追加.md"):
        return {**self.task, "budget_extension": {"previous_maximum": previous,
            "previous_request_count": used, "additional_requests": additional,
            "new_maximum": used + additional, "authorization_evidence": evidence}}

    def exhaust(self):
        for _ in range(3):
            number = budget.reserve(self.logs, self.task, minimum_interval=0)
            budget.finish(self.logs, self.task, number, "downloaded")

    def test_authorized_extension_above_old_ceiling_and_replay(self):
        self.exhaust()
        task = self.extension()
        first = budget.ensure_extension(self.logs, task)
        self.assertEqual(first["maximum"], 33)
        self.assertEqual(len(first["requests"]), 3)
        self.assertEqual(budget.ensure_extension(self.logs, task), first)
        self.assertEqual(budget.reserve(self.logs, task, minimum_interval=0), 4)

    def test_extension_does_not_mint_without_registration(self):
        with self.assertRaisesRegex(budget.BudgetError, "尚未登记"):
            budget.reserve(self.logs, self.extension(), minimum_interval=0)

    def test_client_can_reserve_fourth_attempt_only_after_registered_extension(self):
        self.exhaust()
        task = self.extension(additional=1)
        task.update(prompt=self.logs / "prompt.txt", preflight=self.logs / "preflight.md",
                    output_path=self.logs / "output.png", attempt_state=self.logs / "route.json", ready_stage="ready")
        task["prompt"].write_text("fixture", encoding="utf-8")
        task["preflight"].write_text("GENERATION_ATTEMPTS_COMPLETED: 3\n", encoding="utf-8")
        with mock.patch.object(CLIENT, "RUNTIME_LOG_DIR", self.logs), mock.patch.object(CLIENT, "PROJECT_ROOT", self.logs), mock.patch.object(CLIENT, "MIN_GENERATION_INTERVAL_SECONDS", 0), mock.patch.object(CLIENT, "record_task_stage"):
            with self.assertRaises(CLIENT.ConfigError):
                CLIENT.reserve_generation_attempt(task)
            budget.ensure_extension(self.logs, task)
            state, number = CLIENT.reserve_generation_attempt(task)
            self.assertEqual(number, 4)
            self.assertEqual(state["attempts_completed"], 4)
            self.assertEqual(CLIENT.load_attempt_state(task)["attempts_completed"], 4)
            with self.assertRaisesRegex(CLIENT.ConfigError, "预算已耗尽"):
                CLIENT.reserve_generation_attempt(task)

    def test_extension_wrong_count_or_changed_evidence_is_rejected(self):
        self.exhaust()
        with self.assertRaisesRegex(budget.BudgetError, "实际为 3 次"):
            budget.ensure_extension(self.logs, self.extension(used=2))
        budget.ensure_extension(self.logs, self.extension())
        with self.assertRaisesRegex(budget.BudgetError, "不同授权"):
            budget.ensure_extension(self.logs, self.extension(evidence="另一个授权.md"))

    def test_extension_current_ceiling_and_legacy_base_are_supported(self):
        self.exhaust()
        first = self.extension(additional=3)
        budget.ensure_extension(self.logs, first)
        for _ in range(3):
            number = budget.reserve(self.logs, first, minimum_interval=0)
            budget.finish(self.logs, first, number, "downloaded")
        second = self.extension(previous=6, used=6, additional=2)
        self.assertEqual(budget.ensure_extension(self.logs, second)["maximum"], 8)
        # Historical extensions used the original base, but the latest ledger
        # event and exact request count still have to match.
        third = self.extension(previous=3, used=6, additional=3)
        self.assertEqual(len(budget.ensure_extension(self.logs, third)["extensions"]), 3)

    def test_extension_cannot_release_unresolved_request(self):
        budget.reserve(self.logs, self.task, minimum_interval=0)
        with self.assertRaisesRegex(budget.BudgetError, "未核对请求"):
            budget.ensure_extension(self.logs, self.extension(used=1, additional=4))

    def test_base_limit_and_extension_arithmetic_remain_strict(self):
        for task in ({**self.task, "max_generation_attempts": 4},
                     self.extension(additional=0), self.extension(evidence="")):
            with self.assertRaises(budget.BudgetError):
                budget.limit(task)

    def test_reconcile_closes_remote_unknown_with_explicit_evidence(self):
        number = budget.reserve(self.logs, self.task, minimum_interval=0)
        budget.finish(self.logs, self.task, number, "remote-unknown")
        budget.reconcile(
            self.logs,
            self.task,
            number,
            "request-failed",
            evidence="供应商请求查询确认没有生成结果",
        )
        self.assertEqual(budget.read(self.logs, self.task)["requests"][0]["status"], "request-failed")

    def test_version_only_identity_is_rejected(self):
        with self.assertRaisesRegex(budget.BudgetError, "去除版本号后为空"):
            budget.identity({"logical_task_id": "-v001"})

    def test_same_explicit_budget_id_cannot_bind_two_task_streams(self):
        first = {**self.task, "logical_task_id": "S900.apple.v001", "budget_id": "shared-budget"}
        second = {**self.task, "logical_task_id": "S900.pear.v001", "budget_id": "shared-budget"}
        with budget.execution_lock(self.logs, first):
            pass
        with self.assertRaisesRegex(budget.BudgetError, "已绑定另一个逻辑任务"):
            budget.execution_lock(self.logs, second)

    def test_late_legacy_history_is_imported_once(self):
        first = {**self.task, "logical_task_id": "S900.apple.v001"}
        number = budget.reserve(self.logs, first, minimum_interval=0)
        budget.finish(self.logs, first, number, "downloaded")
        legacy = self.logs / "生成尝试_late.json"
        legacy.write_bytes(workflow.encoded({
            "logical_task_id": "S900.apple.v002",
            "attempts_completed": 2,
            "attempts": [
                {"number": 1, "status": "downloaded"},
                {"number": 2, "status": "request-failed"},
            ],
        }))
        second = {**self.task, "logical_task_id": "S900.apple.v003"}
        with self.assertRaisesRegex(budget.BudgetError, "总预算已耗尽"):
            budget.reserve(self.logs, second, minimum_interval=0)
        self.assertEqual(len(budget.read(self.logs, second)["requests"]), 3)

    def test_missing_legacy_status_is_treated_as_unknown(self):
        (self.logs / "生成尝试_missing-status.json").write_bytes(workflow.encoded({
            "logical_task_id": "S900.apple.v001",
            "attempts_completed": 1,
            "attempts": [{"number": 1}],
        }))
        with self.assertRaisesRegex(budget.BudgetError, "缺少 status"):
            budget.reserve(self.logs, self.task, minimum_interval=0)

    def test_unknown_budget_status_is_not_treated_as_completed(self):
        number = budget.reserve(self.logs, self.task, minimum_interval=0)
        path, _, _ = budget.paths(self.logs, self.task)
        ledger = budget.read(self.logs, self.task)
        ledger["requests"][0]["status"] = "provider-made-up-status"
        path.write_bytes(workflow.encoded(ledger))
        with self.assertRaisesRegex(budget.BudgetError, "未知 status"):
            budget.reserve(self.logs, {**self.task, "logical_task_id": "S900.apple.v002"}, minimum_interval=0)

    def test_budget_request_number_and_maximum_types_are_strict(self):
        number = budget.reserve(self.logs, self.task, minimum_interval=0)
        path, _, _ = budget.paths(self.logs, self.task)
        ledger = budget.read(self.logs, self.task)
        ledger["maximum"] = True
        path.write_bytes(workflow.encoded(ledger))
        with self.assertRaisesRegex(budget.BudgetError, "maximum"):
            budget.read(self.logs, self.task)
        ledger["maximum"] = 3
        ledger["requests"][0]["number"] = True
        path.write_bytes(workflow.encoded(ledger))
        with self.assertRaisesRegex(budget.BudgetError, "序号"):
            budget.read(self.logs, self.task)

    def test_changed_budget_id_cannot_evade_shared_run_lock(self):
        with budget.execution_lock(self.logs, self.task):
            with self.assertRaisesRegex(budget.BudgetError, "身份已冻结"):
                with budget.execution_lock(self.logs, {**self.task, "logical_task_id": "S900.apple.v002", "budget_id": "new-budget"}):
                    self.fail("renaming a budget must not bypass the lock")

    def test_preexisting_ledger_cannot_evade_budget_by_new_id(self):
        legacy_task = {**self.task, "logical_task_id": "S900.legacy.v001"}
        ledger_path, _, _ = budget.paths(self.logs, legacy_task)
        ledger_path.parent.mkdir(parents=True, exist_ok=True)
        ledger_path.write_bytes(workflow.encoded({
                "schema": budget.SCHEMA,
                "budget_id": "S900.legacy",
                "maximum": 3,
                "requests": [
                    {
                        "number": 1,
                        "logical_task_id": "S900.legacy.v001",
                        "generation_identity": "legacy-route",
                        "status": "downloaded",
                    }
                ],
            }))
        renamed = {**legacy_task, "logical_task_id": "S900.legacy.v002", "budget_id": "new-budget"}
        with self.assertRaisesRegex(budget.BudgetError, "已有历史请求"):
            with budget.execution_lock(self.logs, renamed):
                self.fail("a pre-binding ledger must still own the task stream")

    def test_preflight_only_history_is_counted_before_reservation(self):
        previous = {"attempts": [{"number": 1, "status": "imported-from-preflight"}, {"number": 2, "status": "imported-from-preflight"}]}
        number = budget.reserve(self.logs, self.task, minimum_interval=0, prior_route_state=previous)
        self.assertEqual(number, 3)
        budget.finish(self.logs, self.task, number, "downloaded")
        with self.assertRaisesRegex(budget.BudgetError, "总预算已耗尽"):
            budget.reserve(self.logs, self.task, minimum_interval=0)

    def test_delivery_lock_is_shared_across_routes(self):
        with budget.execution_lock(self.logs, self.task):
            with self.assertRaises(states.ExecutionStateError):
                with budget.execution_lock(self.logs, {**self.task, "generation_identity": "other-route"}):
                    self.fail("concurrent model requests must be blocked")

    def test_new_version_cannot_increase_existing_limit(self):
        task = {**self.task, "max_generation_attempts": 1}
        number = budget.reserve(self.logs, task, minimum_interval=0)
        budget.finish(self.logs, task, number, "request-failed")
        with self.assertRaisesRegex(budget.BudgetError, "改变总预算"):
            budget.reserve(self.logs, self.task, minimum_interval=0)

    def test_legacy_route_counts_are_imported(self):
        for index in range(3):
            (self.logs / f"生成尝试_{index}.json").write_bytes(workflow.encoded({"logical_task_id": f"S900.apple.v{index+1:03}", "attempts_completed": 1, "attempts": [{"number": 1, "status": "downloaded"}]}))
        with self.assertRaisesRegex(budget.BudgetError, "总预算已耗尽"):
            budget.reserve(self.logs, self.task, minimum_interval=0)


if __name__ == "__main__":
    unittest.main()
