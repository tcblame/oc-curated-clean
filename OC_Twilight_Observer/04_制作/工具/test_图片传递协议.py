from __future__ import annotations

import importlib.util
import sys
import tempfile
from pathlib import Path

import pytest


TOOL_DIR = Path(__file__).resolve().parent


def load_module(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, TOOL_DIR / filename)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


HANDLE = load_module("image_handle_protocol_test", "图片句柄.py")
RECEIPT = load_module("image_receipt_protocol_test", "图片回执.py")
OUTPUT = load_module("output_protocol_test", "视觉输出协议.py")


def test_image_handle_is_metadata_only_and_output_reservation_is_atomic() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        source = root / "source.png"
        source.write_bytes(b"fixture")
        sha256 = __import__("hashlib").sha256(source.read_bytes()).hexdigest().upper()
        handle = HANDLE.build_image_handle(
            source,
            purpose="review",
            reader="agent-1",
            read_count=1,
            dimensions=(16, 16),
            sha256=sha256,
        )
        assert HANDLE.validate_image_handle(
            handle,
            expected_path=source,
            expected_sha256=sha256,
            expected_read_count=1,
        )["path"] == str(source.resolve())
        output = root / "v001.png"
        reservation = OUTPUT.reserve_output_path(output, owner="test")
        try:
            with pytest.raises(OUTPUT.OutputReservationError):
                OUTPUT.reserve_output_path(output, owner="other")
        finally:
            reservation.release()


def test_agent_receipt_rejects_image_payload_but_accepts_short_summary() -> None:
    receipt = {
        "image_path": "/tmp/model.png",
        "purpose": "模型原图硬检查",
        "dimensions": {"width": 1024, "height": 1024},
        "verdict": "pass",
        "hard_checks": [{"check_id": "geometry", "result": "pass"}],
        "soft_notes": ["边缘线条略有波动"],
        "evidence_coordinates": [{"x": 0, "y": 0, "width": 128, "height": 128}],
    }
    assert RECEIPT.validate_image_receipt(receipt)["verdict"] == "pass"
    receipt["soft_notes"] = ["data:image/png;base64," + "A" * 300]
    with pytest.raises(RECEIPT.ImageReceiptError, match="不得包含"):
        RECEIPT.validate_image_receipt(receipt)


def test_agent_receipt_rejects_wrapped_urlsafe_base64() -> None:
    receipt = {
        "image_path": "/tmp/model.png",
        "purpose": "模型原图硬检查",
        "dimensions": {"width": 1024, "height": 1024},
        "verdict": "unknown",
        "hard_checks": [{"check_id": "geometry", "result": "unknown"}],
        "soft_notes": ["\n".join("-_" * 40 for _ in range(3))],
        "evidence_coordinates": [],
    }
    with pytest.raises(RECEIPT.ImageReceiptError, match="不得包含"):
        RECEIPT.validate_image_receipt(receipt)


def test_agent_receipt_rejects_serialized_image_block_in_text() -> None:
    receipt = {
        "image_path": "/tmp/model.png",
        "purpose": "模型原图硬检查",
        "dimensions": {"width": 1024, "height": 1024},
        "verdict": "unknown",
        "hard_checks": [{"check_id": "geometry", "result": "unknown"}],
        "soft_notes": ['{"type":"image","source":"omitted"}'],
        "evidence_coordinates": [],
    }
    with pytest.raises(RECEIPT.ImageReceiptError, match="不得包含"):
        RECEIPT.validate_image_receipt(receipt)
