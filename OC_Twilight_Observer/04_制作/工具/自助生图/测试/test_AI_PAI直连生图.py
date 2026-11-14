from __future__ import annotations

import base64
import copy
import hashlib
import importlib.util
import io
import json
import os
import socket
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from PIL import Image


SCRIPT_PATH = Path(__file__).resolve().parents[1] / "AI-PAI直连生图.py"
SPEC = importlib.util.spec_from_file_location("aipai_direct_image", SCRIPT_PATH)
assert SPEC is not None and SPEC.loader is not None
CLIENT = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = CLIENT
SPEC.loader.exec_module(CLIENT)

import 视觉执行状态 as EXECUTION_STATE


def make_jpeg() -> bytes:
    buffer = io.BytesIO()
    width = height = 512
    pixels = bytes((index * 37 + index // 17) % 256 for index in range(width * height * 3))
    Image.frombytes("RGB", (width, height), pixels).save(buffer, format="JPEG", quality=95)
    return buffer.getvalue()


class FlakyImageHandler(BaseHTTPRequestHandler):
    payload = make_jpeg()
    seen: list[dict[str, str | None]] = []
    path_calls: dict[str, int] = {}

    def log_message(self, _format: str, *args: object) -> None:
        return

    def do_GET(self) -> None:
        count = self.path_calls.get(self.path, 0) + 1
        self.path_calls[self.path] = count
        self.seen.append(
            {
                "path": self.path,
                "authorization": self.headers.get("Authorization"),
                "range": self.headers.get("Range"),
            }
        )
        if self.path == "/images/redirect.jpg":
            self.send_response(302)
            self.send_header("Location", "/images/range.jpg")
            self.end_headers()
            return
        if self.path == "/images/corrupt.jpg":
            body = b"not-a-real-jpeg"
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path not in {
            "/images/range.jpg",
            "/images/ignore-range.jpg",
            "/provider/object/result.jpg",
        }:
            self.send_response(404)
            self.end_headers()
            return

        range_header = self.headers.get("Range")
        if count == 1:
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(self.payload)))
            self.end_headers()
            cutoff = max(256, len(self.payload) // 3)
            self.wfile.write(self.payload[:cutoff])
            self.wfile.flush()
            try:
                self.connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            self.connection.close()
            return

        if self.path == "/images/range.jpg" and range_header:
            start = int(range_header.removeprefix("bytes=").removesuffix("-"))
            body = self.payload[start:]
            self.send_response(206)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Content-Range", f"bytes {start}-{len(self.payload) - 1}/{len(self.payload)}")
            self.end_headers()
            self.wfile.write(body)
            return

        self.send_response(200)
        self.send_header("Content-Type", "image/jpeg")
        self.send_header("Content-Length", str(len(self.payload)))
        self.end_headers()
        self.wfile.write(self.payload)


class ServerCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), FlakyImageHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)

    def setUp(self) -> None:
        FlakyImageHandler.seen.clear()
        FlakyImageHandler.path_calls.clear()

    def url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.server.server_port}{path}"

    def download(
        self,
        path: str,
        output: Path,
        attempts: int = 3,
        observed_host: str = "127.0.0.1",
    ):
        return CLIENT.reliable_download(
            self.url(path),
            output,
            allowed_host=observed_host,
            allowed_port=self.server.server_port,
            require_https=False,
            max_attempts=attempts,
            connect_timeout=2,
            read_timeout=2,
        )

    def test_incomplete_response_resumes_with_range_without_authorization(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "result.jpg"
            metadata, attempts = self.download("/images/range.jpg", output)
            self.assertEqual(output.read_bytes(), FlakyImageHandler.payload)
            self.assertEqual(metadata.format, "JPEG")
            self.assertEqual(len(attempts), 2)
            self.assertIsNotNone(FlakyImageHandler.seen[1]["range"])
            self.assertTrue(all(item["authorization"] is None for item in FlakyImageHandler.seen))

    def test_provider_host_and_path_are_not_allowlisted(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "result.jpg"
            metadata, attempts = self.download(
                "/provider/object/result.jpg",
                output,
                attempts=2,
                observed_host="legacy.example.invalid",
            )
            self.assertEqual(output.read_bytes(), FlakyImageHandler.payload)
            self.assertEqual(metadata.format, "JPEG")
            self.assertEqual(len(attempts), 2)
            self.assertEqual(FlakyImageHandler.seen[-1]["path"], "/provider/object/result.jpg")

    def test_jpeg_response_uses_real_extension_for_placeholder_output(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            output = root / "placeholder.png"
            task_path = root / "task.json"
            task_path.write_text(json.dumps({"output": str(output)}) + "\n", encoding="utf-8")
            task = {"task_path": task_path}
            metadata, _attempts = CLIENT.reliable_download(
                self.url("/provider/object/result.jpg"),
                output,
                task=task,
                allowed_host="legacy.example.invalid",
                allowed_port=self.server.server_port,
                require_https=False,
                max_attempts=2,
                connect_timeout=2,
                read_timeout=2,
            )
            actual = root / "placeholder.jpg"
            self.assertEqual(metadata.format, "JPEG")
            self.assertTrue(actual.is_file())
            self.assertFalse(output.exists())
            self.assertEqual(task["output_path"], actual)

    def test_server_ignoring_range_restarts_full_file(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "result.jpg"
            metadata, attempts = self.download("/images/ignore-range.jpg", output)
            self.assertEqual(output.read_bytes(), FlakyImageHandler.payload)
            self.assertEqual(metadata.width, 512)
            self.assertEqual(len(attempts), 2)
            self.assertFalse(attempts[1]["range_honored"])

    def test_redirect_is_rejected_and_not_followed(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "result.jpg"
            with self.assertRaises(CLIENT.DownloadFailure):
                self.download("/images/redirect.jpg", output, attempts=1)
            self.assertFalse(output.exists())
            self.assertEqual([item["path"] for item in FlakyImageHandler.seen], ["/images/redirect.jpg"])

    def test_corrupt_complete_body_is_not_promoted(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "result.jpg"
            with self.assertRaises(CLIENT.DownloadFailure):
                self.download("/images/corrupt.jpg", output, attempts=2)
            self.assertFalse(output.exists())
            self.assertFalse(output.with_suffix(".jpg.part").exists())


class PreflightTests(unittest.TestCase):
    def test_record_only_provider_allows_aspect_ratio_drift(self) -> None:
        self.assertFalse(
            CLIENT.requested_size_requires_square(
                {"size": "1024x1024", "provider_id": "ai-pai-build-42"}
            )
        )

    def test_provider_url_validation_ignores_observed_host_and_path(self) -> None:
        self.assertEqual(CLIENT.download_url_path_prefix("disk.aipais.de"), "/")
        self.assertEqual(CLIENT.download_url_path_prefix("DISK.AIPAIS.DE."), "/")
        self.assertEqual(CLIENT.download_url_path_prefix("free-api.yccc.me"), "/images/")

        accepted = "https://disk.aipais.de/2026%2F08%2F29%2Fresult.jpg"
        self.assertEqual(
            CLIENT.validate_url(
                accepted,
                allowed_host="disk.aipais.de",
                required_path_prefix=CLIENT.download_url_path_prefix("disk.aipais.de"),
            ),
            accepted,
        )
        arbitrary = "https://cdn.example.invalid/assets/generated/opaque-token"
        self.assertEqual(
            CLIENT.validate_url(
                arbitrary,
                allowed_host="disk.aipais.de",
                required_path_prefix="/images/",
            ),
            arbitrary,
        )

    def test_provider_url_validation_keeps_transport_safety_checks(self) -> None:
        invalid_urls = (
            "http://cdn.example.invalid/image.jpg",
            "https://user:secret@cdn.example.invalid/image.jpg",
            "https://cdn.example.invalid/image.jpg#fragment",
            "https://cdn.example.invalid:8443/image.jpg",
        )
        for invalid in invalid_urls:
            with self.subTest(invalid=invalid):
                with self.assertRaises(CLIENT.TransferError):
                    CLIENT.validate_url(invalid, allowed_host="legacy.example.invalid")

    def test_conflicting_duplicate_gate_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            preflight = Path(temporary) / "preflight.md"
            preflight.write_text(
                "MODEL_CALL_ALLOWED: YES\nMODEL_CALL_ALLOWED: NO\n",
                encoding="utf-8",
            )
            with self.assertRaises(CLIENT.ConfigError):
                CLIENT.unique_preflight_field(preflight, "MODEL_CALL_ALLOWED")

    def test_update_changes_all_duplicate_gate_lines(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            preflight = Path(temporary) / "preflight.md"
            preflight.write_text(
                "MODEL_CALL_ALLOWED: YES\ntext\nMODEL_CALL_ALLOWED: YES\n",
                encoding="utf-8",
            )
            CLIENT.update_preflight(preflight, {"MODEL_CALL_ALLOWED": "NO"})
            text = preflight.read_text(encoding="utf-8")
            self.assertEqual(text.count("MODEL_CALL_ALLOWED: NO"), 2)
            self.assertNotIn("MODEL_CALL_ALLOWED: YES", text)

    def _read_budget(self) -> dict[str, object]:
        source_sha256 = "A" * 64
        return {
            "source_sha256": source_sha256,
            "full_image_reads": [
                {
                    "read_id": "full-001",
                    "source_sha256": source_sha256,
                    "check_ids": ["CHK-001"],
                    "coordinates": None,
                }
            ],
            "grid_crops": [],
            "micro_crops": [],
        }

    def test_image_read_budget_accepts_one_full_read(self) -> None:
        review = {
            "original_image": {"sha256": "A" * 64},
            "image_read_budget": self._read_budget(),
        }
        CLIENT.validate_image_read_budget(review, {"CHK-001"})

    def test_image_read_budget_rejects_repeat_full_read_and_excess_crops(self) -> None:
        review = {
            "original_image": {"sha256": "A" * 64},
            "image_read_budget": self._read_budget(),
        }
        budget = review["image_read_budget"]
        assert isinstance(budget, dict)
        full = budget["full_image_reads"]
        assert isinstance(full, list)
        full.append(copy.deepcopy(full[0]))
        with self.assertRaisesRegex(CLIENT.ConfigError, "只允许记录一次完整图"):
            CLIENT.validate_image_read_budget(review, {"CHK-001"})

        budget["full_image_reads"] = [budget["full_image_reads"][0]]
        grid = []
        for index in range(5):
            grid.append(
                {
                    "read_id": f"grid-{index}",
                    "source_sha256": "A" * 64,
                    "check_ids": ["CHK-001"],
                    "coordinates": {"x": index, "y": 0, "width": 10, "height": 10},
                }
            )
        budget["grid_crops"] = grid
        with self.assertRaisesRegex(CLIENT.ConfigError, "超过上限 4"):
            CLIENT.validate_image_read_budget(review, {"CHK-001"})

        budget["grid_crops"] = []
        budget["micro_crops"] = [
            {
                "read_id": f"micro-{index}",
                "source_sha256": "A" * 64,
                "check_ids": ["CHK-001"],
                "coordinates": {"x": index, "y": 0, "width": 2, "height": 2},
            }
            for index in range(4)
        ]
        with self.assertRaisesRegex(CLIENT.ConfigError, "超过上限 3"):
            CLIENT.validate_image_read_budget(review, {"CHK-001"})

    def test_image_read_budget_requires_source_binding_and_full_image_coordinates(self) -> None:
        review = {
            "original_image": {"sha256": "A" * 64},
            "image_read_budget": self._read_budget(),
        }
        budget = review["image_read_budget"]
        assert isinstance(budget, dict)
        full = budget["full_image_reads"]
        assert isinstance(full, list) and isinstance(full[0], dict)
        full[0]["coordinates"] = {"x": 0, "y": 0, "width": 10, "height": 10}
        with self.assertRaisesRegex(CLIENT.ConfigError, "完整图查看的 coordinates 必须为 null"):
            CLIENT.validate_image_read_budget(review, {"CHK-001"})

        full[0]["coordinates"] = None
        budget["source_sha256"] = "B" * 64
        with self.assertRaisesRegex(CLIENT.ConfigError, "必须绑定模型原图 SHA-256"):
            CLIENT.validate_image_read_budget(review, {"CHK-001"})

    def test_image_read_budget_deduplicates_source_coordinates_and_check(self) -> None:
        review = {
            "original_image": {"sha256": "A" * 64},
            "image_read_budget": self._read_budget(),
        }
        budget = review["image_read_budget"]
        assert isinstance(budget, dict)
        budget["grid_crops"] = [
            {
                "read_id": "grid-001",
                "source_sha256": "A" * 64,
                "check_ids": ["CHK-001"],
                "coordinates": {"x": 1, "y": 2, "width": 10, "height": 10},
            },
            {
                "read_id": "grid-002",
                "source_sha256": "A" * 64,
                "check_ids": ["CHK-001"],
                "coordinates": {"x": 1, "y": 2, "width": 10, "height": 10},
            },
        ]
        with self.assertRaisesRegex(CLIENT.ConfigError, "读图记录重复"):
            CLIENT.validate_image_read_budget(review, {"CHK-001"})

    def test_registered_image_handle_binds_file_metadata_and_read_count(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "model-original.bin"
            path.write_bytes(b"fixture")
            source_sha256 = CLIENT.sha256_file(path)
            handle = CLIENT.build_image_handle(
                path,
                purpose="model-original-pixel-review",
                reader="fresh-context-review",
                read_count=1,
                dimensions=(32, 32),
                sha256=source_sha256,
            )
            review = {
                "original_image": {"sha256": source_sha256},
                "image_read_budget": {
                    **self._read_budget(),
                    "source_sha256": source_sha256,
                    "full_image_reads": [{
                        "read_id": "full-001",
                        "source_sha256": source_sha256,
                        "check_ids": ["CHK-001"],
                        "coordinates": None,
                    }],
                    "image_handle": handle,
                },
            }
            CLIENT.validate_image_read_budget(review, {"CHK-001"})
            path.write_bytes(b"changed")
            with self.assertRaisesRegex(CLIENT.ConfigError, "image_handle 无效"):
                CLIENT.validate_image_read_budget(review, {"CHK-001"})

    def test_historical_v1_review_remains_read_compatible(self) -> None:
        review = {
            "schema": "twilight.fresh-context-visual-review/v1",
            "fresh_context": True,
            "prompt_visible": False,
            "original_image": {
                "path": "03_资产/物件/示例/源图/历史原图.png",
                "sha256": "A" * 64,
                "role": "model-original",
            },
            "approved_function_card": {
                "path": "03_资产/物件/示例/审核/历史功能卡.json",
                "sha256": "B" * 64,
                "role": "approved-function-card",
            },
            "results": [
                {
                    "check_id": "CHK-001",
                    "result": "pass",
                    "visible_evidence": "历史审核中的可见像素证据。",
                }
            ],
            "verdict": "passed",
        }
        CLIENT.validate_json_schema(
            review,
            CLIENT.FRESH_CONTEXT_REVIEW_SCHEMA_PATH,
            "FreshContextReview",
        )
        with mock.patch.object(CLIENT, "validate_artifact_record"):
            self.assertEqual(
                CLIENT.validate_fresh_context_review(review, {"CHK-001"}),
                "passed",
            )

    def test_overall_usable_review_passes_with_soft_failure(self) -> None:
        review = {
            "schema": "twilight.fresh-context-visual-review/v2",
            "fresh_context": True,
            "prompt_visible": False,
            "quality_bar": "overall-usable",
            "original_image": {"path": "fixture.png", "sha256": "A" * 64, "role": "model-original"},
            "approved_function_card": {"path": "fixture.json", "sha256": "B" * 64, "role": "approved-function-card"},
            "results": [
                {"check_id": "CHK-CORE", "result": "pass", "visible_evidence": "主体整体可理解。"},
                {"check_id": "CHK-DETAIL", "result": "fail", "visible_evidence": "局部线条略有差异。"},
            ],
            "image_read_budget": {
                "source_sha256": "A" * 64,
                "full_image_reads": [{
                    "read_id": "full-001",
                    "source_sha256": "A" * 64,
                    "check_ids": ["CHK-CORE", "CHK-DETAIL"],
                    "coordinates": None,
                }],
                "grid_crops": [],
                "micro_crops": [],
            },
            "verdict": "passed",
        }
        with mock.patch.object(CLIENT, "validate_artifact_record"):
            self.assertEqual(
                CLIENT.validate_fresh_context_review(
                    review,
                    {"CHK-CORE", "CHK-DETAIL"},
                    {"CHK-CORE"},
                ),
                "passed",
            )

    def test_hard_failure_blocks_even_when_soft_checks_are_present(self) -> None:
        review = {
            "schema": "twilight.fresh-context-visual-review/v1",
            "fresh_context": True,
            "prompt_visible": False,
            "original_image": {"path": "fixture.png", "sha256": "A" * 64, "role": "model-original"},
            "approved_function_card": {"path": "fixture.json", "sha256": "B" * 64, "role": "approved-function-card"},
            "results": [
                {"check_id": "CHK-CORE", "result": "fail", "visible_evidence": "核心结构错误。"},
                {"check_id": "CHK-DETAIL", "result": "fail", "visible_evidence": "局部线条略有差异。"},
            ],
            "verdict": "blocked",
        }
        with mock.patch.object(CLIENT, "validate_artifact_record"):
            self.assertEqual(
                CLIENT.validate_fresh_context_review(
                    review,
                    {"CHK-CORE", "CHK-DETAIL"},
                    {"CHK-CORE"},
                ),
                "blocked",
            )


class FakeResponse:
    def __init__(
        self,
        status_code: int,
        *,
        payload: object = None,
        text: str = "",
        content: bytes = b"",
        content_type: str = "application/json",
        headers: dict[str, str] | None = None,
    ) -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = text
        self.content = content
        self.headers = {"Content-Type": content_type}
        if headers:
            self.headers.update(headers)

    def json(self) -> object:
        if self._payload is None:
            raise ValueError("not json")
        return self._payload


class GenerationApiErrorTests(unittest.TestCase):
    def test_runtime_accepts_the_current_posix_project_interpreter(self) -> None:
        candidates = CLIENT.existing_project_python_candidates()
        self.assertTrue(candidates)
        self.assertIn(Path(sys.executable).resolve(), candidates)
        runtime = CLIENT.validate_runtime()
        self.assertEqual(runtime["python"], str(Path(sys.executable).resolve()))

    def test_provider_contract_is_explicit_and_rejects_unknown_provider(self) -> None:
        capabilities = CLIENT.provider_capabilities("ai-pai-build-42")
        self.assertEqual(capabilities.model, "gpt-image-2.5")
        self.assertEqual(capabilities.generate_endpoint, "/images/generations")
        self.assertEqual(capabilities.edit_endpoint, "/images/edits")
        self.assertEqual(capabilities.max_reference_images, 1)
        self.assertIsNone(capabilities.documented_max_reference_images)
        self.assertEqual(capabilities.observed_request_accepted_max_reference_images, 1)
        self.assertEqual(capabilities.stable_production_max_reference_images, 1)
        self.assertEqual(capabilities.multi_reference_probe_attempts, 2)
        self.assertEqual(capabilities.multi_reference_probe_successes, 0)
        self.assertEqual(capabilities.reference_production_adoption, "single-reference-only")
        self.assertEqual(capabilities.edit_max_reference_images, 10)
        self.assertEqual(capabilities.edit_observed_request_accepted_max_reference_images, 10)
        self.assertEqual(capabilities.edit_stable_production_max_reference_images, 0)
        self.assertEqual(capabilities.edit_reference_field, "images")
        self.assertEqual(capabilities.edit_reference_encoding, "multipart")
        self.assertEqual(capabilities.edit_max_image_bytes, 20 * 1024 * 1024)
        self.assertEqual(capabilities.response_mode, "single-url")
        self.assertFalse(capabilities.supports_idempotency_key)
        self.assertFalse(capabilities.supports_async)
        self.assertFalse(capabilities.supports_mask)
        self.assertFalse(capabilities.supports_result_lookup)
        self.assertEqual(capabilities.actual_size_source, "downloaded-image-metadata")
        self.assertTrue(capabilities.record_path.endswith("ProviderCapabilities.ai-pai-build-42.json"))
        with self.assertRaises(CLIENT.ConfigError):
            CLIENT.provider_capabilities("unregistered-provider")

    def test_aipai_accepts_current_default_model_and_historical_baseline(self) -> None:
        self.assertEqual(CLIENT.DEFAULT_MODEL, "gpt-image-2.5-sunburst")
        api_key = "fixture-api-key"
        common_task = {
            "base_url_env": "AI_PAI_BASE_URL",
            "api_key_env": "AI_PAI_API_KEY",
            "api_host": "ai.yccc.me",
            "api_key_sha256": hashlib.sha256(api_key.encode("utf-8")).hexdigest(),
            "provider_id": "ai-pai-build-42",
        }
        dotenv = {
            "AI_PAI_BASE_URL": "https://ai.yccc.me/v1",
            "AI_PAI_API_KEY": api_key,
        }
        for model in ("gpt-image-2.5", CLIENT.DEFAULT_MODEL):
            with self.subTest(model=model):
                task = {**common_task, "model": model}
                config = CLIENT.validate_local_api_config(task, dotenv)
                self.assertEqual(config.provider_id, "ai-pai-build-42")

        rejected_task = {**common_task, "model": "gpt-image-2.5-flare"}
        with self.assertRaisesRegex(CLIENT.ConfigError, "允许"):
            CLIENT.validate_local_api_config(rejected_task, dotenv)

    def test_image2_4k_provider_is_manual_generate_only(self) -> None:
        capabilities = CLIENT.provider_capabilities("image2-4k-xingapi")
        self.assertEqual(capabilities.model, "gpt-image-2")
        self.assertEqual(capabilities.generate_endpoint, "/images/generations")
        self.assertEqual(capabilities.supported_modes, ("generate",))
        self.assertTrue(capabilities.manual_only)
        self.assertEqual(capabilities.request_fixed_fields, (("size_tier", "4k"),))

    def test_boft_2k_and_4k_channels_are_explicit_generate_only(self) -> None:
        for provider_id, resolution in (("boft-2k", "2K"), ("boft-4k", "4K")):
            capabilities = CLIENT.provider_capabilities(provider_id)
            self.assertEqual(capabilities.model, "gpt-image-2")
            self.assertEqual(capabilities.generate_endpoint, "/images/generations")
            self.assertEqual(capabilities.supported_modes, ("generate",))
            self.assertTrue(capabilities.manual_only)
            self.assertEqual(capabilities.request_fixed_fields, (("resolution", resolution),))
            self.assertEqual(capabilities.generate_quality_values, ("low", "medium", "high"))
            self.assertIsNone(capabilities.balance_endpoint)

    def test_boft_channel_payload_keeps_the_documented_resolution(self) -> None:
        snapshot = CLIENT.RequestSnapshot(
            prompt_text="test prompt",
            prompt_sha256=hashlib.sha256(b"test prompt").hexdigest().upper(),
            reference_bytes=(),
            reference_sha256=(),
        )
        for provider_id, resolution in (("boft-2k", "2K"), ("boft-4k", "4K")):
            payload = CLIENT.build_generation_payload(
                {
                    "model": "gpt-image-2",
                    "size": "16:9",
                    "references": [],
                    "quality": "medium",
                },
                snapshot,
                CLIENT.provider_capabilities(provider_id),
            )
            self.assertEqual(payload["resolution"], resolution)
            self.assertEqual(payload["quality"], "medium")

    def test_boft_channel_omits_resolution_for_explicit_pixel_size(self) -> None:
        snapshot = CLIENT.RequestSnapshot(
            prompt_text="test prompt",
            prompt_sha256=hashlib.sha256(b"test prompt").hexdigest().upper(),
            reference_bytes=(),
            reference_sha256=(),
        )
        payload = CLIENT.build_generation_payload(
            {"model": "gpt-image-2", "size": "2048x2048", "references": []},
            snapshot,
            CLIENT.provider_capabilities("boft-4k"),
        )
        self.assertNotIn("resolution", payload)

    def test_image2_4k_payload_always_declares_four_k_tier(self) -> None:
        snapshot = CLIENT.RequestSnapshot(
            prompt_text="test prompt",
            prompt_sha256=hashlib.sha256(b"test prompt").hexdigest().upper(),
            reference_bytes=(),
            reference_sha256=(),
        )
        payload = CLIENT.build_generation_payload(
            {"model": "gpt-image-2", "size": "1024x1024", "references": []},
            snapshot,
            CLIENT.provider_capabilities("image2-4k-xingapi"),
        )
        self.assertEqual(payload["size_tier"], "4k")
        self.assertEqual(set(payload), {"model", "prompt", "n", "size", "response_format", "size_tier"})

    def test_image2_4k_api_base_url_is_the_registered_host(self) -> None:
        self.assertEqual(
            CLIENT.validate_api_base_url("https://xingapi.top/v1", "xingapi.top"),
            "https://xingapi.top/v1",
        )
        with self.assertRaises(CLIENT.ConfigError):
            CLIENT.validate_api_base_url("https://other.example/v1", "xingapi.top")

    def test_image2_4k_rejects_edit_mode_before_request(self) -> None:
        with self.assertRaisesRegex(CLIENT.ConfigError, "不支持 edit 模式"):
            CLIENT.image_endpoint(
                {"provider_id": "image2-4k-xingapi", "mode": "edit"}
            )

    def test_default_mode_keeps_generation_endpoint(self) -> None:
        self.assertEqual(CLIENT.image_endpoint({}), "/images/generations")

    def test_edit_mode_uses_edits_endpoint(self) -> None:
        self.assertEqual(CLIENT.image_endpoint({"mode": "edit"}), "/images/edits")
        self.assertEqual(CLIENT.image_operation_label({"mode": "edit"}), "编辑")

    def test_unknown_mode_is_rejected(self) -> None:
        with self.assertRaises(CLIENT.ConfigError):
            CLIENT.image_endpoint({"mode": "variation"})

    def test_server_base64_error_is_visible_and_non_retryable_even_on_http_500(self) -> None:
        response = FakeResponse(
            500,
            payload={"error": {"message": "图片 base64 数据不正确", "type": "invalid_request_error"}},
        )
        with self.assertRaises(CLIENT.NonRetryableTransferError) as caught:
            CLIENT.raise_generation_response_error(response)
        rendered = str(caught.exception)
        self.assertIn("HTTP 500", rendered)
        self.assertIn("图片 base64 数据不正确", rendered)

    def test_error_fields_are_structured_and_request_id_is_redacted(self) -> None:
        response = FakeResponse(
            400,
            payload={"error": {"message": "bad input", "type": "invalid_request_error", "code": "bad_image", "param": "image"}},
            headers={"x-request-id": "req_123"},
        )
        self.assertEqual(
            CLIENT.safe_api_error_fields(response),
            {"message": "bad input", "type": "invalid_request_error", "code": "bad_image", "param": "image"},
        )
        self.assertEqual(CLIENT.safe_response_request_id(response), "req_123")

    def test_plain_http_500_remains_retryable(self) -> None:
        response = FakeResponse(500, payload={"error": {"message": "temporary upstream failure"}})
        with self.assertRaises(CLIENT.TransferError) as caught:
            CLIENT.raise_generation_response_error(response)
        self.assertNotIsInstance(caught.exception, CLIENT.NonRetryableTransferError)

    def test_error_extractor_does_not_echo_data_uri(self) -> None:
        response = FakeResponse(500, text="data:image/png;base64," + "A" * 500)
        self.assertIsNone(CLIENT.safe_api_error_detail(response))

    def test_reference_data_uri_round_trips_strict_base64(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            image_path = Path(temporary) / "reference.png"
            Image.new("RGB", (8, 8), (30, 60, 90)).save(image_path, format="PNG")
            data_uri = CLIENT.make_reference_data_uri(image_path)
            prefix, encoded = data_uri.split(",", 1)
            self.assertEqual(prefix, "data:image/png;base64")
            self.assertEqual(base64.b64decode(encoded, validate=True), image_path.read_bytes())

    def test_provider_payload_is_minimal_and_keeps_single_reference_contract(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            image_path = Path(temporary) / "reference.png"
            Image.new("RGB", (8, 8), (30, 60, 90)).save(image_path, format="PNG")
            reference_bytes = image_path.read_bytes()
            snapshot = CLIENT.RequestSnapshot(
                prompt_text="test prompt",
                prompt_sha256=hashlib.sha256(b"test prompt").hexdigest().upper(),
                reference_bytes=(reference_bytes,),
                reference_sha256=(hashlib.sha256(reference_bytes).hexdigest().upper(),),
            )
            task = {"model": "gpt-image-2", "size": "1024x1024", "references": [image_path]}
            payload = CLIENT.build_generation_payload(
                task,
                snapshot,
                CLIENT.provider_capabilities("ai-pai-build-42"),
            )
            self.assertEqual(
                set(payload),
                {"model", "prompt", "n", "size", "response_format", "referenceImages"},
            )
            self.assertEqual(len(payload["referenceImages"]), 1)
            self.assertEqual(payload["response_format"], "url")

    def test_generation_payload_forwards_requested_size_tier(self) -> None:
        snapshot = CLIENT.RequestSnapshot(
            prompt_text="high detail test prompt",
            prompt_sha256=hashlib.sha256(b"high detail test prompt").hexdigest().upper(),
            reference_bytes=(),
            reference_sha256=(),
        )
        payload = CLIENT.build_generation_payload(
            {"model": "gpt-image-2.5", "size": "1536x1024", "size_tier": "2k", "references": []},
            snapshot,
            CLIENT.provider_capabilities("ai-pai-build-42"),
        )
        self.assertEqual(payload["size_tier"], "2k")

    def test_edit_request_uses_repeated_multipart_files_without_base64(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            first = root / "first.png"
            second = root / "second.png"
            Image.new("RGB", (8, 8), (30, 60, 90)).save(first, format="PNG")
            Image.new("RGB", (8, 8), (90, 60, 30)).save(second, format="PNG")
            first_bytes = first.read_bytes()
            second_bytes = second.read_bytes()
            snapshot = CLIENT.RequestSnapshot(
                prompt_text="compose the two inputs",
                prompt_sha256=hashlib.sha256(b"compose the two inputs").hexdigest().upper(),
                reference_bytes=(first_bytes, second_bytes),
                reference_sha256=(
                    hashlib.sha256(first_bytes).hexdigest().upper(),
                    hashlib.sha256(second_bytes).hexdigest().upper(),
                ),
            )
            form, files = CLIENT.build_edit_multipart_request(
                {"model": "gpt-image-2", "size": "1024x1024", "references": [first, second]},
                snapshot,
                CLIENT.provider_capabilities("ai-pai-build-42"),
            )
            self.assertEqual(form["response_format"], "url")
            self.assertEqual([field for field, _ in files], ["images", "images"])
            self.assertEqual(files[0][1][1], first_bytes)
            self.assertEqual(files[1][1][1], second_bytes)
            self.assertNotIn("base64", repr(files).lower())

    def test_client_request_id_is_stable_for_the_same_route(self) -> None:
        task = {
            "logical_task_id": "fixture.task.v001",
            "generation_identity": "route-001",
            "prompt": Path(__file__),
            "references": [],
        }
        first = CLIENT.generation_client_request_id(task)
        second = CLIENT.generation_client_request_id(task)
        self.assertEqual(first, second)
        self.assertTrue(first.startswith("twilight-"))

    def test_failure_audit_records_body_presence_without_raw_body(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            temporary_path = Path(temporary)
            prompt = temporary_path / "prompt.txt"
            prompt.write_text("test", encoding="utf-8")
            reference = temporary_path / "reference.png"
            Image.new("RGB", (8, 8), (10, 20, 30)).save(reference, format="PNG")
            task = {
                "task_path": CLIENT.PROJECT_ROOT / "audit-test-task.json",
                "manifest": temporary_path / "audit-test_下载恢复.json",
                "model": "gpt-image-2",
                "prompt": prompt,
                "references": [reference],
            }
            raw = b'{"error":{"message":"image invalid"}}'
            response = FakeResponse(
                500,
                payload={"error": {"message": "image invalid"}},
                content=raw,
            )
            CLIENT.append_generation_response_audit(
                task,
                response,
                outcome="http-error",
                detail="image invalid",
                retryable=False,
            )
            audit_path = temporary_path / "audit-test_请求审计.jsonl"
            entry = json.loads(audit_path.read_text(encoding="utf-8"))
            self.assertTrue(entry["http_response_received"])
            self.assertEqual(entry["response_body_byte_count"], len(raw))
            self.assertEqual(entry["safe_error_detail"], "image invalid")
            self.assertIsNone(entry["error_type"])
            self.assertIsNone(entry["error_code"])
            self.assertIsNone(entry["error_param"])
            self.assertFalse(entry["raw_response_body_persisted"])
            self.assertNotIn(raw.decode("utf-8"), audit_path.read_text(encoding="utf-8"))

    def test_no_response_audit_is_persisted(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            temporary_path = Path(temporary)
            prompt = temporary_path / "prompt.txt"
            prompt.write_text("test", encoding="utf-8")
            reference = temporary_path / "reference.png"
            Image.new("RGB", (8, 8), (10, 20, 30)).save(reference, format="PNG")
            task = {
                "task_path": CLIENT.PROJECT_ROOT / "audit-no-response-task.json",
                "manifest": temporary_path / "audit-no-response_下载恢复.json",
                "model": "gpt-image-2",
                "prompt": prompt,
                "references": [reference],
            }
            CLIENT.append_generation_exception_audit(
                task,
                CLIENT.requests.Timeout("read timed out"),
                retryable=True,
            )
            audit_path = temporary_path / "audit-no-response_请求审计.jsonl"
            entry = json.loads(audit_path.read_text(encoding="utf-8"))
            self.assertFalse(entry["http_response_received"])
            self.assertIsNone(entry["status_code"])
            self.assertEqual(entry["error_type"], "Timeout")
            self.assertEqual(entry["safe_error_detail"], "read timed out")
            self.assertTrue(entry["client_request_id"].startswith("twilight-"))
            self.assertEqual(entry["remote_observation"], "unknown")
            self.assertTrue(entry["retryable"])

    def test_success_response_audit_is_persisted(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            temporary_path = Path(temporary)
            prompt = temporary_path / "prompt.txt"
            prompt.write_text("test", encoding="utf-8")
            prompt_sha256 = CLIENT.sha256_file(prompt)
            task = {
                "task_path": CLIENT.PROJECT_ROOT / "audit-success-task.json",
                "manifest": temporary_path / "audit-success_下载恢复.json",
                "mode": "generate",
                "model": "gpt-image-2",
                "size": "1024x1024",
                "prompt": prompt,
                "references": [],
                "prompt_sha256": prompt_sha256,
                "reference_sha256": [],
                "prompt_package": {
                    "image_prompt": "test",
                    "image_prompt_sha256": prompt_sha256,
                },
                "download_host": "free-api.yccc.me",
            }
            response = FakeResponse(
                200,
                payload={"data": [{"url": "https://free-api.yccc.me/images/result.jpg", "revised_prompt": "rewritten prompt"}]},
                content=b'{"data":[{"url":"https://free-api.yccc.me/images/result.jpg","revised_prompt":"rewritten prompt"}]}',
                headers={"x-request-id": "req_success"},
            )
            session = mock.Mock()
            session.post.return_value = response
            with mock.patch.object(CLIENT.requests, "Session", return_value=session):
                snapshot = CLIENT.capture_request_snapshot(task)
                result_url = CLIENT.request_generation(
                    task,
                    CLIENT.ApiConfig("https://ai.yccc.me/v1", "test-key"),
                    snapshot,
                )
            self.assertEqual(result_url, "https://free-api.yccc.me/images/result.jpg")
            audit_path = temporary_path / "audit-success_请求审计.jsonl"
            entry = json.loads(audit_path.read_text(encoding="utf-8"))
            self.assertTrue(entry["http_response_received"])
            self.assertEqual(entry["status_code"], 200)
            self.assertEqual(entry["outcome"], "result-url-received")
            self.assertEqual(entry["request_id"], "req_success")
            self.assertTrue(entry["client_request_id"].startswith("twilight-"))
            self.assertFalse(entry["base64_used"])
            self.assertTrue(entry["revised_prompt_available"])
            self.assertEqual(
                entry["revised_prompt_sha256"],
                hashlib.sha256(b"rewritten prompt").hexdigest().upper(),
            )
            self.assertEqual(entry["remote_observation"], "result-url-received")
            self.assertFalse(entry["retryable"])

    def test_request_audit_base64_flag_matches_concrete_request_body(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            prompt = root / "prompt.txt"
            prompt.write_text("test", encoding="utf-8")
            reference = root / "reference.png"
            Image.new("RGB", (8, 8), (10, 20, 30)).save(reference, format="PNG")
            reference_bytes = reference.read_bytes()
            snapshot_without_reference = CLIENT.RequestSnapshot(
                prompt_text="test",
                prompt_sha256=CLIENT.sha256_file(prompt),
                reference_bytes=(),
                reference_sha256=(),
            )
            snapshot_with_reference = CLIENT.RequestSnapshot(
                prompt_text="test",
                prompt_sha256=CLIENT.sha256_file(prompt),
                reference_bytes=(reference_bytes,),
                reference_sha256=(CLIENT.sha256_bytes(reference_bytes),),
            )
            cases = (
                ("generate-no-reference", "generate", [], snapshot_without_reference, False),
                ("generate-reference", "generate", [reference], snapshot_with_reference, True),
                ("edit-reference", "edit", [reference], snapshot_with_reference, False),
            )
            response = FakeResponse(
                200,
                payload={"data": [{"url": "https://free-api.yccc.me/images/result.jpg"}]},
                content=b"{}",
            )
            for name, mode, references, snapshot, expected in cases:
                task = {
                    "task_path": CLIENT.PROJECT_ROOT / f"{name}-task.json",
                    "manifest": root / f"{name}_下载恢复.json",
                    "mode": mode,
                    "model": "gpt-image-2",
                    "size": "1024x1024",
                    "prompt": prompt,
                    "references": references,
                }
                CLIENT.append_generation_response_audit(
                    task,
                    response,
                    outcome="result-url-received",
                    detail=None,
                    retryable=False,
                    snapshot=snapshot,
                )
                audit_path = root / f"{name}_请求审计.jsonl"
                entry = json.loads(audit_path.read_text(encoding="utf-8"))
                self.assertEqual(entry["base64_used"], expected, name)

    def test_dated_request_response_log_is_date_partitioned_and_redacted(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            prompt = root / "prompt.txt"
            prompt.write_text("private prompt text", encoding="utf-8")
            task = {
                "task_path": CLIENT.PROJECT_ROOT / "dated-task.json",
                "logical_task_id": "S005-AB-probe-a-full.v002",
                "prompt_version": "v002",
                "provider_id": "ai-pai-build-42",
                "model": "gpt-image-2",
                "request_response_log_dir": root,
            }
            with mock.patch.object(CLIENT, "PROJECT_ROOT", root):
                CLIENT.append_dated_request_response_log(
                    task,
                    event="generation-response",
                    client_request_id="twilight-test-id",
                    request={"parameters": {"prompt_sha256": "A" * 64}},
                    response={"status_code": 200, "body_byte_count": 123},
                    result_url="https://disk.aipais.de/opaque/result-token",
                    outcome="result-url-received",
                    recorded_at="2026-08-31T12:34:56+08:00",
                )
            path = root / "请求响应" / "2026-08-31" / "S005-AB-probe-a-full.v002_请求响应.jsonl"
            self.assertTrue(path.is_file())
            entry = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(entry["result_url"], "https://disk.aipais.de/opaque/result-token")
            self.assertNotIn("private prompt text", path.read_text(encoding="utf-8"))
            self.assertNotIn("Authorization", path.read_text(encoding="utf-8"))


def write_json(path: Path, value: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="")


def write_jsonl(path: Path, values: list[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    rendered = "".join(
        json.dumps(value, ensure_ascii=False, separators=(",", ":")) + "\n"
        for value in values
    )
    path.write_text(rendered, encoding="utf-8", newline="")


class VisualGateFixture:
    def __init__(
        self,
        root: Path,
        name: str,
        *,
        with_hit: bool = True,
        output_root: Path | None = None,
        with_archive_output: bool = False,
    ) -> None:
        self.root = root / name
        self.root.mkdir(parents=True, exist_ok=True)
        self.prompt = self.root / "模型提示词_v001.txt"
        self.prompt_text = "Generate the approved geometry exactly.\n"
        self.prompt.write_text(self.prompt_text, encoding="utf-8", newline="")
        self.old_prompt = self.root / "旧提示词_v000.txt"
        self.old_prompt.write_text("Old prompt-only plan.\n", encoding="utf-8", newline="")
        artifact_root = output_root / name if output_root is not None else self.root
        artifact_root.mkdir(parents=True, exist_ok=True)
        self.reference = artifact_root / "批准结构参考_v001.png"
        Image.new("RGB", (32, 32), (30, 80, 140)).save(self.reference, format="PNG")
        self.function_card = self.root / "批准功能卡_v001.json"
        write_json(
            self.function_card,
            {"schema": "twilight.approved-function-card/v1", "requirements": ["FUNC-001"]},
        )
        self.output = artifact_root / "模型源图_v001.png"
        self.output.parent.mkdir(parents=True, exist_ok=True)
        self.preflight = self.root / "生成预检_v001.md"
        self.receipt_path = self.root / "KB检索回执_v001.json"
        self.package_path = self.root / "PromptPackage_v001.json"
        self.memory_path = self.root / "MemoryApplication_v001.json"
        self.task_path = self.root / "AI-PAI任务_v001.json"
        self.manifest = self.root / "运行日志" / "任务_v001_下载恢复.json"
        self.entry_id = "kb.hit:fixture-001"
        self.record_rev = "A" * 64
        self.retrieval_id = f"retrieval:{name}"
        self.anchors = ["PROP-FIXTURE-001", "geometry-gate"]
        self.api_key = "fixture-secret-key"

        self.receipt: dict[str, object] = {
            "schema": "personal-kb.retrieval-receipt/v1",
            "retrieval_id": self.retrieval_id,
            "query": "OC Twilight fixture PROP-FIXTURE-001 geometry-gate",
            "repo": "oc",
            "branch": "no-git",
            "scope_anchors": self.anchors,
            "hits": (
                [
                    {
                        "entry_id": self.entry_id,
                        "record_rev": self.record_rev,
                        "freshness_state": "fresh",
                    }
                ]
                if with_hit
                else []
            ),
            "created_at": CLIENT.utc_now(),
        }
        write_json(self.receipt_path, self.receipt)
        write_jsonl(CLIENT.CANONICAL_RETRIEVAL_RECEIPTS_PATH, [self.receipt])
        if with_hit:
            write_jsonl(
                CLIENT.PERSONAL_KB_REPOS_ROOT / "oc" / "no-git" / "kb.jsonl",
                [
                    {
                        "id": self.entry_id,
                        "repo": "oc",
                        "branch": "no-git",
                        "record_rev": self.record_rev,
                    }
                ],
            )

        prompt_artifact = {
            "path": CLIENT.relative_project_path(self.prompt),
            "sha256": CLIENT.sha256_file(self.prompt),
            "role": "prompt",
        }
        reference_artifact = {
            "path": CLIENT.relative_project_path(self.reference),
            "sha256": CLIENT.sha256_file(self.reference),
            "role": "geometry-guide",
        }
        self.carrier = {
            "type": "geometry",
            "artifacts": [prompt_artifact, reference_artifact],
        }
        self.carrier["fingerprint"] = CLIENT.carrier_fingerprint(self.carrier)
        self.package: dict[str, object] = {
            "schema": "twilight.visual-prompt-package/v1",
            "task_id": "PROP-FIXTURE-001.geometry",
            "prompt_version": "v001",
            "scope_fingerprint": CLIENT.scope_fingerprint(self.anchors),
            "scope_anchors": self.anchors,
            "approved_function_card": {
                "path": CLIENT.relative_project_path(self.function_card),
                "sha256": CLIENT.sha256_file(self.function_card),
            },
            "reference_roles": [
                {
                    "image_id": "Image 1",
                    "path": CLIENT.relative_project_path(self.reference),
                    "sha256": CLIENT.sha256_file(self.reference),
                    "role": "geometry-guide",
                    "approved": True,
                    "prohibited_inheritance": [],
                }
            ],
            "design_spec": {"deliverable": "one approved geometry image"},
            "image_prompt": self.prompt_text,
            "image_prompt_sha256": CLIENT.sha256_file(self.prompt),
            "high_risk_boundaries": ["Keep the approved topology."],
            "execution_carrier": "geometry",
            "carrier_artifacts": copy.deepcopy(self.carrier["artifacts"]),
            "binary_checks": [
                {
                    "id": "CHK-001",
                    "question": "原图是否保持批准结构与唯一连接关系？",
                    "pass_condition": "批准结构、连接起点、中段和终点均清晰且唯一。",
                    "function_requirement_ids": ["FUNC-001"],
                    "evidence_source": "model-original-pixels",
                    "severity": "hard",
                }
            ],
            "uncertainties": [],
        }
        write_json(self.package_path, self.package)

        applications: list[dict[str, object]] = []
        if with_hit:
            application_carrier = copy.deepcopy(self.carrier)
            application_carrier["change_summary"] = "改为当前模型可见的批准结构载体。"
            applications.append(
                {
                    "entry_id": self.entry_id,
                    "adoption": "used-fix",
                    "hit_status": "ready",
                    "reason": "当前功能卡确认该历史错误仍适用于本轮结构生成。",
                    "current_evidence": [
                        {
                            "path": CLIENT.relative_project_path(self.function_card),
                            "sha256": CLIENT.sha256_file(self.function_card),
                            "role": "current-approved-function-card",
                            "verified_claim": "当前批准功能卡要求唯一且连续的结构连接关系。",
                        }
                    ],
                    "application_carrier": application_carrier,
                    "before_artifact": {
                        "path": CLIENT.relative_project_path(self.old_prompt),
                        "sha256": CLIENT.sha256_file(self.old_prompt),
                        "role": "prompt-only-plan",
                    },
                    "after_artifact": copy.deepcopy(reference_artifact),
                    "binary_check_ids": ["CHK-001"],
                }
            )
        current_carrier = copy.deepcopy(self.carrier)
        self.memory: dict[str, object] = {
            "schema": "twilight.visual-memory-application/v1",
            "task_id": "PROP-FIXTURE-001.geometry",
            "prompt_version": "v001",
            "retrieval_receipt": {
                "path": CLIENT.relative_project_path(self.receipt_path),
                "sha256": CLIENT.sha256_file(self.receipt_path),
                "retrieval_id": self.retrieval_id,
            },
            "current_scope": {
                "anchors": self.anchors,
                "fingerprint": CLIENT.scope_fingerprint(self.anchors),
                "verified_at": CLIENT.utc_now(),
            },
            "applications": applications,
            "pre_generation_assertions": [],
            "route_gate": {
                "failure_family": "fixture-geometry",
                "consecutive_failures": 0,
                "previous_version": None,
                "current_version": "v001",
                "prompt_only_allowed": True,
                "previous_carrier": None,
                "current_carrier": current_carrier,
                "carrier_changed": True,
            },
        }
        write_json(self.memory_path, self.memory)

        self.preflight.write_text(
            "\n".join(
                [
                    "EXECUTION_STATE: READY",
                    "MODEL_CALL_ALLOWED: YES",
                    f"RETRIEVAL_ID: {self.retrieval_id}",
                    f"PREFLIGHT_PATH: {CLIENT.relative_project_path(self.preflight)}",
                    f"PREFLIGHT_OUTPUT_PATH: {CLIENT.relative_project_path(self.output)}",
                    "MAX_GENERATION_ATTEMPTS: 3",
                    "GENERATION_ATTEMPTS_COMPLETED: 0",
                    "LAST_COMPLETED_STAGE: ready-for-fixture-v001",
                    "",
                ]
            ),
            encoding="utf-8",
            newline="",
        )
        self.task: dict[str, object] = {
            "schema": CLIENT.TASK_SCHEMA,
            "logical_task_id": "PROP-FIXTURE-001.geometry",
            "prompt_version": "v001",
            "mode": "generate",
            "prompt_file": CLIENT.relative_project_path(self.prompt),
            "prompt_sha256": CLIENT.sha256_file(self.prompt),
            "preflight_file": CLIENT.relative_project_path(self.preflight),
            "output": CLIENT.relative_project_path(self.output),
            "recovery_manifest": CLIENT.relative_project_path(self.manifest),
            "reference_images": [CLIENT.relative_project_path(self.reference)],
            "reference_sha256": [CLIENT.sha256_file(self.reference)],
            "retrieval_id": self.retrieval_id,
            "kb_repo": "oc",
            "kb_branch": "no-git",
            "current_scope_anchors": self.anchors,
            "retrieval_max_age_hours": 48,
            "retrieval_receipt_file": CLIENT.relative_project_path(self.receipt_path),
            "retrieval_receipt_sha256": CLIENT.sha256_file(self.receipt_path),
            "approved_function_card_file": CLIENT.relative_project_path(self.function_card),
            "approved_function_card_sha256": CLIENT.sha256_file(self.function_card),
            "prompt_package_file": CLIENT.relative_project_path(self.package_path),
            "prompt_package_sha256": CLIENT.sha256_file(self.package_path),
            "memory_application_file": CLIENT.relative_project_path(self.memory_path),
            "memory_application_sha256": CLIENT.sha256_file(self.memory_path),
            "base_url_env": "AI_PAI_BASE_URL",
            "api_key_env": "AI_PAI_API_KEY",
            "api_host": "ai.yccc.me",
            "api_key_sha256": hashlib.sha256(self.api_key.encode("utf-8")).hexdigest(),
            "download_host": "free-api.yccc.me",
            "model": "gpt-image-2.5",
            "size": "1024x1024",
            "download_attempts": 2,
            "max_generation_attempts": 3,
            "ready_stage": "ready-for-fixture-v001",
            "active_stage": "fixture-request-active",
            "request_failed_stage": "fixture-request-failed",
            "url_received_stage": "fixture-url-received",
            "download_failed_stage": "fixture-download-incomplete",
            "downloaded_stage": "fixture-downloaded",
        }
        if with_archive_output:
            self.archive_output = self.root / "图片" / "AI同意" / "模型源图_v001.png"
            self.task["archive_output"] = CLIENT.relative_project_path(self.archive_output)
        self.save_task()
        self.execution_state_task = CLIENT.load_task(self.task_path)
        self.execution_state_path = EXECUTION_STATE.initialize_task_state(
            CLIENT.PROJECT_ROOT,
            self.execution_state_task,
            reason="fixture canonical execution state",
            actor="test-fixture",
        )
        EXECUTION_STATE.transition_task_state(
            CLIENT.PROJECT_ROOT,
            self.execution_state_task,
            "READY",
            reason=str(self.task["ready_stage"]),
            authorization_status="confirmed",
            authorization_evidence="fixture user approval",
        )

    @property
    def dotenv(self) -> dict[str, str]:
        return {
            "AI_PAI_BASE_URL": "https://ai.yccc.me/v1",
            "AI_PAI_API_KEY": self.api_key,
        }

    def save_task(self) -> None:
        write_json(self.task_path, self.task)

    def save_package(self) -> None:
        write_json(self.package_path, self.package)
        self.task["prompt_package_sha256"] = CLIENT.sha256_file(self.package_path)
        self.save_task()

    def save_memory(self) -> None:
        write_json(self.memory_path, self.memory)
        self.task["memory_application_sha256"] = CLIENT.sha256_file(self.memory_path)
        self.save_task()

    def save_receipt(self, *, canonical: bool) -> None:
        write_json(self.receipt_path, self.receipt)
        if canonical:
            write_jsonl(CLIENT.CANONICAL_RETRIEVAL_RECEIPTS_PATH, [self.receipt])
        receipt_link = self.memory["retrieval_receipt"]
        assert isinstance(receipt_link, dict)
        receipt_link["sha256"] = CLIENT.sha256_file(self.receipt_path)
        write_json(self.memory_path, self.memory)
        self.task["retrieval_receipt_sha256"] = CLIENT.sha256_file(self.receipt_path)
        self.task["memory_application_sha256"] = CLIENT.sha256_file(self.memory_path)
        self.save_task()


class VisualMemoryGateTests(unittest.TestCase):
    ASSET_ROOT = CLIENT.PROJECT_ROOT / "03_资产" / "物件" / "角色固定" / "未央" / "PROP-WY-BAG-001_未央单肩校园书包"
    AUDIT = ASSET_ROOT / "审核" / "结构提示词与KB根因审计_v072.md"
    BOARD = CLIENT.PROJECT_ROOT / "临时文件" / "参考板" / "PROP-WY-BAG-001_开合结构拆解三源参考板_v057.png"

    def test_protocol_templates_match_real_json_schemas(self) -> None:
        cases = (
            ("PromptPackage模板.json", CLIENT.PROMPT_PACKAGE_SCHEMA_PATH),
            ("MemoryApplication模板.json", CLIENT.MEMORY_APPLICATION_SCHEMA_PATH),
            ("KB检索回执模板.json", CLIENT.RETRIEVAL_RECEIPT_SCHEMA_PATH),
            ("FreshContextReview模板.json", CLIENT.FRESH_CONTEXT_REVIEW_SCHEMA_PATH),
        )
        for filename, schema in cases:
            with self.subTest(filename=filename):
                value = CLIENT.load_json(CLIENT.PROJECT_ROOT / "04_制作" / "模板" / filename)
                CLIENT.validate_json_schema(value, schema, filename)

    def test_v065_replay_blocks_detached_flap_literal_without_network(self) -> None:
        prompt = (self.ASSET_ROOT / "提示词" / "樱雾折页轻巧款开合结构拆解设定提示词_v065.txt").read_text(
            encoding="utf-8"
        )
        assertions = [
            {
                "id": "REPLAY-V065-DETACHED-FLAP",
                "target": "image_prompt",
                "rule": "forbid-literal",
                "value": "one detached curved decorative flap",
                "case_sensitive": False,
                "source_entry_id": "5c849080",
            }
        ]
        with self.assertRaisesRegex(CLIENT.ConfigError, "detached curved decorative flap"):
            CLIENT.validate_pre_generation_assertions(prompt, assertions, {"5c849080"})

    def test_v072_replay_blocks_real_exterior_wall_hole_without_network(self) -> None:
        prompt = (self.ASSET_ROOT / "提示词" / "樱雾折页轻巧款开合结构拆解设定提示词_v072.txt").read_text(
            encoding="utf-8"
        )
        assertions = [
            {
                "id": "REPLAY-V072-REAL-WALL-HOLE",
                "target": "image_prompt",
                "rule": "forbid-literal",
                "value": "Cut one REAL rectangular HOLE through upper-center pink front wall",
                "case_sensitive": False,
                "source_entry_id": "766bef6a",
            }
        ]
        with self.assertRaisesRegex(CLIENT.ConfigError, "REAL rectangular HOLE"):
            CLIENT.validate_pre_generation_assertions(prompt, assertions, {"766bef6a"})

    def test_same_carrier_after_two_failures_blocks_version_increment(self) -> None:
        artifact = {
            "path": CLIENT.relative_project_path(self.BOARD),
            "sha256": CLIENT.sha256_file(self.BOARD),
            "role": "approved-reference",
        }
        carrier = {"type": "reference", "artifacts": [artifact]}
        carrier["fingerprint"] = CLIENT.carrier_fingerprint(carrier)
        route = {
            "failure_family": "multi-panel-topology",
            "consecutive_failures": 2,
            "previous_version": "v065",
            "current_version": "v066",
            "prompt_only_allowed": False,
            "previous_carrier": dict(carrier),
            "current_carrier": dict(carrier),
            "carrier_changed": False,
        }
        with self.assertRaisesRegex(CLIENT.ConfigError, "执行载体未变化"):
            CLIENT.validate_route_progression(route)

    def test_longer_prompt_with_same_reference_is_not_a_route_change(self) -> None:
        with tempfile.TemporaryDirectory(dir=CLIENT.PROJECT_ROOT / "临时文件") as temporary:
            root = Path(temporary)
            old_prompt = root / "old.txt"
            new_prompt = root / "new.txt"
            old_prompt.write_text("short prompt", encoding="utf-8")
            new_prompt.write_text("longer prompt with more constraints", encoding="utf-8")

            def carrier(prompt: Path) -> dict[str, object]:
                value: dict[str, object] = {
                    "type": "reference",
                    "artifacts": [
                        {
                            "path": CLIENT.relative_project_path(prompt),
                            "sha256": CLIENT.sha256_file(prompt),
                            "role": "prompt",
                        },
                        {
                            "path": CLIENT.relative_project_path(self.BOARD),
                            "sha256": CLIENT.sha256_file(self.BOARD),
                            "role": "approved-reference",
                        },
                    ],
                }
                value["fingerprint"] = CLIENT.carrier_fingerprint(value)
                return value

            previous = carrier(old_prompt)
            current = carrier(new_prompt)
            self.assertNotEqual(previous["fingerprint"], current["fingerprint"])
            self.assertEqual(
                CLIENT.carrier_strategy_fingerprint(previous),
                CLIENT.carrier_strategy_fingerprint(current),
            )
            route = {
                "failure_family": "same-reference-more-prompt",
                "consecutive_failures": 2,
                "previous_version": "v001",
                "current_version": "v002",
                "prompt_only_allowed": False,
                "previous_carrier": previous,
                "current_carrier": current,
                "carrier_changed": False,
            }
            with self.assertRaisesRegex(CLIENT.ConfigError, "执行载体未变化"):
                CLIENT.validate_route_progression(route)

    def test_later_version_cannot_hide_previous_route(self) -> None:
        artifact = {
            "path": CLIENT.relative_project_path(self.BOARD),
            "sha256": CLIENT.sha256_file(self.BOARD),
            "role": "approved-reference",
        }
        carrier = {"type": "reference", "artifacts": [artifact]}
        carrier["fingerprint"] = CLIENT.carrier_fingerprint(carrier)
        route = {
            "failure_family": "hidden-history",
            "consecutive_failures": 0,
            "previous_version": None,
            "current_version": "v002",
            "prompt_only_allowed": True,
            "previous_carrier": None,
            "current_carrier": carrier,
            "carrier_changed": True,
        }
        with self.assertRaisesRegex(CLIENT.ConfigError, "v002"):
            CLIENT.validate_route_progression(route)

    def test_historical_twelve_attempt_tasks_are_rejected_by_new_hard_cap(self) -> None:
        audit_dir = self.ASSET_ROOT / "审核"
        tasks = (
            audit_dir / "AI-PAI任务_樱雾折页轻巧款开合结构拆解设定_v065.json",
            audit_dir / "AI-PAI任务_樱雾折页轻巧款开合结构拆解设定_v072.json",
        )
        for task in tasks:
            with self.subTest(task=task.name), self.assertRaisesRegex(CLIENT.ConfigError, "1–3"):
                CLIENT.load_task(task)

    def test_attempt_budget_is_persistently_bounded_before_network(self) -> None:
        with tempfile.TemporaryDirectory(dir=CLIENT.PROJECT_ROOT / "临时文件") as temporary:
            root = Path(temporary)
            prompt = root / "prompt.txt"
            prompt.write_text("prompt", encoding="utf-8")
            preflight = root / "preflight.md"
            preflight.write_text(
                "\n".join(
                    [
                        "GENERATION_ATTEMPTS_COMPLETED: 3",
                        "EXECUTION_STATE: READY",
                        "MODEL_CALL_ALLOWED: YES",
                        "RETRIEVAL_ID: fixture-budget",
                        "PREFLIGHT_PATH: 临时文件/placeholder.md",
                        "PREFLIGHT_OUTPUT_PATH: 临时文件/output.png",
                        "MAX_GENERATION_ATTEMPTS: 3",
                        "LAST_COMPLETED_STAGE: ready",
                    ]
                ),
                encoding="utf-8",
            )
            task = {
                "logical_task_id": "fixture-budget",
                "prompt": prompt,
                "preflight": preflight,
                "output_path": root / "output.png",
                "attempt_state": root / "state.json",
                "max_generation_attempts": 3,
            }
            task["generation_identity"] = CLIENT.generation_attempt_identity(task)
            with self.assertRaisesRegex(CLIENT.ConfigError, "预算已耗尽"):
                CLIENT.reserve_generation_attempt(task)

    def test_receipt_from_other_repo_or_branch_is_rejected(self) -> None:
        receipt = {"retrieval_id": "a" * 32, "repo": "other", "branch": "main"}
        with self.assertRaisesRegex(CLIENT.ConfigError, "repo"):
            CLIENT.validate_receipt_identity(receipt, "a" * 32, "OC_Twilight_Observer", "main")
        receipt["repo"] = "OC_Twilight_Observer"
        with self.assertRaisesRegex(CLIENT.ConfigError, "branch"):
            CLIENT.validate_receipt_identity(receipt, "a" * 32, "OC_Twilight_Observer", "feature/current")


class EndToEndVisualGateTests(unittest.TestCase):
    def setUp(self) -> None:
        # READY 必须在可执行项目路径中验证；夹具自身在 tearDown 后自动删除。
        temporary_parent = CLIENT.PROJECT_ROOT / "02_故事" / "视觉门禁运行校验"
        temporary_parent.mkdir(parents=True, exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(
            prefix="视觉门禁运行_",
            dir=str(temporary_parent),
        )
        self.root = Path(self.temporary.name)
        output_parent = CLIENT.PROJECT_ROOT / "临时文件" / "视觉门禁运行输出"
        output_parent.mkdir(parents=True, exist_ok=True)
        self.output_temporary = tempfile.TemporaryDirectory(
            prefix="视觉门禁结果_",
            dir=str(output_parent),
        )
        self.output_root = Path(self.output_temporary.name)
        self.kb_root = self.root / "kb-storage" / "repos"
        self.runtime_root = self.root / "运行日志"
        self.patches = [
            mock.patch.object(CLIENT, "PERSONAL_KB_REPOS_ROOT", self.kb_root),
            mock.patch.object(
                CLIENT,
                "CANONICAL_RETRIEVAL_RECEIPTS_PATH",
                self.kb_root / "_meta" / "retrieval_receipts.jsonl",
            ),
            mock.patch.object(CLIENT, "RUNTIME_LOG_DIR", self.runtime_root),
            mock.patch.object(EXECUTION_STATE, "EVENT_LOG_RELATIVE", (self.root / "执行事件.jsonl").relative_to(CLIENT.PROJECT_ROOT).as_posix()),
        ]
        for patcher in self.patches:
            patcher.start()

    def tearDown(self) -> None:
        for patcher in reversed(self.patches):
            patcher.stop()
        self.output_temporary.cleanup()
        self.temporary.cleanup()

    def fixture(
        self,
        name: str = "case",
        *,
        with_hit: bool = True,
        with_archive_output: bool = False,
    ) -> VisualGateFixture:
        return VisualGateFixture(
            self.root,
            name,
            with_hit=with_hit,
            output_root=self.output_root,
            with_archive_output=with_archive_output,
        )

    def test_load_task_allows_empty_hits_and_applications(self) -> None:
        fixture = self.fixture("empty", with_hit=False)
        task = CLIENT.load_task(fixture.task_path)
        self.assertEqual(task["retrieval_receipt"]["hits"], [])
        self.assertEqual(task["memory_application"]["applications"], [])

    def test_reference_role_is_normalized_into_explicit_responsibilities(self) -> None:
        fixture = self.fixture("reference-responsibilities")
        task = CLIENT.load_task(fixture.task_path)
        self.assertEqual(
            task["reference_responsibilities"],
            [
                {
                    "image_id": "Image 1",
                    "path": CLIENT.relative_project_path(fixture.reference),
                    "role": "geometry-guide",
                    "responsibilities": ["geometry", "connection", "spatial"],
                }
            ],
        )

    def test_load_task_blocks_multiple_references_before_network(self) -> None:
        fixture = self.fixture("multiple-references")
        second_reference = fixture.root / "第二张批准结构参考_v001.png"
        Image.new("RGB", (32, 32), (140, 80, 30)).save(second_reference, format="PNG")
        references = fixture.task["reference_images"]
        reference_hashes = fixture.task["reference_sha256"]
        assert isinstance(references, list) and isinstance(reference_hashes, list)
        references.append(CLIENT.relative_project_path(second_reference))
        reference_hashes.append(CLIENT.sha256_file(second_reference))
        fixture.save_task()

        with self.assertRaisesRegex(
            CLIENT.ConfigError,
            "最多发送 1 张参考图.*reference-multipart.*不得把多张来源拼成一张参考板",
        ):
            CLIENT.load_task(fixture.task_path)

    def test_load_task_rejects_project_receipt_not_matching_canonical(self) -> None:
        fixture = self.fixture("fake-receipt")
        fixture.receipt["query"] = "forged receipt query with same id"
        fixture.save_receipt(canonical=False)
        with self.assertRaisesRegex(CLIENT.ConfigError, "canonical receipt"):
            CLIENT.load_task(fixture.task_path)

    def test_load_task_rejects_adopted_old_record_revision(self) -> None:
        fixture = self.fixture("old-rev")
        write_jsonl(
            CLIENT.PERSONAL_KB_REPOS_ROOT / "oc" / "no-git" / "kb.jsonl",
            [
                {
                    "id": fixture.entry_id,
                    "repo": "oc",
                    "branch": "no-git",
                    "record_rev": "B" * 64,
                }
            ],
        )
        with self.assertRaisesRegex(CLIENT.ConfigError, "record_rev"):
            CLIENT.load_task(fixture.task_path)
        recovered = CLIENT.load_task(fixture.task_path, enforce_retrieval_freshness=False)
        self.assertEqual(recovered["retrieval_receipt"]["retrieval_id"], fixture.retrieval_id)

    def test_load_task_rejects_duplicate_hit_entry_id(self) -> None:
        fixture = self.fixture("duplicate-hit")
        fixture.receipt["hits"].append(
            {
                "entry_id": fixture.entry_id,
                "record_rev": "B" * 64,
                "freshness_state": "fresh",
            }
        )
        fixture.save_receipt(canonical=True)
        with self.assertRaisesRegex(CLIENT.ConfigError, "重复 hit"):
            CLIENT.load_task(fixture.task_path)

    def test_used_hit_requires_ready_status(self) -> None:
        fixture = self.fixture("hit-status")
        application = fixture.memory["applications"][0]
        assert isinstance(application, dict)
        application["hit_status"] = "needs_recheck"
        fixture.save_memory()
        with self.assertRaises(CLIENT.ConfigError):
            CLIENT.load_task(fixture.task_path)

    def test_carrier_rejects_duplicate_and_unrelated_artifacts(self) -> None:
        duplicate = self.fixture("carrier-duplicate")
        duplicate.package["carrier_artifacts"].append(
            {
                "path": CLIENT.relative_project_path(duplicate.reference),
                "sha256": CLIENT.sha256_file(duplicate.reference),
                "role": "stage-input",
            }
        )
        duplicate.save_package()
        with self.assertRaisesRegex(CLIENT.ConfigError, "重复 artifact"):
            CLIENT.load_task(duplicate.task_path)

        unrelated = self.fixture("carrier-unrelated")
        unrelated.package["carrier_artifacts"].append(
            {
                "path": CLIENT.relative_project_path(unrelated.function_card),
                "sha256": CLIENT.sha256_file(unrelated.function_card),
                "role": "stage-input",
            }
        )
        unrelated.save_package()
        with self.assertRaisesRegex(CLIENT.ConfigError, "unrelated"):
            CLIENT.load_task(unrelated.task_path)

    def test_used_fix_carrier_must_equal_prompt_package_carrier(self) -> None:
        fixture = self.fixture("application-carrier")
        application = fixture.memory["applications"][0]
        assert isinstance(application, dict)
        application_carrier = {
            "type": "geometry",
            "artifacts": [copy.deepcopy(fixture.carrier["artifacts"][0])],
        }
        application_carrier["fingerprint"] = CLIENT.carrier_fingerprint(application_carrier)
        application_carrier["change_summary"] = "故意移除实际参考图以测试载体绑定。"
        application["application_carrier"] = application_carrier
        fixture.save_memory()
        with self.assertRaisesRegex(CLIENT.ConfigError, "必须等于当前 PromptPackage carrier"):
            CLIENT.load_task(fixture.task_path)

    def test_carrier_path_alias_is_rejected(self) -> None:
        fixture = self.fixture("carrier-alias")
        artifact = fixture.package["carrier_artifacts"][0]
        assert isinstance(artifact, dict)
        artifact["path"] = "临时文件/../" + str(artifact["path"])
        fixture.save_package()
        with self.assertRaises(CLIENT.ConfigError):
            CLIENT.load_task(fixture.task_path)

    def test_reference_image_ids_must_match_request_order(self) -> None:
        fixture = self.fixture("reference-order")
        reference_roles = fixture.package["reference_roles"]
        assert isinstance(reference_roles, list) and isinstance(reference_roles[0], dict)
        reference_roles[0]["image_id"] = "Image 2"
        fixture.save_package()
        with self.assertRaisesRegex(CLIENT.ConfigError, "Image 1"):
            CLIENT.load_task(fixture.task_path)

    def test_binary_checks_must_cover_every_approved_function_requirement(self) -> None:
        fixture = self.fixture("function-coverage")
        write_json(
            fixture.function_card,
            {
                "schema": "twilight.approved-function-card/v1",
                "requirements": ["FUNC-001", "FUNC-002"],
            },
        )
        function_hash = CLIENT.sha256_file(fixture.function_card)
        approved = fixture.package["approved_function_card"]
        assert isinstance(approved, dict)
        approved["sha256"] = function_hash
        application = fixture.memory["applications"][0]
        assert isinstance(application, dict)
        evidence = application["current_evidence"][0]
        assert isinstance(evidence, dict)
        evidence["sha256"] = function_hash
        fixture.task["approved_function_card_sha256"] = function_hash
        fixture.save_package()
        fixture.save_memory()
        with self.assertRaisesRegex(CLIENT.ConfigError, "missing=.*FUNC-002"):
            CLIENT.load_task(fixture.task_path)

    def test_explicitly_rejected_reference_path_is_blocked(self) -> None:
        rejected_dir = self.root / "拒绝"
        rejected_dir.mkdir(parents=True)
        rejected = rejected_dir / "reference.png"
        Image.new("RGB", (32, 32), (1, 2, 3)).save(rejected, format="PNG")
        with self.assertRaisesRegex(CLIENT.ConfigError, "明确拒绝"):
            CLIENT.reject_explicitly_rejected_asset(rejected, "fixture reference")

    def test_execute_runs_complete_valid_path_inside_derived_lock(self) -> None:
        fixture = self.fixture("positive")
        task = CLIENT.load_task(fixture.task_path)
        calls: list[tuple[dict[str, object], CLIENT.ApiConfig, CLIENT.RequestSnapshot]] = []

        def fake_request(
            current_task: dict[str, object],
            api_config: CLIENT.ApiConfig,
            snapshot: CLIENT.RequestSnapshot,
        ) -> str:
            calls.append((current_task, api_config, snapshot))
            self.assertEqual(snapshot.prompt_text, fixture.prompt_text)
            self.assertEqual(api_config.base_url, "https://ai.yccc.me/v1")
            return "https://free-api.yccc.me/images/fixture-result.png"

        def fake_download(
            _url: str,
            output: Path,
            *,
            allowed_host: str,
            max_attempts: int,
            on_attempt=None,
            **_kwargs: object,
        ) -> tuple[CLIENT.ImageMetadata, list[dict[str, object]]]:
            self.assertEqual(allowed_host, "free-api.yccc.me")
            self.assertEqual(max_attempts, 2)
            Image.new("RGB", (32, 32), (120, 40, 70)).save(output, format="PNG")
            metadata = CLIENT.validate_image(output)
            attempts = [{"number": 1, "outcome": "success"}]
            if on_attempt:
                on_attempt(attempts)
            return metadata, attempts

        with (
            mock.patch.object(CLIENT, "request_generation", side_effect=fake_request) as request_mock,
            mock.patch.object(CLIENT, "reliable_download", side_effect=fake_download),
        ):
            metadata = CLIENT.execute(task, fixture.dotenv)
        self.assertEqual(metadata.format, "PNG")
        request_mock.assert_called_once()
        self.assertTrue(fixture.output.exists())
        state = json.loads(task["attempt_state"].read_text(encoding="utf-8"))
        self.assertEqual(state["attempts_completed"], 1)
        self.assertEqual(state["attempts"][0]["status"], "downloaded")
        preflight = CLIENT.read_preflight(fixture.preflight)
        self.assertEqual(preflight["EXECUTION_STATE"], "GENERATED")
        self.assertEqual(preflight["MODEL_CALL_ALLOWED"], "NO")
        self.assertEqual(preflight["GENERATION_ATTEMPTS_COMPLETED"], "1")
        manifest = json.loads(fixture.manifest.read_text(encoding="utf-8"))
        self.assertEqual(manifest["requested_size"], "1024x1024")
        self.assertEqual(manifest["output_size_observation"]["actual_size"], "32x32")
        self.assertFalse(manifest["output_size_observation"]["matches_requested"])
        self.assertTrue(task["run_lock"].exists())

    def test_remote_unknown_quarantines_task_instead_of_returning_to_design(self) -> None:
        fixture = self.fixture("remote-unknown")
        task = CLIENT.load_task(fixture.task_path)
        request_id = CLIENT.generation_client_request_id(task)
        remote_unknown = CLIENT.RemoteUnknownError(
            "fixture request timed out after possible remote acceptance",
            client_request_id=request_id,
        )
        with mock.patch.object(CLIENT, "request_generation", side_effect=remote_unknown):
            with self.assertRaises(CLIENT.RemoteUnknownError):
                CLIENT.execute(task, fixture.dotenv)
        state = json.loads(task["execution_state_path"].read_text(encoding="utf-8"))
        self.assertEqual(state["state"], "RECONCILIATION_REQUIRED")
        self.assertFalse(state["model_call_allowed"])
        self.assertTrue(any(request_id in item for item in state["conflicts"]))
        attempt_state = json.loads(task["attempt_state"].read_text(encoding="utf-8"))
        self.assertEqual(attempt_state["attempts"][0]["status"], "remote-unknown")
        self.assertEqual(attempt_state["attempts"][0]["remote_observation"], "unknown")

    def test_invalid_local_config_does_not_consume_attempt(self) -> None:
        fixture = self.fixture("config-before-attempt")
        task = CLIENT.load_task(fixture.task_path)
        bad_env = dict(fixture.dotenv)
        bad_env["AI_PAI_API_KEY"] = "wrong"
        with self.assertRaises(CLIENT.ConfigError):
            CLIENT.execute(task, bad_env)
        self.assertFalse(task["attempt_state"].exists())
        self.assertEqual(CLIENT.read_preflight(fixture.preflight)["GENERATION_ATTEMPTS_COMPLETED"], "0")

    def test_execute_rechecks_replaced_inputs_before_http_and_attempt(self) -> None:
        targets = ("prompt", "reference", "receipt", "memory", "package", "function_card")
        for target in targets:
            with self.subTest(target=target):
                fixture = self.fixture(f"replace-{target}")
                task = CLIENT.load_task(fixture.task_path)
                if target == "prompt":
                    fixture.prompt.write_text("replaced prompt", encoding="utf-8")
                elif target == "reference":
                    Image.new("RGB", (32, 32), (1, 2, 3)).save(fixture.reference, format="PNG")
                elif target == "receipt":
                    fixture.receipt_path.write_text(
                        fixture.receipt_path.read_text(encoding="utf-8") + "\n",
                        encoding="utf-8",
                    )
                elif target == "memory":
                    fixture.memory_path.write_text(
                        fixture.memory_path.read_text(encoding="utf-8") + "\n",
                        encoding="utf-8",
                    )
                elif target == "package":
                    fixture.package_path.write_text(
                        fixture.package_path.read_text(encoding="utf-8") + "\n",
                        encoding="utf-8",
                    )
                else:
                    fixture.function_card.write_text(
                        fixture.function_card.read_text(encoding="utf-8") + "\n",
                        encoding="utf-8",
                    )
                with mock.patch.object(CLIENT, "request_generation") as request_mock:
                    with self.assertRaises(CLIENT.ConfigError):
                        CLIENT.execute(task, fixture.dotenv)
                request_mock.assert_not_called()
                self.assertFalse(task["attempt_state"].exists())

    def test_task_cannot_supply_state_path(self) -> None:
        fixture = self.fixture("self-stated-state")
        fixture.task["generation_attempt_state_file"] = "临时文件/任意状态.json"
        fixture.save_task()
        with self.assertRaisesRegex(CLIENT.ConfigError, "不得由任务 JSON 指定"):
            CLIENT.load_task(fixture.task_path)

    def test_copying_task_json_cannot_reset_stable_budget(self) -> None:
        fixture = self.fixture("stable-budget")
        task = CLIENT.load_task(fixture.task_path)
        first_state, first_number = CLIENT.reserve_generation_attempt(task)
        self.assertEqual(first_number, 1)
        CLIENT.finish_generation_attempt(task, first_state, first_number, "request-failed")
        EXECUTION_STATE.transition_task_state(
            CLIENT.PROJECT_ROOT,
            task,
            "DESIGN",
            reason="fixture first attempt failed before second reservation",
            authorization_status="absent",
        )
        EXECUTION_STATE.transition_task_state(
            CLIENT.PROJECT_ROOT,
            task,
            "READY",
            reason=str(fixture.task["ready_stage"]),
            authorization_status="confirmed",
            authorization_evidence="fixture user approval for second attempt",
        )
        copied_path = fixture.root / "复制后的任务.json"
        write_json(copied_path, fixture.task)
        copied = CLIENT.load_task(copied_path)
        self.assertEqual(copied["attempt_state"], task["attempt_state"])
        with mock.patch.object(CLIENT, "MIN_GENERATION_INTERVAL_SECONDS", 0):
            second_state, second_number = CLIENT.reserve_generation_attempt(copied)
        self.assertEqual(second_number, 2)
        self.assertEqual(second_state["attempts_completed"], 2)

    def test_local_reservation_rollback_restores_one_budget_slot(self) -> None:
        fixture = self.fixture("reservation-rollback")
        task = CLIENT.load_task(fixture.task_path)
        with mock.patch.object(CLIENT, "MIN_GENERATION_INTERVAL_SECONDS", 0):
            first_state, first_number = CLIENT.reserve_generation_attempt(task)
            CLIENT.finish_generation_attempt(task, first_state, first_number, "request-failed")
            EXECUTION_STATE.transition_task_state(
                CLIENT.PROJECT_ROOT,
                task,
                "DESIGN",
                reason="fixture first request failed",
                authorization_status="absent",
            )
            EXECUTION_STATE.transition_task_state(
                CLIENT.PROJECT_ROOT,
                task,
                "READY",
                reason=str(fixture.task["ready_stage"]),
                authorization_status="confirmed",
                authorization_evidence="fixture retry approval",
            )
            second_state, second_number = CLIENT.reserve_generation_attempt(task)
            CLIENT.finish_generation_attempt(task, second_state, second_number, "reservation-failed")
            EXECUTION_STATE.record_task_stage(
                CLIENT.PROJECT_ROOT,
                task,
                stage=str(fixture.task["ready_stage"]),
                attempts_completed=2,
                action="reservation-failed",
                reason="fixture local persistence failure",
                model_call_in_flight=False,
            )
            audit = CLIENT.rollback_local_reservation(
                task,
                evidence="测试确认第二次预约只在本地状态机失败，没有发出网络请求。",
            )
        attempt_state = json.loads(task["attempt_state"].read_text(encoding="utf-8"))
        self.assertEqual(attempt_state["attempts_completed"], 1)
        self.assertEqual(len(attempt_state["attempts"]), 1)
        budget = CLIENT.request_budget.read(CLIENT.RUNTIME_LOG_DIR, task)
        self.assertEqual(len(budget["requests"]), 1)
        self.assertEqual(budget["requests"][0]["status"], "request-failed")
        self.assertFalse(audit["network_request_emitted"])
        self.assertTrue((fixture.task_path.parent / "运行日志" / "AI-PAI任务_v001_本地预约回滚审计.json").is_file())

    def test_prompt_change_with_same_structural_carrier_keeps_budget_identity(self) -> None:
        fixture = self.fixture("strategy-identity")
        task = CLIENT.load_task(fixture.task_path)
        first_identity = task["generation_identity"]
        first_state_path = task["attempt_state"]

        replacement_prompt = fixture.root / "替换提示词.txt"
        replacement_prompt.write_text("a materially longer prompt", encoding="utf-8")
        replacement_artifact = {
            "path": CLIENT.relative_project_path(replacement_prompt),
            "sha256": CLIENT.sha256_file(replacement_prompt),
            "role": "prompt",
        }
        memory = copy.deepcopy(task["memory_application"])
        route = memory["route_gate"]
        assert isinstance(route, dict)
        current_carrier = copy.deepcopy(route["current_carrier"])
        assert isinstance(current_carrier, dict)
        artifacts = current_carrier["artifacts"]
        assert isinstance(artifacts, list)
        artifacts[0] = replacement_artifact
        current_carrier["fingerprint"] = CLIENT.carrier_fingerprint(current_carrier)
        route["current_carrier"] = current_carrier
        changed_task = dict(task)
        changed_task["memory_application"] = memory
        changed_task["prompt"] = replacement_prompt
        changed_task["prompt_sha256"] = replacement_artifact["sha256"]
        changed_task["generation_identity"] = CLIENT.generation_attempt_identity(changed_task)
        changed_task["attempt_state"] = CLIENT.derived_attempt_state_path(changed_task)

        self.assertEqual(changed_task["generation_identity"], first_identity)
        self.assertEqual(changed_task["attempt_state"], first_state_path)

    def test_adjacent_generation_attempts_require_ten_seconds(self) -> None:
        fixture = self.fixture("interval")
        task = CLIENT.load_task(fixture.task_path)
        _state, number = CLIENT.reserve_generation_attempt(task)
        self.assertEqual(number, 1)
        with self.assertRaisesRegex(CLIENT.ConfigError, "至少间隔 10 秒"):
            CLIENT.reserve_generation_attempt(task)

    def test_fresh_context_review_updates_state_and_preserves_blocked_verdict(self) -> None:
        for result, expected_verdict in (("pass", "passed"), ("fail", "blocked")):
            with self.subTest(result=result):
                fixture = self.fixture(f"review-{result}")
                task = CLIENT.load_task(fixture.task_path)
                Image.new("RGB", (32, 32), (40, 80, 120)).save(fixture.output, format="PNG")
                EXECUTION_STATE.transition_task_state(
                    CLIENT.PROJECT_ROOT,
                    task,
                    "GENERATED",
                    reason="fixture model original is ready for review",
                    output_path=fixture.output,
                )
                review_path = fixture.root / f"fresh-review-{result}.json"
                write_json(
                    review_path,
                    {
                        "schema": "twilight.fresh-context-visual-review/v2",
                        "fresh_context": True,
                        "prompt_visible": False,
                        "original_image": {
                            "path": CLIENT.relative_project_path(fixture.output),
                            "sha256": CLIENT.sha256_file(fixture.output),
                            "role": "model-original",
                        },
                        "approved_function_card": {
                            "path": CLIENT.relative_project_path(fixture.function_card),
                            "sha256": CLIENT.sha256_file(fixture.function_card),
                            "role": "approved-function-card",
                        },
                        "results": [
                            {
                                "check_id": "CHK-001",
                                "result": result,
                                "visible_evidence": "模型原图中的批准连接清晰可见。",
                            }
                        ],
                        "image_read_budget": {
                            "source_sha256": CLIENT.sha256_file(fixture.output),
                            "full_image_reads": [
                                {
                                    "read_id": "full-001",
                                    "source_sha256": CLIENT.sha256_file(fixture.output),
                                    "check_ids": ["CHK-001"],
                                    "coordinates": None,
                                }
                            ],
                            "grid_crops": [],
                            "micro_crops": [],
                        },
                        "verdict": expected_verdict,
                    },
                )
                verdict = CLIENT.apply_fresh_context_review(task, review_path)
                self.assertEqual(verdict, expected_verdict)
                preflight = CLIENT.read_preflight(fixture.preflight)
                self.assertEqual(preflight["EXECUTION_STATE"], "REVIEWED")
                self.assertEqual(preflight["MODEL_CALL_ALLOWED"], "NO")

    def test_archived_review_repairs_output_projection_before_review_transition(self) -> None:
        fixture = self.fixture("review-archive", with_archive_output=True)
        task = CLIENT.load_task(fixture.task_path)
        Image.new("RGB", (32, 32), (40, 80, 120)).save(fixture.output, format="PNG")
        EXECUTION_STATE.transition_task_state(
            CLIENT.PROJECT_ROOT,
            task,
            "GENERATED",
            reason="fixture model original is ready for archived review",
            output_path=fixture.output,
        )
        review_path = fixture.root / "fresh-review-archive.json"
        source_sha256 = CLIENT.sha256_file(fixture.output)
        write_json(
            review_path,
            {
                "schema": "twilight.fresh-context-visual-review/v2",
                "fresh_context": True,
                "prompt_visible": False,
                "original_image": {
                    "path": CLIENT.relative_project_path(fixture.output),
                    "sha256": source_sha256,
                    "role": "model-original",
                },
                "approved_function_card": {
                    "path": CLIENT.relative_project_path(fixture.function_card),
                    "sha256": CLIENT.sha256_file(fixture.function_card),
                    "role": "approved-function-card",
                },
                "results": [
                    {
                        "check_id": "CHK-001",
                        "result": "fail",
                        "visible_evidence": "模型原图中的批准连接不连续。",
                    }
                ],
                "image_read_budget": {
                    "source_sha256": source_sha256,
                    "full_image_reads": [
                        {
                            "read_id": "full-001",
                            "source_sha256": source_sha256,
                            "check_ids": ["CHK-001"],
                            "coordinates": None,
                        }
                    ],
                    "grid_crops": [],
                    "micro_crops": [],
                },
                "verdict": "blocked",
            },
        )
        final_output = CLIENT.change_status_path(
            CLIENT.PROJECT_ROOT,
            task["archive_output_path"],
            "rejected",
        )

        def archive_with_preflight_rewrite(
            _root: Path,
            source: Path,
            _status: str,
            *,
            destination: Path,
            **_kwargs: object,
        ) -> tuple[Path, list[str]]:
            destination.parent.mkdir(parents=True, exist_ok=True)
            old_relative = CLIENT.relative_project_path(source)
            new_relative = CLIENT.relative_project_path(destination)
            source.replace(destination)
            fixture.preflight.write_text(
                fixture.preflight.read_text(encoding="utf-8").replace(
                    old_relative,
                    new_relative,
                ),
                encoding="utf-8",
                newline="",
            )
            return destination, [CLIENT.relative_project_path(fixture.preflight)]

        with mock.patch.object(CLIENT, "archive_asset", side_effect=archive_with_preflight_rewrite):
            verdict = CLIENT.apply_fresh_context_review(task, review_path)

        self.assertEqual(verdict, "blocked")
        self.assertEqual(task["output_path"], final_output)
        state = json.loads(task["execution_state_path"].read_text(encoding="utf-8"))
        self.assertEqual(state["state"], "REVIEWED")
        self.assertEqual(state["model_review_verdict"], "blocked")
        self.assertEqual(
            state["projections"]["output_path"],
            CLIENT.relative_project_path(final_output),
        )
        preflight = CLIENT.read_preflight(fixture.preflight)
        self.assertEqual(preflight["EXECUTION_STATE"], "REVIEWED")
        self.assertEqual(
            preflight["PREFLIGHT_OUTPUT_PATH"],
            CLIENT.relative_project_path(final_output),
        )

    def test_new_review_rejects_v1_and_unbound_disk_sha(self) -> None:
        cases = (
            (
                "historical-v1",
                "twilight.fresh-context-visual-review/v1",
                False,
                "历史 v1 仅兼容读取",
            ),
            (
                "unbound-source",
                "twilight.fresh-context-visual-review/v2",
                True,
                "SHA-256 与当前磁盘文件不一致",
            ),
        )
        for name, schema, use_wrong_sha, expected_error in cases:
            with self.subTest(name=name):
                fixture = self.fixture(f"review-reject-{name}")
                task = CLIENT.load_task(fixture.task_path)
                Image.new("RGB", (32, 32), (40, 80, 120)).save(fixture.output, format="PNG")
                EXECUTION_STATE.transition_task_state(
                    CLIENT.PROJECT_ROOT,
                    task,
                    "GENERATED",
                    reason="fixture model original is ready for rejected review",
                    output_path=fixture.output,
                )
                actual_sha256 = CLIENT.sha256_file(fixture.output)
                declared_sha256 = "B" * 64 if use_wrong_sha else actual_sha256
                review = {
                    "schema": schema,
                    "fresh_context": True,
                    "prompt_visible": False,
                    "original_image": {
                        "path": CLIENT.relative_project_path(fixture.output),
                        "sha256": declared_sha256,
                        "role": "model-original",
                    },
                    "approved_function_card": {
                        "path": CLIENT.relative_project_path(fixture.function_card),
                        "sha256": CLIENT.sha256_file(fixture.function_card),
                        "role": "approved-function-card",
                    },
                    "results": [
                        {
                            "check_id": "CHK-001",
                            "result": "pass",
                            "visible_evidence": "模型原图中的批准连接清晰可见。",
                        }
                    ],
                    "verdict": "passed",
                }
                if schema.endswith("/v2"):
                    review["image_read_budget"] = {
                        "source_sha256": declared_sha256,
                        "full_image_reads": [
                            {
                                "read_id": "full-001",
                                "source_sha256": declared_sha256,
                                "check_ids": ["CHK-001"],
                                "coordinates": None,
                            }
                        ],
                        "grid_crops": [],
                        "micro_crops": [],
                    }
                review_path = fixture.root / f"fresh-review-{name}.json"
                write_json(review_path, review)

                with self.assertRaisesRegex(CLIENT.ConfigError, expected_error):
                    CLIENT.apply_fresh_context_review(task, review_path)
                self.assertEqual(CLIENT.read_preflight(fixture.preflight)["EXECUTION_STATE"], "GENERATED")

    def test_external_review_path_is_rejected_before_sidecar_write(self) -> None:
        fixture = self.fixture("review-external-path")
        task = CLIENT.load_task(fixture.task_path)
        Image.new("RGB", (32, 32), (40, 80, 120)).save(fixture.output, format="PNG")
        EXECUTION_STATE.transition_task_state(
            CLIENT.PROJECT_ROOT,
            task,
            "GENERATED",
            reason="fixture output for external path guard",
            output_path=fixture.output,
        )
        with tempfile.TemporaryDirectory() as outside:
            review_path = Path(outside) / "outside-review.json"
            with self.assertRaisesRegex(CLIENT.ConfigError, "必须位于项目目录内"):
                CLIENT.apply_fresh_context_review(task, review_path)
            self.assertFalse((Path(outside) / "outside-review_图片句柄.json").exists())


if __name__ == "__main__":
    unittest.main()
