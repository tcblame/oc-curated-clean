from __future__ import annotations

import importlib.util
import io
import json
import sys
import tempfile
from contextlib import redirect_stdout
from unittest import mock
from pathlib import Path


TOOL_ROOT = Path(__file__).resolve().parents[2]
MODULE_PATH = TOOL_ROOT / "多参考图能力探针.py"
SPEC = importlib.util.spec_from_file_location("multi_reference_probe", MODULE_PATH)
assert SPEC is not None and SPEC.loader is not None
PROBE = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = PROBE
SPEC.loader.exec_module(PROBE)


def test_v006_generation_multipart_contract_loads_without_base64_payload() -> None:
    task_path = (
        PROBE.PROJECT_ROOT
        / "04_制作"
        / "能力探针"
        / "多参考图上限"
        / "审核"
        / "原尺寸多参考图连贯成图能力探针任务_v006.json"
    )

    task = PROBE.load_probe_task(task_path)
    payload = PROBE.build_payload(task)

    assert task["operation"] == "generate"
    assert task["endpoint"] == "/images/generations"
    assert task["transport"] == "multipart"
    assert task["reference_field"] == "images"
    assert len(task["references"]) == 12
    assert "referenceImages" not in payload
    assert "multipart_reference_sha256" in payload
    assert ";base64," not in json.dumps(payload, ensure_ascii=False)


def test_provider_download_url_does_not_use_host_or_path_allowlist() -> None:
    result_url = "https://disk.aipais.de/opaque/provider/result-token"

    assert PROBE.validate_download_url(result_url, "free-api.yccc.me") == result_url


def test_dated_probe_log_keeps_result_url_without_prompt_or_auth() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        task = {
            "task_path": root / "probe-task.json",
            "logical_task_id": "probe-v002",
            "prompt_version": "v002",
            "provider_id": PROBE.EXPECTED_PROVIDER,
            "model": PROBE.EXPECTED_MODEL,
        }
        with (
            mock.patch.object(PROBE, "DATED_REQUEST_RESPONSE_ROOT", root),
            mock.patch.object(PROBE, "PROJECT_ROOT", root),
        ):
            PROBE.append_dated_probe_event(
                task,
                event="probe-response",
                request_id_value="twilight-probe-test",
                response_summary={"status_code": 200},
                result_url="https://disk.aipais.de/opaque/result-token",
                outcome="result-url-received",
                recorded_at="2026-08-31T12:34:56+08:00",
            )
        path = root / "请求响应" / "2026-08-31" / "probe-v002_请求响应.jsonl"
        rendered = path.read_text(encoding="utf-8")
        entry = json.loads(rendered)
        assert entry["result_url"] == "https://disk.aipais.de/opaque/result-token"
        assert "Authorization" not in rendered
        assert "base64" not in rendered


def test_execute_prints_absolute_downloaded_path_as_final_line() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        task_path = root / "task.json"
        env_path = root / "生图.env"
        output = root / "probe-output.jpg"
        output.write_bytes(b"fixture")
        task = {"task_path": task_path, "output_path": output}
        stdout = io.StringIO()
        with (
            mock.patch.object(PROBE, "runtime_check", return_value={}),
            mock.patch.object(PROBE, "load_probe_task", return_value=task),
            mock.patch.object(PROBE, "execute", return_value={"status": "downloaded"}),
            mock.patch.object(PROBE.sys, "argv", ["probe.py", "--task", str(task_path), "--env", str(env_path), "--execute"]),
            redirect_stdout(stdout),
        ):
            assert PROBE.main() == 0
        assert stdout.getvalue().splitlines()[-1] == str(output.resolve())


def test_resume_download_prints_absolute_downloaded_path_as_final_line() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        task_path = root / "task.json"
        env_path = root / "生图.env"
        output = root / "probe-output.jpg"
        output.write_bytes(b"fixture")
        task = {"task_path": task_path, "output_path": output}
        stdout = io.StringIO()
        with (
            mock.patch.object(PROBE, "runtime_check", return_value={}),
            mock.patch.object(PROBE, "load_probe_task", return_value=task),
            mock.patch.object(PROBE, "resume_download", return_value={"status": "downloaded-after-resume"}),
            mock.patch.object(PROBE.sys, "argv", ["probe.py", "--task", str(task_path), "--env", str(env_path), "--resume-download"]),
            redirect_stdout(stdout),
        ):
            assert PROBE.main() == 0
        assert stdout.getvalue().splitlines()[-1] == str(output.resolve())
