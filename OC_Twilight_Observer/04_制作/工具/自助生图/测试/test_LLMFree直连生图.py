from __future__ import annotations

import base64
from io import BytesIO
import importlib.util
import json
from pathlib import Path
import shutil
import sys
import tempfile

from PIL import Image


SCRIPT_PATH = Path(__file__).resolve().parents[1] / "LLMFree直连生图.py"
SPEC = importlib.util.spec_from_file_location("llmfree_direct_image", SCRIPT_PATH)
assert SPEC is not None and SPEC.loader is not None
LLMFREE = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = LLMFREE
SPEC.loader.exec_module(LLMFREE)


def make_png() -> bytes:
    buffer = BytesIO()
    Image.new("RGBA", (8, 6), (20, 40, 80, 255)).save(buffer, format="PNG")
    return buffer.getvalue()


class FakeResponse:
    def __init__(self, status_code: int, payload: object) -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = ""

    def json(self) -> object:
        return self._payload


class FakeSession:
    def __init__(self, body: dict[str, object]) -> None:
        self.body = body
        self.trust_env = True
        self.proxies: dict[str, str] = {}
        self.post_calls: list[dict[str, object]] = []
        self.closed = False

    def post(self, url: str, **kwargs: object) -> FakeResponse:
        self.post_calls.append({"url": url, **kwargs})
        return FakeResponse(200, self.body)

    def get(self, *_args: object, **_kwargs: object) -> FakeResponse:
        raise AssertionError("本测试使用 b64_json，不应下载 URL")

    def close(self) -> None:
        self.closed = True


def test_default_route_is_marked_as_llmfree_4k() -> None:
    payload = LLMFREE.build_generation_payload(prompt="海边黄昏")

    assert payload["model"] == "GPT-Image-2.5-4K"
    assert payload["quality"] == "high"
    assert payload["size"] == "auto"
    assert payload["response_format"] == "url"


def test_prompt_augmentation_matches_imagegen_labels() -> None:
    rendered = LLMFREE.augment_prompt(
        "一只猫",
        {
            "use_case": "illustration-story",
            "scene": "室内",
            "subject": "橘猫",
            "style": "水彩",
            "composition": "近景",
            "lighting": "柔光",
            "palette": "暖色",
            "materials": "纸张颗粒",
            "text": "你好",
            "constraints": "保持猫的姿态",
            "negative": "无水印",
        },
    )
    assert "Use case: illustration-story" in rendered
    assert "Primary request: 一只猫" in rendered
    assert 'Text (verbatim): "你好"' in rendered
    assert "Avoid: 无水印" in rendered


def test_base_url_accepts_host_or_v1_and_rejects_unsafe_values() -> None:
    assert LLMFREE.validate_base_url("https://api.llmfree.work") == "https://api.llmfree.work/v1"
    assert LLMFREE.validate_base_url("https://api.llmfree.work/v1/") == "https://api.llmfree.work/v1"
    for invalid in (
        "http://api.llmfree.work",
        "https://api.llmfree.work/v2",
        "https://api.llmfree.work/v1?key=leak",
        "https://user:secret@api.llmfree.work/v1",
    ):
        try:
            LLMFREE.validate_base_url(invalid)
        except LLMFREE.LLMFreeError:
            pass
        else:
            raise AssertionError(f"错误 Base URL 未被拒绝：{invalid}")


def test_generate_decodes_b64_without_leaking_key() -> None:
    encoded = base64.b64encode(make_png()).decode("ascii")
    session = FakeSession({"data": [{"b64_json": encoded}]})
    temporary = Path(tempfile.mkdtemp(prefix="llmfree-test-", dir=LLMFREE.PROJECT_ROOT / "临时文件"))
    try:
        result = LLMFREE.generate(
            prompt="测试图",
            output=temporary / "result.png",
            env={
                "LLMFREE_API_KEY": "local-test-key",
                "LLMFREE_BASE_URL": "https://api.llmfree.work",
            },
            session=session,
            response_format="b64_json",
        )
        assert result["channel"] == "llmfree-6point-4k"
        assert result["label"] == "6分4k生图"
        assert result["billing_multiplier"] == "1x"
        output = Path(result["outputs"][0]["path"])
        assert output.is_file()
        assert output.suffix == ".png"
        assert session.post_calls[0]["url"] == "https://api.llmfree.work/v1/images/generations"
        assert "local-test-key" not in str(result)
        assert session.trust_env is False
    finally:
        shutil.rmtree(temporary, ignore_errors=True)


