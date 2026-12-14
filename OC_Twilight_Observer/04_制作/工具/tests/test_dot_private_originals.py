"""Two private originals: real detached Git worktree, synthetic bytes, no GitHub I/O."""
import base64
import hashlib
import importlib.util
import json
import os
from pathlib import Path
from copy import deepcopy
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

TOOL = Path(__file__).resolve().parents[1] / "Dot仓库执行器.py"
sys.path.insert(0, str(TOOL.parent))
spec = importlib.util.spec_from_file_location("dot_executor_under_test", TOOL)
executor = importlib.util.module_from_spec(spec)
if not TOOL.with_name("Dot本轮待办.py").exists():
    dependency = types.ModuleType("Dot本轮待办")
    dependency.attempt_preflight_error = lambda *args, **kwargs: None
    with patch.dict(sys.modules, {dependency.__name__: dependency}):
        spec.loader.exec_module(executor)
else:
    spec.loader.exec_module(executor)


class PrivateOriginalsTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.main = self.root / "repo"
        self.main.mkdir()
        self.work = self.root / "detached"
        self.git("init", "-q")
        source = "OC_Twilight_Observer/02_故事/test/故事.txt"
        self.ledger = (self.main / source).with_name("原生调用事实.jsonl")
        self.ledger.parent.mkdir(parents=True)
        self.order = "reader-test"
        self.required = [{"gate": "batch", "step": "submit", "work_order": self.order}]
        self.items = [
            dict(image_id="TEST-P04", version="v010", work_order=self.order, release_id=10, asset_id=20),
            dict(image_id="TEST-P08", version="v019", work_order=self.order, release_id=11, asset_id=21),
        ]
        self.manifest = {
            "images": [dict(image_id=item["image_id"], story_id="TEST") for item in self.items],
            "stories": [dict(story_id="TEST", source_story=source)],
        }
        self.raw = {20: b"synthetic bytes of original one", 21: b"synthetic second original"}
        self.terminals = {}
        for row in self.items:
            raw = self.raw[row["asset_id"]]
            name = self.destination_name(row)
            self.terminals[row["asset_id"]] = dict(
                target_id=row["image_id"], image_version=row["version"], work_order_id=self.order,
                state="completed", output_git_present=False, output_path_or_error=name, bytes=len(raw),
                sha256=hashlib.sha256(raw).hexdigest(),
                git_blob=self.git("hash-object", "--stdin", data=raw).decode().strip(),
            )
        self.ledger.write_text("\n".join(map(json.dumps, self.terminals.values())), encoding="utf-8")
        self.git("add", ".")
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "fixture")
        self.tip = self.git("rev-parse", "HEAD").decode().strip()
        self.git("worktree", "add", "--detach", str(self.work), self.tip)
        self.addCleanup(self.git, "worktree", "remove", "--force", str(self.work))
        self.mock_repo = "fixtures/private"
        config = patch.dict(os.environ, {"GITHUB_REPOSITORY": self.mock_repo})
        config.start()
        self.addCleanup(config.stop)
        self.responses = patch.object(executor, "github_release_response", side_effect=self.github)
        self.remote = self.responses.start()
        self.addCleanup(self.responses.stop)
        self.draft = True
        self.tag = "dot-private-fixture"

    def git(self, *args, data=None):
        return executor.git(self.main, *args, data=data)

    @staticmethod
    def destination_name(row):
        return f'{row["image_id"]}_{row["version"]}_模型原图.png'

    def github(self, repo, resource, accept):
        self.assertEqual(repo, self.mock_repo)
        if accept == "application/vnd.github+json":
            item = next(row for row in self.items if row["release_id"] == resource)
            return json.dumps({"id": resource, "draft": self.draft, "tag_name": self.tag, "assets": [{
                "id": item["asset_id"], "name": f'{item["image_id"]}_{item["version"]}.png',
                "size": self.terminals[item["asset_id"]]["bytes"], "state": "uploaded",
            }]}).encode()
        self.assertEqual(accept, "application/octet-stream")
        return self.raw[int(resource.split("/")[1])]

    def materialize(self, items=None, required=None):
        return executor.materialize_private_originals(
            self.work, self.tip, self.items if items is None else items, self.manifest,
            self.required if required is None else required, False,
        )

    def test_same_order_two_originals_untracked(self):
        result = self.materialize()
        self.assertEqual([row["image_id"] for row in result], [row["image_id"] for row in self.items])
        for row in self.items:
            path = self.destination_name(row)
            self.assertEqual((self.work / path).read_bytes(), self.raw[row["asset_id"]])
            self.assertEqual(executor.git(self.work, "ls-files", "--", path), b"")
        self.assertEqual(executor.git(self.work, "diff", "--cached", "--name-only"), b"")
        self.assertEqual(self.remote.call_count, 4)

    def test_duplicate_page_and_asset_rejected_before_download(self):
        for extra, message in [({"image_id": "test-p04"}, "图位重复"), ({"asset_id": 20}, "附件重复")]:
            with self.subTest(extra=extra), self.assertRaisesRegex(ValueError, message):
                self.materialize([self.items[0], {**self.items[1], **extra}])
        self.remote.assert_not_called()

    def test_mixed_order_rejected_even_if_both_are_submit_scoped(self):
        order2 = "second"
        scopes = self.required + [{"gate": "batch", "step": "submit", "work_order": order2}]
        with self.assertRaisesRegex(ValueError, "同一工单"):
            self.materialize([self.items[0], {**self.items[1], "work_order": order2}], scopes)
        self.remote.assert_not_called()

    def test_singular_remains_compatible(self):
        executor.check_private_original_operation({"private_original": self.items[0]}, "apply_manifest")
        result = executor.materialize_private_original(
            self.work, self.tip, self.items[0], self.manifest, self.required, False,
        )
        self.assertEqual(result["git_blob"], self.terminals[20]["git_blob"])
        self.assertEqual((self.work / self.destination_name(self.items[0])).read_bytes(), self.raw[20])

    def test_wrong_digest_never_materializes(self):
        self.raw[20] = self.raw[20][:-1] + b"!"
        with self.assertRaisesRegex(ValueError, "SHA-256 或 Git blob"):
            self.materialize()
        self.assertFalse((self.work / self.destination_name(self.items[0])).exists())

    def test_nondraft_rejected_before_binary_download(self):
        self.draft = False
        with self.assertRaisesRegex(ValueError, "私有封账草稿"):
            self.materialize()
        self.assertEqual(self.remote.call_count, 1)

    def test_scope_submit_required_and_length(self):
        with self.assertRaisesRegex(ValueError, "正式封账"):
            self.materialize(required=[{"gate": "batch", "step": "plan", "work_order": self.order}])
        for items in ([], self.items * 2, "not-an-array"):
            with self.subTest(items=items), self.assertRaisesRegex(ValueError, "一至两项"):
                self.materialize(items)
        self.remote.assert_not_called()

    def test_only_apply_manifest_and_mutual_exclusion(self):
        both = {"private_original": self.items[0], "private_originals": self.items}
        with self.assertRaisesRegex(ValueError, "不能并用"):
            executor.check_private_original_operation(both, "apply_manifest")
        for operation in ("gate", "publish", "work_queue", "batch_preflight"):
            with self.subTest(operation=operation), self.assertRaisesRegex(ValueError, "仅供清单封账"):
                executor.check_private_original_operation({"private_originals": self.items}, operation)
        executor.check_private_original_operation({"private_originals": self.items}, "apply_manifest")

    def prepare_batch(self, terminal_overrides=None):
        round_id = "TEST-W23"
        self.required = [{"gate": "batch", "step": "submit"}]
        self.items = [{key: value for key, value in row.items() if key != "work_order"} for row in self.items]
        wave = {"round_id": round_id, "opened_at": "opened", "blocked": {},
                "members": {row["image_id"]: {"batch_id": row["image_id"] + "-B1", "round": 1,
                                              "image_version": "v001"} for row in self.items}}
        workflow = {"cycle_id": "TEST", "rounds": [wave]}
        self.manifest["schedule"] = {"dot": {"batch_workflow": workflow}}
        self.closed = deepcopy(self.manifest)
        self.closed["schedule"]["dot"]["batch_workflow"]["rounds"][-1]["closed_at"] = "closed"
        for asset_id, terminal in self.terminals.items():
            terminal.pop("work_order_id")
            terminal.update(batch_round_id=round_id, review_batch_id=terminal["target_id"] + "-B1",
                            review_round=1, prompt_use="repair")
            terminal.update((terminal_overrides or {}).get(asset_id, {}))
        self.ledger.write_text("\n".join(map(json.dumps, self.terminals.values())), encoding="utf-8")
        self.git("add", ".")
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "batch ledger")
        self.tip = self.git("rev-parse", "HEAD").decode().strip()
        return wave

    def test_batch_materializes_both_frozen_members_without_staging(self):
        expected = self.prepare_batch()
        scope = executor.protect_manifest_history(
            {**self.manifest, "issues": []}, {**self.closed, "issues": []},
        )
        self.assertEqual(scope, self.required)
        wave = executor.private_original_wave(self.manifest, self.closed, "TEST-W23", scope)
        self.assertEqual(wave, expected)
        result = executor.materialize_private_originals(
            self.work, self.tip, self.items, self.manifest, scope, False, wave=wave,
        )
        self.assertEqual([(row["image_id"], row["round_id"]) for row in result],
                         [(row["image_id"], "TEST-W23") for row in self.items])
        self.assertTrue(all("work_order" not in row for row in result))
        self.assertEqual(executor.git(self.work, "diff", "--cached", "--name-only"), b"")
        for item in self.items:
            name = self.destination_name(item)
            self.assertEqual((self.work / name).read_bytes(), self.raw[item["asset_id"]])
            self.assertEqual(executor.git(self.work, "ls-files", "--", name), b"")

    def test_batch_requires_its_real_close_and_unscoped_submit(self):
        self.prepare_batch()
        for candidate, round_id, required in (
            (self.manifest, "TEST-W23", self.required),
            (self.closed, "TEST-W22", self.required),
            (self.closed, "TEST-W23", [{**self.required[0], "work_order": self.order}]),
        ):
            with self.subTest(round_id=round_id, required=required), self.assertRaisesRegex(ValueError, "关闭"):
                executor.private_original_wave(self.manifest, candidate, round_id, required)
        self.remote.assert_not_called()

    def test_batch_rejects_foreign_blocked_and_work_order_entries(self):
        wave = self.prepare_batch()
        wave["blocked"][self.items[1]["image_id"]] = {"reason": "blocked"}
        for extra, message in (
            ({"image_id": "other"}, "未阻塞成员"), ({}, "未阻塞成员"),
            ({"work_order": "other"}, "字段不合规"),
        ):
            with self.subTest(extra=extra), self.assertRaisesRegex(ValueError, message):
                executor.materialize_private_originals(
                    self.work, self.tip, [self.items[0], {**self.items[1], **extra}],
                    self.manifest, self.required, False, wave=wave,
                )
        self.remote.assert_not_called()

    def test_batch_rejects_terminal_bound_to_another_round(self):
        wave = self.prepare_batch({21: {"batch_round_id": "TEST-W22"}})
        with self.assertRaisesRegex(ValueError, "全批轮次修后终态"):
            executor.materialize_private_originals(
                self.work, self.tip, self.items, self.manifest, self.required, False, wave=wave,
            )
        self.assertFalse((self.work / self.destination_name(self.items[1])).exists())
        self.assertEqual(executor.git(self.work, "diff", "--cached", "--name-only"), b"")

    def test_batch_scope_requires_array(self):
        with self.assertRaisesRegex(ValueError, "须提供 private_originals"):
            executor.check_private_original_operation(
                {"round_id": "TEST-W23", "private_original": self.items[0]}, "apply_manifest",
            )
        executor.check_private_original_operation(
            {"round_id": "TEST-W23", "private_originals": self.items}, "apply_manifest",
        )

    def run_edit_preflight(self, *, wrong_input=None, wrong_role=None, other_terminal=False,
                           duplicate_path=False, wrong_attachment=False, cache=False, local=False):
        item = self.items[0]
        iid, version = item["image_id"], item["version"]
        rid, source_round = "TEST-R19", "TEST-R18"
        filename = self.destination_name(item)
        terminal = self.terminals[item["asset_id"]]
        if cache:
            filename = f"{iid}_{version}.png"
            terminal["output_path_or_error"] = filename
        terminal.update(batch_round_id="TEST-R17" if other_terminal else source_round, review_batch_id="B1",
                        review_round=2, prompt_use="repair", tool_receipt=executor.AREA + "/日志/terminal.json")
        self.ledger.write_text("\n".join(map(json.dumps, self.terminals.values())), encoding="utf-8")
        identity = {k: terminal[k] for k in ("bytes", "sha256", "git_blob")}
        image = self.manifest["images"][0]
        image.update(review_batch={"work_order_id": self.order},
                     work_order_candidate={**identity, "version": version, "path": filename, "release_eligible": False})
        member = {"batch_id": "B1", "round": 3, "image_version": version, "image_sha256": identity["sha256"]}
        prior_member = {**member, "round": 2, "image_version": "v009"}
        rounds = [{"round_id": source_round, "members": {iid: prior_member}, "closed_at": "closed"},
                  {"round_id": rid, "members": {iid: member}}]
        self.manifest["schedule"] = {"dot": {"batch_workflow": {
            "incremental_work_orders": [{"work_order_id": self.order, "image_ids": [iid], "rounds": rounds}],
        }}}
        manifest = self.main / executor.MANIFEST
        manifest.parent.mkdir(parents=True)
        manifest.write_text(json.dumps(self.manifest), encoding="utf-8")
        def write_log(path, data):
            file = self.main / path
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(json.dumps(data), encoding="utf-8")
        write_log(terminal["tool_receipt"], {"result": terminal})
        (self.main / "tracked.png").write_bytes(b"tracked reference bytes")
        tracked = self.git("hash-object", "tracked.png").decode().strip()
        ordered = [{"index": 1, "role": "identity", "path": "tracked.png", "git_blob": tracked},
                   {"index": 2, "role": wrong_role or "edit-target", "path": filename, **identity}]
        if duplicate_path:
            ordered.append({**ordered[-1], "role": "continuity", "index": 3})
        evidence = executor.AREA + "/日志/independent.json"
        request_path = executor.AREA + "/日志/draft.json"
        write_log(request_path, {
            "target_id": iid, "budget_id": iid, "work_order_id": self.order, "batch_round_id": rid,
            "review_batch_id": "B1", "review_round": 3, "review_evidence": evidence,
            "dependencies_repairing": [], "ordered_references": ordered, "attempt": 11,
            "prompt_use": "repair", "route": "MODEL_FULL_PAGE", "image_version": "v011",
            "prompt_sha256": "0" * 64,
            "prompt_change": {"input_version": version, "input_sha256": identity["sha256"], **(wrong_input or {})},
        })
        self.git("add", ".")
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "preflight fixture")
        tip = self.git("rev-parse", "HEAD").decode().strip()
        source = self.ledger.relative_to(self.main).as_posix()
        row = {**member, "image_id": iid, "action": "prepare_batch_preflight", "review_evidence": evidence,
               "ledger": {"inflight": [], "used": 10, "limit": 20, "source": source}}

        def read_queue(work, order, round_id, receipt):
            self.assertEqual((order, round_id), (self.order, rid))
            receipt["checks"].append({"result": {}})
            return {"ok": True, "send_authorized": False, "work_order": order, "round_id": round_id,
                    "stage": "repair", "pages": [row]}

        def checks(work, tip, base, checks, results, local):
            if checks[0]["gate"] == "prompt-plan":
                self.assertEqual((work / filename).read_bytes(), self.raw[item["asset_id"]])
            results.append({"result": {"ok": True}})

        spec = {"work_order": self.order, "round_id": rid, "pages": [{
            "image": iid, "request": request_path,
            "private_edit_target": {k: item[k] for k in ("version", "release_id", "asset_id")},
        }]}
        if wrong_attachment:
            self.raw[item["asset_id"]] = b"x" * identity["bytes"]
        if cache:
            spec["pages"][0]["private_edit_target"] = {"version": version, "git_blob": identity["git_blob"]}
            (self.root / filename).write_bytes(self.raw[item["asset_id"]])
        receipt = {"checks": []}
        with executor.checkout(self.main, tip) as work, patch.dict(os.environ, OC_DOT_REPAIR_CACHE=str(self.root)):
            with patch.object(executor, "read_work_queue", side_effect=read_queue), \
                    patch.object(executor, "run_checks", side_effect=checks) as run:
                executor.batch_preflight(work, tip, spec, receipt, local)
                if cache and receipt["status"] == "passed":
                    from Dot复核批量预检 import verify_private_target
                    plan = json.loads((work / request_path).read_bytes())
                    page = receipt["pages"][0]
                    args = (plan, spec["pages"][0]["private_edit_target"], ordered[-1])
                    verify_private_target(work, tip, spec, page, *args)
                    bad = {**page, "private_edit_target": {**page["private_edit_target"], "bytes": 1}}
                    with self.assertRaisesRegex(ValueError, "上一轮终态"):
                        verify_private_target(work, tip, spec, bad, *args)
            self.assertEqual(executor.git(work, "ls-files", "--", filename), b"")
            calls = [call.args[3][0]["gate"] for call in run.call_args_list]
        return receipt["pages"][0], calls

    def test_local_preflight_verified_short_name_and_recheck(self):
        page, calls = self.run_edit_preflight(cache=True, local=True)
        self.assertEqual(page["status"], "passed", page)
        self.assertEqual(calls, ["batch", "prompt-plan"])
        self.remote.assert_not_called()

    def test_remote_preflight_rejects_cache_descriptor(self):
        page, calls = self.run_edit_preflight(cache=True)
        self.assertIn("字段不合规", page["error"])
        self.assertEqual(calls, ["batch"])
        self.remote.assert_not_called()

    def test_local_cache_requires_original_content(self):
        page, calls = self.run_edit_preflight(cache=True, local=True, wrong_attachment=True)
        self.assertIn("SHA-256", page["error"])
        self.assertEqual(calls, ["batch"])
        self.remote.assert_not_called()

    def test_preflight_accepts_only_the_true_closed_round_edit_target(self):
        page, calls = self.run_edit_preflight()
        self.assertEqual(page["status"], "passed", page)
        self.assertEqual(page["private_edit_target"]["source_round_id"], "TEST-R18")
        self.assertEqual(page["private_edit_target"]["reference_index"], 2)
        self.assertEqual(calls, ["batch", "prompt-plan"])

    def test_preflight_rejects_same_path_in_wrong_role(self):
        page, calls = self.run_edit_preflight(wrong_role="continuity")
        self.assertIn("唯一的 edit-target", page["error"])
        self.assertEqual(calls, ["batch"])
        self.remote.assert_not_called()

    def test_preflight_still_requires_tracked_non_edit_references(self):
        page, calls = self.run_edit_preflight(duplicate_path=True)
        self.assertIn("第 3 张拟用参考与生产提交不符", page["error"])
        self.assertEqual(calls, ["batch"])
        self.remote.assert_not_called()

    def test_preflight_requires_prompt_change_version(self):
        page, calls = self.run_edit_preflight(wrong_input={"input_version": "v009"})
        self.assertIn("冻结输入和拟发返修", page["error"])
        self.assertEqual(calls, ["batch"])
        self.remote.assert_not_called()

    def test_preflight_requires_prompt_change_digest(self):
        page, calls = self.run_edit_preflight(wrong_input={"input_sha256": "0" * 64})
        self.assertIn("冻结输入和拟发返修", page["error"])
        self.assertEqual(calls, ["batch"])
        self.remote.assert_not_called()

    def test_preflight_rejects_other_round_terminal_for_current_frozen_image(self):
        page, calls = self.run_edit_preflight(other_terminal=True)
        self.assertIn("上一已封账轮唯一", page["error"])
        self.assertEqual(calls, ["batch"])
        self.remote.assert_not_called()

    def test_preflight_rejects_wrong_private_bytes(self):
        page, calls = self.run_edit_preflight(wrong_attachment=True)
        self.assertIn("SHA-256 或 Git blob", page["error"])
        self.assertEqual(calls, ["batch"])

    def stage_request(self, *, raw=None, mismatch_receipt=False, original=None, **fields):
        iid, version = self.items[0]["image_id"], self.items[0]["version"]
        if raw is None:
            raw = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAAAAAA6fptVAAAACklEQVR4nGNgAAAAAgABSK+kcQAAAABJRU5ErkJggg==")
        self.raw[20] = raw
        terminal = self.terminals[20]
        terminal.update(executor.composite.digest(raw), tool="OpenAI built-in imagegen",
                        tool_receipt=executor.AREA + "/日志/completed.json")
        self.ledger.write_text(json.dumps(terminal) + "\n", encoding="utf-8")
        for path, content in ((executor.MANIFEST, self.manifest),
                              (terminal["tool_receipt"], {"result": {} if mismatch_receipt else terminal})):
            file = self.main / path
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(json.dumps(content), encoding="utf-8")
        name = executor.QUEUE + "/stage.json"
        file = self.main / name
        file.parent.mkdir(parents=True)
        spec = dict(schema_version=1, job_id="stage", base_commit=self.tip, checks=[],
                    operation="stage_private_original",
                    original={"image_id": iid, "version": version, "source_blob": terminal["git_blob"], **(original or {})})
        file.write_text(json.dumps({**spec, **fields}), encoding="utf-8")
        self.git("add", ".")
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "stage")
        tip = self.git("rev-parse", "HEAD").decode().strip()
        self.tag = "dot-private-" + terminal["git_blob"]
        self.mock_repo = executor.STAGING_REPO
        env = patch.dict(os.environ, {"GITHUB_REPOSITORY": self.mock_repo})
        env.start()
        self.addCleanup(env.stop)
        self.staged_release = {"id": 10, "tag_name": self.tag, "draft": True, "assets": []}
        self.staged_asset = {"id": 20, "name": f"{iid}_{version}.png", "size": len(raw), "state": "uploaded"}
        return lambda: executor.job(self.main, tip, "stage", name, False)

    def test_stage_request_verifies_uploaded_asset_and_reuses_after_source_expires(self):
        job = self.stage_request()
        release = self.staged_release
        with patch.object(executor, "staging_api", side_effect=[
                b"true", b"", self.raw[20], json.dumps(release), json.dumps(self.staged_asset)]) as api:
            receipt = job()
        self.assertEqual(receipt["status"], "passed", receipt)
        self.assertIsNone(receipt["production_commit"])
        self.assertEqual(receipt["private_original"], {
            "image_id": "TEST-P04", "version": "v010", "release_id": 10, "asset_id": 20,
            **executor.composite.digest(self.raw[20]),
        })
        self.assertIn("--paginate", api.call_args_list[1].args)
        self.assertIn("Accept: application/vnd.github.raw+json", api.call_args_list[2].args)
        self.assertEqual(json.loads(api.call_args_list[3].kwargs["data"]),
                         {"draft": True, "tag_name": self.tag, "target_commitish": receipt["checked_commit"]})
        post = api.call_args_list[4]
        self.assertEqual(post.args[0], "https://uploads.github.com/repos/tcblame/oc-curated/releases/10/assets?name=TEST-P04_v010.png")
        self.assertIn(f"Content-Length: {len(self.raw[20])}", post.args)
        self.assertEqual(post.kwargs["data"], self.raw[20])
        release["assets"] = [self.staged_asset]
        with patch.object(executor, "staging_api", side_effect=[b"true", b"10", json.dumps(release)]) as api:
            retry = job()
        self.assertEqual(retry["private_original"], receipt["private_original"])
        self.assertEqual(api.call_count, 3)
        self.assertEqual(self.git("ls-files", "*.png"), b"")

    def test_stage_receipt_remains_valid_when_production_advances_during_upload(self):
        self.stage_request()
        tip = executor.oid(self.main, "HEAD")
        heads = [(tip, None), (tip, None), ("f" * 40, None)]
        with patch.object(executor, "tips", side_effect=heads), patch.object(executor, "save") as save, \
                patch.object(executor, "staging_api", side_effect=[
                    b"true", b"", self.raw[20], json.dumps(self.staged_release), json.dumps(self.staged_asset)]):
            executor.process(self.main)
        receipt = save.call_args.args[-1]
        self.assertEqual(receipt["status"], "passed", receipt)
        self.assertEqual(receipt["checked_commit"], tip)
        self.assertEqual(receipt["production_head_at_check_end"], "f" * 40)
        self.assertIsNone(receipt["production_commit"])

    def test_stage_recovers_empty_starter_in_existing_draft(self):
        job = self.stage_request()
        self.staged_release["assets"] = [{**self.staged_asset, "id": 19, "state": "starter", "size": 0}]
        with patch.object(executor, "staging_api", side_effect=[
                b"true", b"10", json.dumps(self.staged_release), self.raw[20], b"", json.dumps(self.staged_asset)]) as api:
            receipt = job()
        self.assertEqual(receipt["status"], "passed", receipt)
        self.assertEqual(api.call_args_list[4].args, ("repos/tcblame/oc-curated/releases/assets/19", "--method", "DELETE"))

    def test_stage_rejects_nondraft_or_corrupt_existing_asset(self):
        job = self.stage_request()
        self.staged_release.update(draft=False, assets=[self.staged_asset])
        with patch.object(executor, "staging_api", side_effect=[b"true", b"10", json.dumps(self.staged_release)]):
            self.assertIn("草稿", job()["error"])
        self.remote.assert_not_called()
        self.staged_release["draft"] = True
        self.raw[20] = b"?" * len(self.raw[20])
        with patch.object(executor, "staging_api", side_effect=[b"true", b"10", json.dumps(self.staged_release)]):
            self.assertIn("SHA-256", job()["error"])

    def test_stage_requires_private_repo_and_valid_raw_png(self):
        job = self.stage_request(raw=b"this is a non-image")
        with patch.object(executor, "staging_api", side_effect=[b"false"]):
            self.assertIn("授权", job()["error"])
        with patch.object(executor, "staging_api", side_effect=[b"true", b"", self.raw[20]]):
            self.assertIn("PNG", job()["error"])
        with patch.dict(os.environ, {"GITHUB_REPOSITORY": "somewhere/else"}), patch.object(executor, "staging_api") as api:
            self.assertIn("授权", job()["error"])
            api.assert_not_called()

    def test_stage_rejects_another_blob_before_network(self):
        job = self.stage_request(original={"source_blob": "e" * 40})
        with patch.object(executor, "staging_api") as api:
            self.assertIn("源 blob", job()["error"])
            api.assert_not_called()

    def test_stage_rejects_unbound_terminal_before_network(self):
        job = self.stage_request(mismatch_receipt=True)
        with patch.object(executor, "staging_api") as api:
            self.assertIn("凭据与调用账本不符", job()["error"])
            api.assert_not_called()

    def test_stage_rejects_unrelated_operation_fields(self):
        job = self.stage_request(patch={"path": "any"})
        with patch.object(executor, "staging_api") as api:
            self.assertIn("字段不合规", job()["error"])
            api.assert_not_called()
