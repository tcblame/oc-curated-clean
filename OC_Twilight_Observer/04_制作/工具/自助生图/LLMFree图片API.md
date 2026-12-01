# LLMFree GPT-Image-2.5-4K

这是一个显式选择的 OpenAI Images 兼容渠道，不改变项目默认的 AI-PAI TaskSpec 路线。工具文件是 `LLMFree直连生图.py`，渠道固定标记为 `6分4k生图`，计费倍率记录为 `1x`。

## 配置

把真实密钥只写进同目录且已被 Git 忽略的 `.env.private/.env.local`：

```dotenv
LLMFREE_API_KEY=替换为真实密钥
LLMFREE_BASE_URL=https://api.llmfree.work
LLMFREE_PROXY_URL=
```

工具会把根地址规范化为 `https://api.llmfree.work/v1`，不要把密钥写进 Prompt、任务 JSON、日志或 Git。`LLMFREE_PROXY_URL` 只有明确需要代理时才填写。

## AI/命令行调用

工具支持 `generate`、`edit`、`generate-batch` 三种 imagegen 风格的命令；旧的“不带子命令”写法仍然兼容，默认等价于 `generate`。使用项目解释器，Prompt 可以直接传入、放在文件里，或作为位置参数：

```bash
/home/tcbl/oc/OC_Twilight_Observer/.venv/bin/python \
  'OC_Twilight_Observer/04_制作/工具/自助生图/LLMFree直连生图.py' \
  --prompt '一张干净的角色概念设定图，白色背景，三视图布局' \
  --output '临时文件/llmfree/角色设定.png'
```

默认会把 Prompt 编译成带标签的结构，帮助模型区分用途、主体、场景、构图和限制条件。可以通过命令行补充这些字段：

```bash
.../LLMFree直连生图.py generate \
  --prompt '一张角色概念图' \
  --use-case 'story character sheet' \
  --scene '纯白背景' --subject '短发探险者' \
  --style 'clean editorial concept art' \
  --composition '正面全身，留出四周安全边距' \
  --lighting '柔和均匀光' --palette '蓝灰与暖金' \
  --constraints '不要水印，不要额外人物'
```

如果需要完全原样发送 Prompt，使用 `--no-augment`。`--text` 会标记为必须逐字保留的文字，`--negative` 会编译为 `Avoid` 条件；工具不会自行补写用户没有提供的事实。

执行前可以离线检查请求，不使用密钥也不会联网：

```bash
/home/tcbl/oc/OC_Twilight_Observer/.venv/bin/python \
  'OC_Twilight_Observer/04_制作/工具/自助生图/LLMFree直连生图.py' \
  --prompt-file '提示词.txt' --dry-run
```

`--dry-run` 只打印脱敏后的结构化请求，不使用密钥、不联网、不写图片；编辑命令也可以这样检查参数：

```bash
.../LLMFree直连生图.py edit \
  --prompt '只替换背景' --image '临时文件/参考图.png' \
  --mask '临时文件/mask.png' --input-fidelity high --dry-run
```

默认请求 `model=GPT-Image-2.5-4K`、`size=auto`、`quality=high`、`n=1`。`4K` 是渠道和模型标识；最终是否得到 4K 像素必须以下载图片的真实宽高为准。模型固定为这个渠道的 4K 模型，不能通过 `--model` 切换。

## 编辑、输出和安全保护

编辑时传一个或多个 `--image`，工具会切换到 `/v1/images/edits`。`--mask` 只接受项目目录内、带 alpha 通道、且与第一张参考图同尺寸的 PNG；`--input-fidelity low|high` 只用于编辑请求。

默认不覆盖已有文件。需要覆盖时显式传 `--force`；`--out` 是 `--output` 的 imagegen 风格别名，`--out-dir` 可把结果集中写入指定项目目录。`n>1` 时会自动追加 `_001`、`_002` 等序号。下载结果会校验 HTTPS、Content-Type、图片格式、尺寸和损坏情况，输出和参考图都不能越出项目目录。

模型原图可以同时生成一个本地派生尺寸，模型原图和派生图会分别记录：

```bash
.../LLMFree直连生图.py generate \
  --prompt '...' --out '临时文件/llmfree/hero.png' \
  --downscale-max-dim 1600 --downscale-suffix '-web' \
  --downscale-format webp
```

这一步只是本地确定性缩放，不是再次调用模型，也不应把派生图称为模型原图。

## 批量生成

`generate-batch` 读取 JSONL，每行可以是纯 Prompt 字符串，也可以是带覆盖参数的对象：

```json
"第一张图"
{"prompt":"第二张图","size":"16:9","quality":"high","out":"wide.png"}
```

调用示例：

```bash
.../LLMFree直连生图.py generate-batch \
  --input 'jobs.jsonl' --out-dir '临时文件/llmfree/batch' \
  --concurrency 2
```

批量任务最多 500 行，并发范围为 1–25，默认并发为 1。`--fail-fast` 在首个失败后停止等待尚未开始的任务；`--max-attempts` 默认是 1。重试默认关闭，只有同时传入 `--retry-transient` 时，才会对 408、409、425、429 和 5xx 响应使用指数退避重试。网络请求超时不会自动重试，因为远端可能已经扣费而本地无法确认结果。

## 与 `imagegen` skill 的边界

本工具补齐了 imagegen skill 适合作为 AI 可调用命令的部分：统一的 `generate`/`edit`/`generate-batch` 入口、结构化 Prompt 字段、编辑 mask 与输入保真度、JSONL 批量、并发、显式重试、覆盖保护、输出目录和 downscale 派生记录。

仍然有意保留差异：imagegen skill 的默认 OpenAI 客户端、模型选择、内置参考图策略、自动输出命名、远端任务治理和服务商通用能力不能直接照搬到这个 LLMFree 渠道。这里固定 `GPT-Image-2.5-4K`、`6分4k生图`、`1x`，只走 `https://api.llmfree.work/v1`，并继续保持项目默认 AI-PAI TaskSpec 路线不被替换。这个脚本是显式的直连适配器，不是对 imagegen skill 的重命名或隐式切换。

工具同时兼容 `data[].url` 和 `data[].b64_json`，会拒绝不安全的结果 URL、重定向、非图片响应、损坏图片和项目目录外的输出/参考图。成功时最后输出的每一行是实际落盘图片的绝对路径。