def test_reference_image_switches_to_edit_endpoint() -> None:
    encoded = base64.b64encode(make_png()).decode("ascii")
    session = FakeSession({"data": [{"b64_json": encoded}]})
    temporary = Path(tempfile.mkdtemp(prefix="llmfree-edit-test-", dir=LLMFREE.PROJECT_ROOT / "临时文件"))
    reference = temporary / "reference.png"
    reference.write_bytes(make_png())
    try:
        result = LLMFREE.generate(
            prompt="只调整背景",
            output=temporary / "result.png",
            env={"LLMFREE_API_KEY": "local-test-key"},
            images=[reference],
            session=session,
            response_format="b64_json",
        )
        assert result["endpoint"] == "/images/edits"
        call = session.post_calls[0]
        assert call["url"] == "https://api.llmfree.work/v1/images/edits"
        assert len(call["files"]) == 1
        assert call["data"]["model"] == "GPT-Image-2.5-4K"
    finally:
        shutil.rmtree(temporary, ignore_errors=True)


def test_mask_and_input_fidelity_are_sent_as_edit_fields() -> None:
    encoded = base64.b64encode(make_png()).decode("ascii")
    session = FakeSession({"data": [{"b64_json": encoded}]})
    temporary = Path(tempfile.mkdtemp(prefix="llmfree-mask-test-", dir=LLMFREE.PROJECT_ROOT / "临时文件"))
    reference = temporary / "reference.png"
    mask = temporary / "mask.png"
    reference.write_bytes(make_png())
    mask.write_bytes(make_png())
    try:
        LLMFREE.generate(
            prompt="只改背景",
            output=temporary / "result.png",
            env={"LLMFREE_API_KEY": "local-test-key"},
            images=[reference],
            mask=mask,
            input_fidelity="high",
            response_format="b64_json",
            session=session,
        )
        call = session.post_calls[0]
        assert call["data"]["input_fidelity"] == "high"
        assert [item[0] for item in call["files"]] == ["image", "mask"]
    finally:
        shutil.rmtree(temporary, ignore_errors=True)


def test_existing_output_requires_force_and_downscale_is_reported() -> None:
    encoded = base64.b64encode(make_png()).decode("ascii")
    temporary = Path(tempfile.mkdtemp(prefix="llmfree-output-test-", dir=LLMFREE.PROJECT_ROOT / "临时文件"))
    try:
        first = LLMFREE.generate(
            prompt="第一张",
            output=temporary / "result.png",
            env={"LLMFREE_API_KEY": "local-test-key"},
            response_format="b64_json",
            session=FakeSession({"data": [{"b64_json": encoded}]}),
            downscale_max_dim=4,
        )
        assert Path(first["outputs"][0]["downscaled_path"]).is_file()
        try:
            LLMFREE.generate(
                prompt="第二张",
                output=temporary / "result.png",
                env={"LLMFREE_API_KEY": "local-test-key"},
                response_format="b64_json",
                session=FakeSession({"data": [{"b64_json": encoded}]}),
            )
        except LLMFREE.LLMFreeError as exc:
            assert "--force" in str(exc)
        else:
            raise AssertionError("已有输出未触发覆盖保护")
        forced = LLMFREE.generate(
            prompt="第三张",
            output=temporary / "result.png",
            env={"LLMFREE_API_KEY": "local-test-key"},
            response_format="b64_json",
            session=FakeSession({"data": [{"b64_json": encoded}]}),
            force=True,
        )
        assert Path(forced["outputs"][0]["path"]).is_file()
    finally:
        shutil.rmtree(temporary, ignore_errors=True)


def test_batch_dry_run_accepts_jsonl_and_per_job_overrides(capsys) -> None:
    temporary = Path(tempfile.mkdtemp(prefix="llmfree-batch-test-", dir=LLMFREE.PROJECT_ROOT / "临时文件"))
    jobs = temporary / "jobs.jsonl"
    jobs.write_text(
        json.dumps({"prompt": "一张图", "size": "1:1"}, ensure_ascii=False) + "\n"
        + "第二张图\n",
        encoding="utf-8",
    )
    try:
        code = LLMFREE.main(
            [
                "generate-batch",
                "--input",
                str(jobs),
                "--out-dir",
                str(temporary / "outputs"),
                "--dry-run",
                "--no-augment",
                "--env",
                str(temporary / "missing.env"),
            ]
        )
        assert code == 0
        lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
        assert len(lines) == 2
        assert lines[0]["payload"]["size"] == "1:1"
        assert lines[1]["payload"]["size"] == "auto"
    finally:
        shutil.rmtree(temporary, ignore_errors=True)


def test_edit_dry_run_includes_mask_and_endpoint(capsys) -> None:
    code = LLMFREE.main(
        [
            "edit",
            "--prompt",
            "只改背景",
            "--image",
            "临时文件/reference.png",
            "--mask",
            "临时文件/mask.png",
            "--input-fidelity",
            "high",
            "--dry-run",
            "--env",
            "临时文件/missing.env",
        ]
    )
    assert code == 0
    result = json.loads(capsys.readouterr().out)
    assert result["endpoint"] == "/images/edits"
    assert result["mask"].endswith("临时文件/mask.png")
    assert result["payload"]["input_fidelity"] == "high"
