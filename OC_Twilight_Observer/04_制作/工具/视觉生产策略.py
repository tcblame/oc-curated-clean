"""当前生产默认值的唯一入口；任务追加额度只存在于交付账本。"""

DEFAULT_PROVIDER_ID = "ai-pai-build-42"
DEFAULT_API_HOST = "aipais.de"
DEFAULT_BASE_URL = f"https://{DEFAULT_API_HOST}/v1"
DEFAULT_MODEL = "gpt-image-2.5-sunburst"
# AI-PAI 当前稳定可用的默认尺寸档位；任务可以显式覆盖为 2k/4k。
DEFAULT_SIZE_TIER = "1k"
DEFAULT_REQUEST_LIMIT = 3

# BOFT is an explicitly selected alternate channel.  It is deliberately not
# the default provider: callers must choose the BOFT script/channel when the
# user asks for BOFT (or the documented 2K/4K route).
BOFT_API_HOST = "api-direct.boft.ai"
BOFT_BASE_URL = f"https://{BOFT_API_HOST}/v1"
# BofT also exposes the same OpenAI-compatible API through its public
# `api.boft.ai` host. Keep the direct host as the default, but allow an
# explicitly selected public endpoint when the user provides it.
BOFT_API_HOSTS = frozenset({BOFT_API_HOST, "api.boft.ai"})
# 用户指定的 BOFT 默认模型；分辨率能力仍以服务端对该模型的实际响应为准。
BOFT_MODEL = "gpt-image-2.5-sunburst"
BOFT_DEFAULT_RESOLUTION = "4K"
BOFT_CHANNELS = {
    "boft-2k": {
        "provider_id": "boft-2k",
        "model": BOFT_MODEL,
        "resolution": "2K",
        "api_key_env": "BOFT_API_KEY",
        "base_url_env": "BOFT_BASE_URL",
    },
    "boft-4k": {
        "provider_id": "boft-4k",
        "model": BOFT_MODEL,
        "resolution": "4K",
        "api_key_env": "BOFT_API_KEY",
        "base_url_env": "BOFT_BASE_URL",
    },
}

# LLMFree is an explicitly selected OpenAI-compatible 4K route.  It stays
# separate from the default TaskSpec provider until the endpoint has been
# independently verified by a real project task.
LLMFREE_API_HOST = "api.llmfree.work"
LLMFREE_BASE_URL = f"https://{LLMFREE_API_HOST}/v1"
LLMFREE_MODEL = "GPT-Image-2.5-4K"
LLMFREE_CHANNEL_ID = "llmfree-6point-4k"
LLMFREE_LABEL = "6分4k生图"
LLMFREE_BILLING_MULTIPLIER = "1x"
LLMFREE_DEFAULT_SIZE = "auto"
