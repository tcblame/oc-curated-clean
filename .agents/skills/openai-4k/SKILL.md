---
name: openai-4k
description: 用 OpenAI 官方 Images API 直接生成或编辑 4K 原始像素图片。适用于用户要求官方 4K、OpenAI API 4K 或显式使用 $openai-4k 的图像任务。
---

# OpenAI 官方 4K

自助入口在 [OpenAI官方4K直连生图.py](../../../OC_Twilight_Observer/04_制作/工具/自助生图/OpenAI官方4K直连生图.py)，与 AI-PAI、BOFT、LLMFree 位于同一目录，共用 [官方 4K 运行器](scripts/render.py)。默认是 `gpt-image-2.6-sunburst`、`3840x2160`、`high`、`png`、`n=1`、`opaque`。竖图用 `2160x3840`。请求发送到 `https://api.openai.com/v1`，输出保留官方接口返回的原始文件字节和实测尺寸。[OpenAI 图像生成指南](https://developers.openai.com/api/docs/guides/image-generation)

按用户 2026-12-01 的决定，工具与 AI-PAI、BOFT 等入口共用仓库根目录已忽略的 `.env.private/.env.local`，官网 Key 只读取 `OPENAI_API_KEY`。代码不内置 Key，缺少配置时直接报错；云端运行环境需要单独配置同一路径，env 不随 Git 同步。检查凭据和模型可用性时先运行 `--check-model`。从仓库根目录运行并使用当前运行环境的 Linux 路径，本机 WSL 解释器为 `/home/tcblame/.local/share/oc-visual-runtime/.venv/bin/python`，云端使用已安装 `httpx` 和 Pillow 的 Python。项目内的视觉任务先读 [项目规则](../../../AGENTS.md) 及对应视觉子项目的规则，按任务情况复用 [visual-production](../visual-production/SKILL.md) 的提示词、参考职责、调用预算和审核约定。

查选模型、画质、思考深度、分辨率、透明背景或编辑限制时，读取 [官方参数手册](references/官方参数.md)。手册含默认值、模型快照与生命周期、完整 CLI 对照、请求示例，以及 SVG/GIF 等官方高级能力。Sunburst / Flare 的 `complexity` 控制渲染前规划量，官方默认 `high`，渲染画质由 `quality` 控制。

1. 单幅沿用已有提示词，项目多格任务继续以 TaskSpec 为源。用 `--dry-run` 核对模型、尺寸、画质、实际参考图顺序和请求路径。参数和可选值见 [官方 API 参数](references/官方参数.md)。
2. 实际生成前向用户展示提示词绝对路径和实际参考清单，逐张说明职责和不继承项。无参考时明示纯文字生成。预检通过后，在已授权的张数和预算内使用 `--execute`。重复传 `--image` 会走编辑接口，`--mask` 作用于第一张引用图。
3. 用运行器回执登记实际模型、请求 ID、张数、输出路径和实测宽高。日更 DS 漫画每次调用用 UTF-8、LF 的实发全文文件，按项目操作卡立即推送该文件和调用事实。核对预检和实际回执中按接口文字计算的 prompt_sha256；错误输出的 prepared_prompt_sha256 仅标识准备的文本，实际派发状态以工具记录为准。只有原始像素达到请求的 UHD 尺寸时才称该图为官方 4K。网络中断时用请求回执或服务端记录核对是否已有结果，再按原任务预算处理。

```bash
python3 .agents/skills/openai-4k/scripts/render.py --check-model

python3 .agents/skills/openai-4k/scripts/render.py \
  --prompt-file '/绝对路径/提示词.txt' --size 2160x3840 --dry-run

python3 .agents/skills/openai-4k/scripts/render.py \
  --prompt-file '/绝对路径/提示词.txt' --image '/绝对路径/编辑底图.png' \
  --size 3840x2160 --output-dir '/绝对路径/模型原图' --execute
```
