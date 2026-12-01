"""本轮两页 Responses 试修；只复用官方工具凭据，不改变生产默认入口。"""
import argparse
import base64
import datetime as dt
import hashlib
import importlib.util
import io
import json
from pathlib import Path

import httpx
from PIL import Image

TASK = Path(__file__).resolve().parent
ROOT = TASK.parents[3]
FACTS = ROOT / "OC_Twilight_Observer/02_故事/每日DS短篇_20261126/01_还差一针/原生调用事实.jsonl"


def now():
    return dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).isoformat()


def write(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def append_fact(value):
    with FACTS.open("a", encoding="utf-8") as file:
        file.write(json.dumps(value, ensure_ascii=False) + "\n")


def strip_image_data(value):
    if isinstance(value, dict):
        return {k: ({"omitted_image_base64": True, "characters": len(v)}
                    if k == "result" and isinstance(v, str) else strip_image_data(v))
                for k, v in value.items()}
    if isinstance(value, list):
        return [strip_image_data(v) for v in value]
    return value


def main():
    global TASK
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("image_id", choices=["DS20261126-01-P07", "DS20261126-01-P08"])
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--resume", action="store_true", help="只取回已有 response，不创建新请求")
    parser.add_argument("--plan", type=Path, help="使用已确认的新生成预检，不改旧请求记录")
    args = parser.parse_args()
    plan_path = args.plan.resolve() if args.plan else TASK / "试修预检.json"
    TASK = plan_path.parent
    plan = json.loads(plan_path.read_text())
    item = next(x for x in plan["items"] if x["image_id"] == args.image_id)
    call_dir = TASK / args.image_id
    prompt = Path(item["prompt_path"]).read_text(encoding="utf-8")
    common_path = Path(plan.get("common_prompt_path", TASK / "共用编辑规则.txt"))
    common = common_path.read_text(encoding="utf-8")
    references = item["references"]
    action = plan.get("action", "edit")
    cache_enabled = plan.get("cache_enabled", True)
    if action == "generate" and any(ref["role"] == "edit-target" for ref in references):
        raise ValueError("从头生成不得混入错误页或任何 edit-target。")
    for ref in references:
        st = Path(ref["path"]).stat()
        if st.st_size != ref["bytes"] or st.st_mtime_ns != ref["mtime_ns"]:
            raise ValueError("参考图身份已变化，请先核对预检；未创建请求。")
    public_request = {"endpoint": plan["endpoint"], "model": plan["main_model"],
                      "image_model": plan["image_model"], "size": plan["size"],
                      "quality": plan["quality"], "references": references,
                      "common_prompt_path": str(common_path),
                      "prompt_path": item["prompt_path"], "action": action,
                      "max_tool_calls": 1, "stream": True, "store": True}
    if cache_enabled:
        public_request.update(prompt_cache_options={"mode": "explicit", "ttl": "30m"},
                              prompt_cache_key="oc-shared-hand-repair-20261201",
                              cache_boundary="共用规则与完整图1之后，图2之前")
    if not args.execute and not args.resume:
        print(json.dumps(public_request, ensure_ascii=False))
        return

    progress_path = call_dir / "在途状态.json"
    if args.resume:
        progress = json.loads(progress_path.read_text())
        if not progress.get("response_id"):
            raise ValueError("没有可恢复的 response_id；禁止盲目重发。")
        fact = json.loads((call_dir / "实发started.json").read_text())
    else:
        if progress_path.exists():
            raise ValueError("此页已有调用状态；禁止重复创建，请核对或 --resume。")
        rows = [json.loads(line) for line in FACTS.read_text().splitlines() if line.strip()]
        if sum(r.get("transport") == "openai-official-responses" and r.get("state") == "started"
               and r.get("trial_id") == TASK.name for r in rows) >= 2:
            raise ValueError("本轮两次请求额度已用完。")
        used = max((r.get("attempt", 0) for r in rows if r.get("target_id") == args.image_id), default=0)
        if used >= 20:
            raise ValueError("该 image_id 累计二十次额度已用完。")
        call_dir.mkdir(exist_ok=True)
        write(call_dir / "拟发请求.json", public_request)
        fact = {"task_id": args.image_id, "target_id": args.image_id, "budget_id": args.image_id,
                "story_id": "DS20261126-01", "attempt": used + 1, "target_kind": "comic",
                "route": "MODEL_FULL_PAGE", "image_version": item["version"],
                "tool": "OpenAI Responses API image_generation", "transport": "openai-official-responses",
                "trial_id": TASK.name, "prompt_use": "repair", "execution": "user_authorized_two_page_trial",
                "prompt_path": item["prompt_path"], "common_prompt_path": str(common_path),
                "prompt_sha256": hashlib.sha256((common + "\n" + prompt).encode()).hexdigest(),
                "ordered_references": references, "state": "started", "started_at": now(),
                "model": plan["image_model"], "main_model": plan["main_model"],
                "request_size": plan["size"], "review_round": item.get("presentation_round", 1),
                "review_batch_id": item.get("presentation_id", args.image_id + "-PRESENTATION-20261201A"),
                "action": action,
                "baseline_version": item["baseline_version"],
                "authorization_evidence": str(TASK / "本轮用户授权.txt")}
        write(call_dir / "实发started.json", fact)
        append_fact(fact)
        progress = {"state": "started", "started_at": fact["started_at"], "response_id": None}
        write(progress_path, progress)

    spec = importlib.util.spec_from_file_location("official_render", ROOT / ".agents/skills/openai-4k/scripts/render.py")
    official = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(official)
    headers = {"Authorization": "Bearer " + official.read_key(), "Content-Type": "application/json"}
    outputs = []
    seen = set()

    def save_image(call):
        if call.get("type") != "image_generation_call" or not isinstance(call.get("result"), str):
            return
        if call["id"] in seen:
            return
        seen.add(call["id"])
        data = base64.b64decode(call["result"], validate=True)
        with Image.open(io.BytesIO(data)) as im:
            size = list(im.size)
            if im.format != "PNG":
                raise ValueError("接口返回格式不是 PNG，未伪装扩展名。")
            im.verify()
        output = Path(item["output_path"])
        output.parent.mkdir(parents=True, exist_ok=True)
        if output.exists() and output.read_bytes() != data:
            raise ValueError("已有不同输出，禁止覆盖。")
        output.write_bytes(data)
        st = output.stat()
        outputs.append({"path": str(output), "size": size, "bytes": len(data),
                        "mtime_ns": st.st_mtime_ns, "sha256": hashlib.sha256(data).hexdigest(),
                        "image_call_id": call["id"], "model_returned": call.get("model"),
                        "image_usage_returned": call.get("usage")})

    response = None
    try:
        with httpx.Client(headers=headers, timeout=httpx.Timeout(600, connect=30), follow_redirects=False) as client:
            if args.resume:
                r = client.get(plan["endpoint"] + "/" + progress["response_id"])
                r.raise_for_status()
                response = r.json()
            else:
                def image_block(ref):
                    encoded = base64.b64encode(Path(ref["path"]).read_bytes()).decode("ascii")
                    return {"type": "input_image", "image_url": "data:image/png;base64," + encoded, "detail": "high"}
                payload = {"model": plan["main_model"], "stream": True, "store": True,
                           "reasoning": {"effort": "low"}, "max_output_tokens": 8192,
                           "input": [{"role": "developer", "content": common},
                                     {"role": "user", "content": [image_block(references[0]),
                                       {"type": "input_text", "text": "图1是完整未央身份参考，只继承身份，不继承服装和白底版式。",
                                        "prompt_cache_breakpoint": {"mode": "explicit"}}]},
                                     {"role": "user", "content": [image_block(references[1]),
                                       {"type": "input_text", "text": prompt}]}],
                           "tools": [{"type": "image_generation", "model": plan["image_model"],
                                      "size": plan["size"], "quality": plan["quality"],
                                      "output_format": "png", "background": "opaque", "action": action}],
                           "tool_choice": {"type": "image_generation"}, "max_tool_calls": 1,
                           "parallel_tool_calls": False}
                if cache_enabled:
                    payload.update(prompt_cache_key=public_request["prompt_cache_key"],
                                   prompt_cache_options=public_request["prompt_cache_options"])
                if action == "generate":
                    payload["input"] = [{"role": "developer", "content": common},
                                        {"role": "user", "content": [*[image_block(ref) for ref in references],
                                          {"type": "input_text", "text": prompt}]}]
                with client.stream("POST", plan["endpoint"], json=payload) as r:
                    progress["request_id"] = r.headers.get("x-request-id")
                    write(progress_path, progress)
                    if r.status_code != 200:
                        raw = json.loads(r.read())
                        error = raw.get("error", {})
                        write(call_dir / "接口错误.json", {"http_status": r.status_code,
                              "code": error.get("code"), "type": error.get("type"),
                              "message": str(error.get("message", ""))[:600],
                              "param": error.get("param"), "request_id": progress["request_id"]})
                        raise ValueError("官方 Responses 返回 HTTP " + str(r.status_code) + "，详见接口错误.json")
                    for line in r.iter_lines():
                        if not line.startswith("data: ") or line == "data: [DONE]":
                            continue
                        event = json.loads(line[6:])
                        kind = event.get("type", "")
                        if kind == "response.created":
                            progress["response_id"] = event["response"]["id"]
                            write(progress_path, progress)
                            print(json.dumps(progress, ensure_ascii=False), flush=True)
                        elif kind == "response.output_item.done":
                            save_image(event["item"])
                        elif kind in ("response.completed", "response.failed", "response.incomplete"):
                            response = event["response"]
            if response is None:
                raise ValueError("流结束但缺少终态；凭已有 response_id 恢复，不得重发。")
            write(call_dir / "Responses回执_已省略图片编码.json", strip_image_data(response))
            for output in response.get("output", []):
                save_image(output)
            if response.get("status") != "completed" or len(outputs) != 1:
                raise ValueError("请求尚未完整返回恰好一张图；核对回执后再恢复。")
        terminal = {**fact, "state": "completed", "completed_at": now(),
                    "response_id": response.get("id"), "request_id": progress.get("request_id"),
                    "usage": response.get("usage"), "outputs": outputs,
                    "tool_receipt": str(call_dir / "Responses回执_已省略图片编码.json"),
                    "output_path_or_error": outputs[0]["path"], "dimensions": outputs[0]["size"],
                    "sha256": outputs[0]["sha256"], "bytes": outputs[0]["bytes"],
                    "size_matches": outputs[0]["size"] == [1024, 1536],
                    "image_cache_status": "not_verifiable_from_response_usage_user_checks_billing",
                    "user_acceptance": "pending", "visual_review": "pending"}
        write(call_dir / "实发终态.json", terminal)
        append_fact(terminal)
        write(progress_path, {**progress, "state": "completed", "completed_at": terminal["completed_at"]})
        print(json.dumps({k: terminal[k] for k in ("state", "attempt", "response_id", "request_id", "usage", "outputs")}, ensure_ascii=False))
        print(outputs[0]["path"])
    except Exception as error:
        state = "failed" if (call_dir / "接口错误.json").exists() else "needs_reconciliation"
        progress.update(state=state, observed_at=now(), error=str(error)[:600])
        write(progress_path, progress)
        failed = {**fact, **progress, "output_path_or_error": progress["error"],
                  "tool_receipt": str(call_dir / "接口错误.json") if state == "failed" else str(progress_path)}
        write(call_dir / "实发终态.json", failed)
        append_fact(failed)
        print(json.dumps(progress, ensure_ascii=False))
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
