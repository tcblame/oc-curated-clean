#!/usr/bin/env bash
# ocgo：自动推进出图。每一轮开一个全新的 Codex 会话，只做一步，读写 04_制作/生产控制.md。
#
# 用法（在任何目录的终端里）：
#   ocgo                 接着干，直到需要你看图、需要你决定或全部完成才停
#   ocgo 看              只显示现在的状态和等你看的图，不开会话
#   ocgo <你的回复>      例如：ocgo 可以    ocgo "图2不对，裙子太长"   回复会存成证据，然后接着干
#
# 环境变量：OCGO_MAX_ROUNDS 单次最多跑几轮（默认 12）；OCGO_PROJECT 仅供测试换项目目录。
set -uo pipefail

PROJECT="${OCGO_PROJECT:-/home/tcbl/oc/OC_Twilight_Observer}"
PY=/home/tcbl/oc/OC_Twilight_Observer/.venv/bin/python
CONTROL="$PROJECT/04_制作/生产控制.md"
STEP_REL="04_制作/模板/自动推进单步.md"
LOG_DIR="$PROJECT/04_制作/日志/自动推进"
MAX_ROUNDS="${OCGO_MAX_ROUNDS:-12}"
FAIL_LIMIT=3

mkdir -p "$LOG_DIR"

status() { grep -m1 '^状态：' "$CONTROL" | sed 's/^状态：//; s/[[:space:]]*$//'; }

section() {
  # 打印控制文件里某个“## 标题”下面的内容
  awk -v name="## $1" '$0 == name {on=1; next} /^## / {on=0} on' "$CONTROL" | sed '/^[[:space:]]*$/d'
}

show() {
  echo "状态：$(status)"
  echo "── 当前一步 ──"
  section "当前一步"
  echo "── 等你看的图 ──"
  section "等你看的图"
  echo "控制文件：$CONTROL"
}

save_reply() {
  # 回复原话存成证据文件，写进“你的回复”，状态改回“进行中”
  local reply="$1" stamp evidence
  stamp="$(date +%Y%m%d_%H%M%S)"
  evidence="04_制作/日志/自动推进/回复_${stamp}.md"
  printf '# 用户回复（%s，经 ocgo 输入）\n\n用户原话：\n\n> %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$reply" > "$PROJECT/$evidence"
  "$PY" - "$CONTROL" "$reply" "$evidence" "$(date '+%Y-%m-%d %H:%M')" <<'PY'
import re, sys
from pathlib import Path
control, reply, evidence, when = Path(sys.argv[1]), sys.argv[2], sys.argv[3], sys.argv[4]
text = control.read_text(encoding="utf-8")
match = re.search(r"(^## 你的回复\n)(.*?)(?=^## )", text, flags=re.S | re.M)
if not match:
    sys.exit("控制文件缺少“## 你的回复”一节")
old = match.group(2).strip()
line = f"- {when}｜原话：{reply}｜证据：`{evidence}`"
body = line if old in ("", "（空）") else old + "\n" + line
text = text[:match.start(2)] + "\n" + body + "\n\n" + text[match.end(2):]
text = re.sub(r"^状态：.*$", "状态：进行中", text, count=1, flags=re.M)
control.write_text(text, encoding="utf-8")
PY
  echo "已记下你的回复：$reply"
}

if [[ $# -gt 0 ]]; then
  if [[ "$*" == "看" ]]; then
    show
    exit 0
  fi
  save_reply "$*"
fi

exec 9>"$LOG_DIR/.lock"
if ! flock -n 9; then
  echo "已经有一个 ocgo 在跑，等它结束再运行。"
  exit 1
fi

fails=0
stalls=0
for ((round = 1; round <= MAX_ROUNDS; round++)); do
  current="$(status)"
  case "$current" in
    等你看图*|需要你决定*|全部完成*)
      show
      echo
      echo "看完后用 ocgo <你的回复> 继续，例如：ocgo 可以"
      exit 0
      ;;
  esac
  stamp="$(date +%Y%m%d_%H%M%S)"
  log="$LOG_DIR/第${round}轮_${stamp}.log"
  last="$LOG_DIR/第${round}轮_${stamp}_结果.md"
  before="$(sha1sum "$CONTROL" | cut -d' ' -f1)"
  echo "[$(date +%H:%M)] 第 ${round} 轮开始：$(section '当前一步' | head -1)"
  codex exec --dangerously-bypass-approvals-and-sandbox -C "$PROJECT" -o "$last" \
    "读取并严格执行 ${STEP_REL}：本轮只做一步，更新 04_制作/生产控制.md 并提交后结束。" \
    > "$log" 2>&1 < /dev/null
  code=$?
  [[ -s "$last" ]] && sed 's/^/    /' "$last"
  if [[ $code -ne 0 ]]; then
    fails=$((fails + 1))
    echo "    这一轮出错（退出码 $code），日志：$log"
    if ((fails >= FAIL_LIMIT)); then
      echo "连续 ${FAIL_LIMIT} 轮出错，先停下。看上面的日志，或稍后再运行 ocgo。"
      exit 1
    fi
    sleep 30
    continue
  fi
  fails=0
  if [[ "$(sha1sum "$CONTROL" | cut -d' ' -f1)" == "$before" ]]; then
    stalls=$((stalls + 1))
    if ((stalls >= 2)); then
      echo "连续两轮控制文件没有变化，先停下。日志：$log"
      exit 1
    fi
  else
    stalls=0
  fi
done
echo "本次已跑满 ${MAX_ROUNDS} 轮，再运行 ocgo 会接着干。"
show
