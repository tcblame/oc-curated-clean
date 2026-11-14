from __future__ import annotations

import io
import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest


TOOL_DIR = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location("visual_message_gateway_test_module", TOOL_DIR / "视觉消息网关.py")
assert SPEC is not None and SPEC.loader is not None
GATEWAY = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = GATEWAY
SPEC.loader.exec_module(GATEWAY)


def receipt() -> dict[str, object]:
    return {
        "image_path": "/tmp/model.png",
        "purpose": "模型原图硬检查",
        "dimensions": {"width": 1024, "height": 1024},
        "verdict": "pass",
        "hard_checks": [{"check_id": "geometry", "result": "pass"}],
        "soft_notes": ["边缘线条略有波动"],
        "evidence_coordinates": [{"x": 0, "y": 0, "width": 128, "height": 128}],
    }


def test_parent_and_runtime_boundaries_block_image_payloads() -> None:
    with pytest.raises(GATEWAY.GatewayPolicyError, match="input_image"):
        GATEWAY.filter_parent_input(
            {"method": "turn/start", "params": {"input_image": "A" * 128}}
        )

    assert GATEWAY.filter_runtime_output(
        {"method": "codex/event", "params": {"msg": {"type": "view_image_tool_call"}}}
    ) is None

    with pytest.raises(GATEWAY.GatewayPolicyError, match="图片块"):
        GATEWAY.filter_runtime_output(
            {"method": "codex/event", "params": {"msg": {"type": "image", "data": "A" * 128}}}
        )


def test_gateway_matches_codex_app_server_camel_case_image_shapes() -> None:
    with pytest.raises(GATEWAY.GatewayPolicyError, match="input_image"):
        GATEWAY.filter_parent_input(
            {
                "method": "turn/start",
                "params": {"input": [{"type": "localImage", "path": "/tmp/ref.png"}]},
            }
        )
    with pytest.raises(GATEWAY.GatewayPolicyError, match="图片块"):
        GATEWAY.filter_runtime_output(
            {"method": "codex/event", "params": {"deltaBase64": "A" * 128}}
        )
    assert GATEWAY.filter_runtime_output(
        {
            "method": "codex/event",
            "params": {"item": {"type": "imageView", "path": "/tmp/model.png"}},
        }
    ) is None


def test_child_final_receipt_is_structured_and_image_free() -> None:
    normalized = GATEWAY.sanitize_child_final_message(receipt(), require_receipt=True)
    assert set(normalized) == GATEWAY.RECEIPT_FIELDS

    wrapped = GATEWAY.sanitize_child_final_message(
        {"agent_path": "/root/reviewer", "image_receipt": receipt()},
        require_receipt=True,
    )
    assert wrapped["image_receipt"]["verdict"] == "pass"

    with pytest.raises(GATEWAY.GatewayPolicyError, match="不得包含"):
        GATEWAY.sanitize_child_final_message(
            {"agent_path": "/root/reviewer", "content": {"type": "image"}},
            require_receipt=False,
        )
    with pytest.raises(GATEWAY.GatewayPolicyError, match="七字段"):
        GATEWAY.sanitize_child_final_message(
            {"image_receipt": {"image_path": "/tmp/model.png"}},
            require_receipt=False,
        )


def test_stdio_proxy_drops_view_image_and_redacts_diagnostics() -> None:
    child_code = (
        "import json,sys; "
        "[print(json.dumps({'type':'echo','request':json.loads(line)}), flush=True) for line in sys.stdin]; "
        "print(json.dumps({'type':'view_image_tool_call','path':'/tmp/model.png'}), flush=True); "
        "print(json.dumps({'type':'assistant','text':'done'}), flush=True); "
        "print('data:image/png;base64,' + 'A'*128, file=sys.stderr, flush=True)"
    )
    parent_input = io.StringIO(
        json.dumps({"method": "turn/start", "params": {"text": "hello"}})
        + "\n"
        + json.dumps({"method": "turn/start", "params": {"input_image": "A" * 128}})
        + "\n"
    )
    forwarded = io.StringIO()
    diagnostics = io.StringIO()
    code = GATEWAY.run_stdio_gateway(
        [sys.executable, "-c", child_code],
        stdin=parent_input,
        stdout=forwarded,
        stderr=diagnostics,
        env=os.environ.copy(),
    )

    assert code == 0
    lines = [json.loads(line) for line in forwarded.getvalue().splitlines()]
    assert [line["type"] for line in lines] == ["echo", "assistant"]
    assert "view_image" not in forwarded.getvalue()
    assert "data:image/" not in diagnostics.getvalue()
    assert "image_payload_redacted" in diagnostics.getvalue()
    stats = json.loads(diagnostics.getvalue().splitlines()[-1])
    assert stats["dropped_view_image"] == 1
    assert stats["blocked_image_payload"] == 1


def test_filter_json_line_is_compact_and_path_only() -> None:
    stats = GATEWAY.GatewayStats()
    line = GATEWAY.filter_json_line(
        json.dumps({"image_path": "/tmp/model.png", "purpose": "path-only"}),
        direction="child-final",
        stats=stats,
    )
    assert line is not None
    assert "base64" not in line.casefold()
    assert json.loads(line)["image_path"] == "/tmp/model.png"


def test_child_final_line_can_require_the_seven_field_contract() -> None:
    line = GATEWAY.filter_child_final_line(
        json.dumps(receipt()),
        require_receipt=True,
    )
    assert line is not None
    with pytest.raises(GATEWAY.GatewayPolicyError, match="七字段"):
        GATEWAY.filter_child_final_line(
            json.dumps({"agent_path": "/root/reviewer", "text": "done"}),
            require_receipt=True,
        )
