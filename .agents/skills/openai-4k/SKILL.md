---
name: openai-4k
description: 用 OpenAI 官方 Images API 直接生成或编辑 4K 原始像素图片。适用于用户要求官方 4K、OpenAI API 4K 或显式使用 $openai-4k 的图像任务。
---

# OpenAI 官方 4K

显式调用时使用 [官方 4K 运行器](scripts/render.py)。默认是 `gpt-image-2.6-sunburst`、`3840x2160`、`high`、`png`、`n=1`、`opaque`。竖图用 `2160x3840`。请求发送到 `https://api.openai.com/v1`，输出保留官方接口返回的原始文件字节和实测尺寸。[OpenAI 图像生成指南](https://developers.openai.com/api/docs/guides/image-generation)

从仓库根目录运行，项目的 `.env.private/.env.local` 提供 `OPENAI_API_KEY`。使用 WSL Linux 路径。项目内的视觉任务先读 [项目规则](../../../AGENTS.md) 及对应视觉子项目的规则，按任务情况复用 [visual-production](../visual-production/SKILL.md) 的提示词、参考职责、调用预算和审核约定。

1. 单幅沿用已有提示词，项目多格任务继续以 TaskSpec 为源。用 `--dry-run` 核对模型、尺寸、画质、实际参考图顺序和请求路径。参数和可选值见 [官方 API 参数](references/官方参数.md)。
2. 实际生成前向用户展示提示词绝对路径和实际参考清单，逐张说明职责和不继承项。无参考时明示纯文字生成。预检通过后，在已授权的张数和预算内使用 `--execute`。重复传 `--image` 会走编辑接口，`--mask` 作用于第一张引用图。
3. 用运行器回执登记实际模型、请求 ID、张数、输出路径和实测宽高。只有原始像素达到请求的 UHD 尺寸时才称该图为官方 4K。网络中断时用请求回执或服务端记录核对是否已有结果，再按原任务预算处理。

```bash
python3 .agents/skills/openai-4k/scripts/render.py --check-model

python3 .agents/skills/openai-4k/scripts/render.py \
  --prompt-file '/绝对路径/提示词.txt' --size 2160x3840 --dry-run

python3 .agents/skills/openai-4k/scripts/render.py \
  --prompt-file '/绝对路径/提示词.txt' --image '/绝对路径/编辑底图.png' \
  --size 3840x2160 --output-dir '/绝对路径/模型原图' --execute
```
