from __future__ import annotations

import base64
from io import BytesIO
import importlib.util
from pathlib import Path
import shutil
import sys
import tempfile

from PIL import Image


SCRIPT_PATH = Path(__file__).resolve().parents[1] / "BOFT直连生图.py"
SPEC = importlib.util.spec_from_file_location("boft_direct_image", SCRIPT_PATH)
assert SPEC is not None and SPEC.loader is not None
BOFT = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = BOFT
SPEC.loader.exec_module(BOFT)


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
        self.post_calls: list[dict[str, object]] = []
        self.closed = False

    def post(self, url: str, **kwargs: object) -> FakeResponse:
        self.post_calls.append({"url": url, **kwargs})
        return FakeResponse(200, self.body)

    def get(self, *_args: object, **_kwargs: object) -> FakeResponse:
        raise AssertionError("本测试使用 b64_json，不应下载 URL")

    def close(self) -> None:
        self.closed = True


def test_default_payload_is_boft_4k() -> None:
    payload = BOFT.build_generation_payload(prompt="夕阳下的海面")

    assert payload["model"] == "gpt-image-2.5-sunburst"
    assert payload["resolution"] == "4K"
    assert payload["quality"] == "high"
    assert payload["size"] == "1:1"
    assert payload["response_format"] == "url"


def test_2k_channel_and_explicit_pixel_size() -> None:
    payload = BOFT.build_generation_payload(
        prompt="城市夜景",
        resolution="2K",
        size="1024x1024",
    )

    assert "resolution" not in payload
    assert payload["size"] == "1024x1024"


def test_base_url_is_pinned_to_boft_direct_host() -> None:
    assert BOFT.validate_base_url("https://api-direct.boft.ai/v1") == "https://api-direct.boft.ai/v1"
    assert BOFT.validate_base_url("https://api.boft.ai/v1") == "https://api.boft.ai/v1"
    for invalid in (
        "http://api-direct.boft.ai/v1",
        "https://api-direct.boft.ai/v2",
        "https://api-direct.boft.ai/v1?key=leak",
    ):
        try:
            BOFT.validate_base_url(invalid)
        except BOFT.BOFTError:
            pass
        else:
            raise AssertionError(f"错误 Base URL 未被拒绝：{invalid}")


def test_proxy_url_requires_explicit_http_port() -> None:
    assert BOFT.validate_proxy_url("http://127.0.0.1:7897") == "http://127.0.0.1:7897"
    for invalid in ("127.0.0.1:7897", "socks5://127.0.0.1:7897", "http://127.0.0.1"):
        try:
            BOFT.validate_proxy_url(invalid)
        except BOFT.BOFTError:
            pass
        else:
            raise AssertionError(f"错误代理地址未被拒绝：{invalid}")


def test_generate_defaults_to_windows_host_proxy() -> None:
    encoded = base64.b64encode(make_png()).decode("ascii")
    session = FakeSession({"data": [{"b64_json": encoded}]})
    temporary = Path(tempfile.mkdtemp(prefix="boft-proxy-test-", dir=BOFT.PROJECT_ROOT / "临时文件"))
    try:
        BOFT.generate(
            prompt="测试默认代理",
            output=temporary / "result.png",
            env={
                "BOFT_API_KEY": "local-test-key",
                "BOFT_BASE_URL": BOFT.BOFT_BASE_URL,
            },
            session=session,
            response_format="b64_json",
        )
        assert session.proxies == {
            "http": BOFT.DEFAULT_PROXY_URL,
            "https": BOFT.DEFAULT_PROXY_URL,
        }
    finally:
        shutil.rmtree(temporary, ignore_errors=True)


def test_generate_decodes_b64_and_printable_metadata_has_no_key() -> None:
    encoded = base64.b64encode(make_png()).decode("ascii")
    session = FakeSession({"data": [{"b64_json": encoded}]})
    temporary = Path(tempfile.mkdtemp(prefix="boft-test-", dir=BOFT.PROJECT_ROOT / "临时文件"))
    try:
        result = BOFT.generate(
            prompt="测试图",
            output=temporary / "result.png",
            env={
                "BOFT_API_KEY": "local-test-key",
                "BOFT_BASE_URL": BOFT.BOFT_BASE_URL,
                "PROXY_URL": "http://127.0.0.1:7897",
            },
            session=session,
            response_format="b64_json",
        )
        assert result["channel"] == "boft-4k"
        output = Path(result["outputs"][0]["path"])
        assert output.is_file()
        assert output.suffix == ".png"
        assert session.post_calls[0]["url"] == "https://api-direct.boft.ai/v1/images/generations"
        assert "local-test-key" not in str(result)
        assert session.trust_env is False
        assert session.proxies == {
            "http": "http://127.0.0.1:7897",
            "https": "http://127.0.0.1:7897",
        }
    finally:
        shutil.rmtree(temporary, ignore_errors=True)
