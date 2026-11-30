#!/usr/bin/env python3
"""74页原像素重审整合：默认只写dry-run；--apply仅登记，始终不拷贝或发布图片。

用法：python3 整合清单重审.py [--image-id ID ...] [--issue-decisions decisions.json] [--apply]
decisions格式（不得把dry-run的候选匹配当作已核实结论）：
  {"blocking_reassessments": {"image_id": {"原轮号": {"issue_id": declaration}}},
   "historical_issue_reassessments": {"image_id": {"issue_id": declaration}}}
declaration采用现行门禁的policy_version/severity/verified_version/verified_sha256/
evidence/reader_impact/source_check_indices/followup_check_indices/object_anchor/
object_match_reason。每项须人工核实同对象，不能只引整体pass。原始报告不改写。
旧登记项另可逐条引用registered_main_group：须核对唯一membership、原约束、实际中性输入、
不可变完整主复核的具体组观察和逐条阅读影响，不给未登记的新失败使用。
主复核可用--main-review-dir提供独立实读文件；不从Dot报告生成主复核。
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import copy
from datetime import datetime, timezone
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

BASE = Path(__file__).resolve().parent
ROOT = BASE.parents[3]
MANIFEST_REL = "OC_Twilight_Observer/04_制作/漫画生产清单.json"
FROZEN = Path("/mnt/c/Users/15875/.codex/visualizations/2026/11/30/01a22ae8-ca12-7771-949e-750ddb72c01b/74页重审_20261130/冻结74页清单.json")
AUTHORIZED_AT = "2026-11-30T06:10:20.821Z"
POLICY = "reader-impact-v1"
AUTH_EVIDENCE = "OC_Twilight_Observer/04_制作/日志/20261130_阅读影响标准重审/任务与授权.json"
OBJECTS = ("马尾", "星饰", "气泡", "尾尖", "对白", "对话", "袖口", "扣子", "白衫", "衬衫", "校服",
           "鞋袜", "袜子", "筷子", "汤碗", "碗口", "餐盒", "书包", "伞柄", "透明伞", "红薯", "手机",
           "纸箱", "台阶", "绿棚", "洗衣机", "水杯", "纸巾", "便签", "借书卡", "黑板", "擦痕",
           "右手", "左手", "手指", "脚踝", "衣袖", "外套", "门口", "窗户", "推车", "屏幕")
PROP_GROUPS = (
    ("sewing_box", "针线盒", r"针线盒|铁盒|铁制.{0,3}盒|小铁盒"),
    ("scissors", "剪刀", r"剪刀|剪子|剪尖"),
    ("cat", "三花猫", r"三花|猫背|猫尾|猫.{0,3}[蹭摸]"),
    ("sewing", "待修白衬衫、袖扣与针线", r"袖[口扣]|[扣针]眼|松线|线圈|线尾|线头|白线|穿针|稳针|送针|补针|针尖|白衫|白衬[衣衫]|合唱衬衫|布[面背底边]"),
    ("sweet_potato", "红薯", r"红薯|薯皮|剥皮.{0,4}半份"),
    ("orange", "橘子、橘袋与果皮", r"橘子|橘袋|橘|交橘|果皮|同一缕皮|掠过.*皮|捡起.*皮"),
    ("umbrella", "雨伞", r"雨伞|伞[柄面沿轴把尖]|透明伞|[撑举递握持收]伞|同一.{0,2}伞|伞的|的伞|甩干.{0,3}伞|筒柄|腕绳"),
    ("wet_clothes", "淋湿衣袖、裤腿与鞋袜", r"湿[衣袖肩鞋痕]|[袖肩鞋袜踝].{0,6}[湿淋]|裤腿|后跟|创可贴|贴片|脱鞋|穿鞋|卷边|鞋袋|赤脚|露雨|湿印|右袖|灰白平底|备用鞋|足背"),
    ("schoolbag", "背包与侧兜内物件", r"书包|包带|防水包|背包|包[款型体口]|侧兜|挎包|原包|原袋|同一.{0,5}[包袋]|画夹|文件夹|自己的包|两人的包|朋友.{0,3}包|深包|浅包|原来的包|拉链"),
    ("bag", "袋中物件", r"塑料袋|鞋袋|纸袋|袋口|袋内|袋中|扎好的袋|扎口袋"),
    ("tableware", "碗筷、餐盒与用餐动作", r"碗|筷|餐盒|馄饨|[残露凉热]汤|汤面|锅|灶|打包盒|盖子|[找圆扣盒]盖|盖缘|圆盒|凉水|水流|红阀|龙头|热水"),
    ("drinks", "饮料瓶与交接", r"汽水|可乐|奶瓶|两瓶|瓶[身口盖颈]|同一瓶|旋盖|酸奶|尝味|吸管|水杯|垃圾桶"),
    ("pens", "两支笔与持笔动作", r"两支笔|淡紫.{0,6}米白|笔[杆尖帽]|圆珠笔|握.{0,4}笔|签收笔"),
    ("parcel", "包裹、糖果与取件交付", r"包裹|取件|快递|异常件|取件码|糖盒|奶糖|糖纸|剥糖|甜饼|裸糖|糖.{0,10}[递嘴掌]|同一袋|分一半|剥好一颗"),
    ("book", "书、借书卡与页边笔记", r"借书卡|[书卡]折角|折角|卡[片角面]|同本书|书[本页脊角]|原书|放书|封板|章节|铅笔|边注|评语|下划线|小勾|便签|书签|翻[书页]|黑洞章|旧戳|圆章|日期戳|压印"),
    ("laundry", "洗衣机、衣物与洗衣篮", r"洗衣|机门|滚筒|空筒|衣[篮筐]|衣物|取衣|晾衣|洗涤|脱水|篮子|[蓝奶]白篮|蓝灰篮|空袖|机顶|洗液|新轮|洗程|二十七分钟|同一台机器|挂具"),
    ("phone", "手机、录音设备与屏幕状态", r"手机|屏幕|[持握放看掏]机|裤兜|口袋|照片|截图|相册|删除|备份|聊天|微信|导航|九宫格|录音|播放|进度|暂停|耳机|双竖杠|音轨|总时长|消息|蓝尾|设备.*出声"),
    ("watch", "腕表与显示时间", r"腕表|表盘|同腕表|6:40"),
    ("snack", "零食、糖果与冰淇淋", r"牛肉干|零食|封袋|包装|面包|布丁|巧克力|面渣|面袋|糖杆|糖球|抿嘴|焦糖|香草杯|冰柜|袋子.{0,5}口部|咽下"),
    ("stationery", "标签、画纸与文具", r"标签|橡皮|梧桐叶|叶画|木面|压纸|纸上字|字头|书写"),
    ("blackboard", "黑板、通知与清理道具", r"黑板|粉笔|板擦|擦痕|板面|擦[字板]|扫把|抹布|值日|板[角框]|通知|落款|笔迹|磁铁|纸片|水光|提桶|同一张纸|抽片|白板|绿板"),
    ("cart", "推车、把手与车轮", r"推车|折叠车|车[轮斗架把首]|前轮|后轮|轮面|轮向|把手|横把|高平台.*车|空车|绑绳"),
    ("boxes", "搬运纸箱", r"纸箱|箱[子体面底角]|三箱|小箱|中箱|扁箱|托一箱|放下两箱|三只.{0,6}箱|包装箱|豆角|红袋"),
    ("stairs", "巷道高低与台阶", r"台阶|阶[沿面梯]|[七八]级|踏面|上平台|高平台|低巷|绿.{0,2}棚|下行|上行|高低|落差"),
    ("furniture", "桌椅及人物位置", r"桌[面边脚腿角]|椅[子背脚]|凳子|座位|换座|坐位|椅垫|地垫|空台面|工作台"),
    ("window", "窗户、窗帘与光照", r"窗[户帘边台]|阳光|光[线斑]|半尺|晒|阴影|格光"),
    ("traffic_light", "路口、灯光与时段", r"红转绿|绿灯|红灯|路灯|灯箱|斑马线|连续.{0,4}时段|同一时段|时段"),
    ("scene", "门口、场景与转场", r"门[口边外框槛锁牌]|走廊|楼梯|小卖部|裁缝铺|校[门墙]|巷[子道]|柜[台门]|店内|墙[面边根]|方向|位置|同框|前景|后景|街[沿口]|街、巷|临街|下楼|出口"),
)


def read(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def relative(root, path):
    path = Path(path).resolve()
    return path.relative_to(root).as_posix() if path.is_relative_to(root) else str(path)


def identity(record, prefix="image"):
    return record.get(prefix + "_version"), record.get(prefix + "_sha256")


def load_gate(root):
    folder = root / "OC_Twilight_Observer/04_制作/工具"
    sys.path.insert(0, str(folder))
    spec = importlib.util.spec_from_file_location("rereview_manifest_gate", folder / "漫画生产清单.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def trace_input_errors(root, trace, card):
    """核对实际附件数与事前登记，不把补充诊断图冒充第二次整页审核。"""
    errors = []
    diagnostics = trace.get("registered_diagnostic_inputs", [])
    references = trace.get("registered_approved_reference_inputs", [])
    supplementary = diagnostics + references
    inputs = trace.get("image_inputs", [])
    method = ("one_full_original_plus_approved_identity_reference" if references else
              "one_full_original_plus_registered_diagnostic_crop" if diagnostics else
              "single_initial_original_image_attachment")
    if len(supplementary) > 1 or len(inputs) != 1 + len(supplementary) or trace.get("read_method") != method:
        return ["实际图像附件数/登记用途不匹配"]
    if (trace.get("image_id") != card["image_id"] or identity(trace) != (card["version"], card["image_sha256"])
            or trace.get("actual_image_path") != card["image_path"]):
        errors.append("第一附件未绑定冻结完整原图")
    if (not inputs or any(type(x.get("encoded_chars")) is not int for x in inputs)
            or sum(x.get("encoded_chars", 0) for x in inputs) >= 6 * 1024 * 1024):
        errors.append("缺少实际附件长度或超过6MiB图像输入预算")
    if not trace.get("models") or any(m != {"model": "gpt-6-luna", "effort": "max"} for m in trace["models"]):
        errors.append("实际审核模型或推理档位凭据不匹配")
    for detail in supplementary:
        p = Path(detail.get("path", ""))
        if not p.is_file() or (p.stat().st_size, p.stat().st_mtime_ns) != (detail.get("bytes"), detail.get("mtime_ns")):
            errors.append("补充图路径/大小/mtime与登记不符")
    if diagnostics:
        registration = root / relative(ROOT, BASE) / "后续完整确认诊断裁切登记.json"
        rows = read(registration).get("IMAGE_READ_REGISTER", []) if registration.is_file() else []
        for detail in diagnostics:
            if (detail.get("source_sha256") != card["image_sha256"]
                    or detail.get("role") != "read_only_diagnostic_never_generation_reference_or_final"
                    or not any(r.get("image_id") == card["image_id"] and r.get("image_version") == card["version"]
                               and all(r.get(k) == v for k, v in detail.items()) for r in rows)):
                errors.append("诊断裁切缺少同源、同版事前登记")
    if references:
        registration = root / relative(ROOT, BASE) / "补齐依据与新增五页主复核预检.json"
        rows = read(registration).get("IMAGE_READ_REGISTER", []) if registration.is_file() else []
        for detail in references:
            source = Path(detail.get("approved_original_path", ""))
            if (detail.get("role") != "approved_identity_reference_complete_content_preview"
                    or not source.is_file()
                    or (source.stat().st_size, source.stat().st_mtime_ns) !=
                       (detail.get("approved_original_bytes"), detail.get("approved_original_mtime_ns"))
                    or not any(r.get("image_id") == card["image_id"] and detail in
                               r.get("approved_reference_inputs_once_for_this_owner", []) for r in rows)):
                errors.append("批准身份参考缺少事前登记或源身份已变")
    return errors


def records(image, field):
    """dot字段是现行记录；legacy只在缺轮时补原证据，冲突不静默覆盖。"""
    result = [(r, field + f"/{n}") for n, r in enumerate(image.get(field, []))]
    if field == "dot_reviews":
        occupied = {(r.get("batch_id"), r.get("round")) for r, _ in result}
        for key, rows in image.items():
            if not key.startswith("legacy") or not isinstance(rows, list):
                continue
            for n, record in enumerate(rows):
                if (isinstance(record, dict) and record.get("batch_id") and record.get("round")
                        and record.get("opened_image") is True
                        and (record.get("batch_id"), record.get("round")) not in occupied):
                    result.append((record, key + f"/{n}"))
                    occupied.add((record.get("batch_id"), record.get("round")))
    return result


def source_lineage(frozen_image, current, card, commit, gate):
    want = card["version"], card["image_sha256"]
    rr, rp = records(frozen_image, "dot_reviews"), records(frozen_image, "dot_repairs")
    # 找实际产出此像素的方案；单纯对旧图读一次的takeover记录不能清零原方案的五轮。
    producers = [(r, pointer) for r, pointer in rp if r.get("action") == "repaired"
                 and r.get("target") == "image" and identity(r, "output") == want]
    if not producers:
        return None, {"errors": ["冻结提交没有绑定冻结像素的实际改图来源；不造空源批次"]}
    producer, producer_pointer = max(producers, key=lambda pair: gate.review_time(pair[0].get("completed_at"))
                                     or datetime.min.replace(tzinfo=timezone.utc))
    bid = producer["batch_id"]
    reviews = sorted([(r, p) for r, p in rr if r.get("batch_id") == bid], key=lambda pair: pair[0].get("round", 0))
    repairs = sorted([(r, p) for r, p in rp if r.get("batch_id") == bid], key=lambda pair: pair[0].get("round", 0))
    objects = [(frozen_image.get("review_batch") or {}, "review_batch")]
    objects += [(b, f"review_batch_history/{n}") for n, b in enumerate(frozen_image.get("review_batch_history", []))]
    objects = [(b, p) for b, p in objects if b.get("batch_id") == bid]
    errors = []
    if len(objects) > 1:
        errors.append("冻结提交包含重复源batch对象，须人工核对")
    nums = [r.get("round") for r, _ in reviews]
    if not nums or nums != list(range(1, len(nums) + 1)):
        errors.append("源批次真实审核轮次不完整或重复")
    fixes = {r.get("round"): r for r, _ in repairs}
    if len(fixes) != len(repairs) or any(type(n) is not int or n not in nums for n in fixes):
        errors.append("源批次返修轮次冲突或没有对应审核")
    start = identity(reviews[0][0]) if reviews else (None, None)
    end = start
    for review, _ in reviews:
        if identity(review) != end:
            errors.append(f"源第{review.get('round')}轮不接上一实际输出")
        fix = fixes.get(review.get("round"))
        if fix:
            if identity(fix, "input") != identity(review) or fix.get("review_evidence") != review.get("evidence"):
                errors.append(f"源第{review.get('round')}轮返修没有绑定实际输入和审图证据")
            end = identity(fix, "output")
        else:
            end = identity(review)
            if review is not reviews[-1][0]:
                errors.append("源批次中间轮缺少返修/无需修复记录")
    if end != want:
        errors.append("冻结提交的实际源批次末态不是冻结像素，不能回写其历史")
    budgets = {r.get("budget_id") for r, _ in repairs if r.get("action") == "repaired" and r.get("budget_id")}
    budgets.update(b.get("budget_id") for b, _ in objects if b.get("budget_id"))
    if len(budgets) != 1:
        errors.append("真实源批次的预算ID缺失或冲突")
    budget = next(iter(budgets)) if len(budgets) == 1 else None
    source = copy.deepcopy(objects[0][0]) if len(objects) == 1 else {
        "batch_id": bid, "image_id": card["image_id"], "execution_mode": "continuous_review_repair",
        "status": "historical_records_reconstructed", "current_round": max(nums, default=0),
        "start_image_version": start[0], "start_image_sha256": start[1], "budget_id": budget,
        "image_version": end[0], "image_sha256": end[1],
    }
    if identity(source) != want:
        errors.append("真实源对象身份不符；不修改旧对象来迎合冻结图")
    # 同一源方案冻结后发生的真实返修也计入，绝不按旧快照回退用量。
    all_fixes = [r for r in current.get("dot_repairs", []) if r.get("batch_id") == bid]
    used = sum(r.get("action") == "repaired" for r in all_fixes)
    pointers = {"producer": producer_pointer,
                "reviews": [{"pointer": p, "round": r.get("round"), "evidence": r.get("evidence")}
                            for r, p in reviews],
                "repairs": [{"pointer": p, "round": r.get("round"), "action": r.get("action"),
                             "evidence": r.get("evidence")} for r, p in repairs]}
    if not objects:
        source["reconstruction_provenance"] = {"source_commit": commit, "manifest": MANIFEST_REL,
                                                "method": "actual_nonempty_review_repair_chain", **pointers}
    return source, {"errors": errors, "source_batch_id": bid, "source_commit": commit,
                    "source_object": objects[0][1] if len(objects) == 1 else "reconstructed_from_actual_records",
                    "frozen_repairs_used": sum(r.get("action") == "repaired" for r, _ in repairs),
                    "repairs_used_in_current_manifest": used,
                    "legal_repair_rounds_remaining_in_source": max(0, gate.MAX_REPAIR_ROUND - max(nums, default=0)),
                    "budget_id": budget, "evidence": pointers,
                    "later_source_records_preserved": len(all_fixes) > len(repairs)}


def budget_lineage(root, image, source):
    filename = image.get("native_budget_source")
    if not filename or not (root / filename).is_file():
        return {"errors": ["缺少现行图位预算来源"], "source_batch_budget_id": source.get("budget_id")}
    book = read(root / filename)
    page_budget = (book.get("images") or {}).get(image["image_id"], {})
    fact_path = book.get("request_fact_source")
    started = {}
    terminal = set()
    if fact_path and (root / fact_path).is_file():
        for number, line in enumerate((root / fact_path).read_text(encoding="utf-8").splitlines(), 1):
            if not line.strip():
                continue
            row = json.loads(line)
            ref = row.get("budget_id"), row.get("attempt")
            if row.get("state") == "started" and row.get("target_id") == image["image_id"]:
                started[ref] = number
            elif row.get("state") in {"completed", "failed", "cancelled"}:
                terminal.add(ref)
    legacy = {(r.get("budget_id"), r.get("attempt")) for r in page_budget.get("legacy_request_refs", [])}
    refs = set(started) | legacy
    return {"errors": [] if page_budget.get("budget_id") == image.get("budget_id") else ["图位预算ID与现行预算账不符"],
            "source_batch_budget_id": source.get("budget_id"), "current_image_budget_id": image.get("budget_id"),
            "native_budget_source": filename, "fact_source": fact_path, "registered_requests_used": len(refs),
            "registered_started_refs": [{"budget_id": b, "attempt": a, "fact_line": started.get((b, a))}
                                        for b, a in sorted(refs, key=str)],
            "started_without_registered_terminal": [{"budget_id": b, "attempt": a} for b, a in sorted(set(started) - terminal, key=str)],
            "counter_scope": "repository_fact_source_only; merge other in-flight sources before any generation",
            "treatment": "只读重审沿用真实源方案预算ID；图位budget_id、旧story级事实、当前单图计数全部保留，不新增调用不清零"}


def load_reports(root, reviews_dir, card, gate):
    rows, errors = [], []
    for folder in sorted(reviews_dir.glob("第*轮")):
        match = re.fullmatch(r"第(\d+)轮", folder.name)
        path = folder / (card["image_id"] + ".json")
        if not match or not path.is_file():
            continue
        record = read(path)
        n = int(match[1])
        prefix = f"第{n}轮"
        if (record.get("image_id") != card["image_id"] or identity(record) != (card["version"], card["image_sha256"])
                or record.get("policy_version") != POLICY or record.get("round") != n
                or record.get("batch_id") != f"READERIMPACT-20261130:{card['image_id']}"):
            errors.append(prefix + "：报告不对应本冻结图、轮次或重审批次")
        errors += [prefix + "：" + e for e in gate.critical_review_errors(record) + gate.context_errors(record, batch_read=True)]
        at = gate.review_time(record.get("reviewed_at"))
        if at is None or at < gate.review_time(AUTHORIZED_AT):
            errors.append(prefix + "：审核必须发生在本次明确授权之后")
        if (record.get("evidence") != relative(root, path) or record.get("opened_image") is not True
                or not record.get("observations") or record.get("actual_reader") != record.get("context_id")):
            errors.append(prefix + "：缺少本次真实完整实读绑定")
        trace_path = (root / str(record.get("context_evidence", ""))).resolve()
        if not trace_path.is_relative_to(root) or not trace_path.is_file():
            errors.append(prefix + "：读图凭据必须在工作树内真实可读")
        else:
            trace = read(trace_path)
            if (trace.get("session_meta", {}).get("id") != record.get("context_id")
                    or trace_input_errors(root, trace, card)
                    or not trace.get("models") or any(m != {"model": "gpt-6-luna", "effort": "max"} for m in trace["models"])):
                errors.append(prefix + "：原图/登记补图/身份/Luna Max凭据不匹配")
        rows.append(record)
    rows.sort(key=lambda r: r.get("round", 0))
    if [r.get("round") for r in rows] != list(range(1, len(rows) + 1)):
        errors.append("真实重审报告轮次不连续；缺失轮不能省略")
    for key in ("context_id", "context_evidence", "evidence"):
        values = [r.get(key) for r in rows]
        if len(values) != len(set(values)):
            errors.append("重复使用审核上下文或凭据：" + key)
    return rows, errors


def no_pixel_action(review):
    passed = review.get("outcome") == "pass"
    return {"batch_id": review["batch_id"], "round": review["round"], "image_id": review["image_id"],
            "action": "no_repair_needed" if passed else "blocked", "input_version": review["image_version"],
            "input_sha256": review["image_sha256"], "output_version": review["image_version"],
            "output_sha256": review["image_sha256"], "completed_at": review["reviewed_at"],
            "review_evidence": review["evidence"], "evidence": review["evidence"] + "#recorded_no_pixel_action",
            "reason": "本轮真实完整通过，未改图" if passed else "保留原失败，等待逐项后续实读重新分级或退出原像素重审",
            "addressed_issue_ids": []}


def text_of(issue):
    return " ".join(str(issue.get(k, "")) for k in ("location", "detail", "description", "next_action", "observation", "expected", "reader_impact"))


def old_issue_plan(issues, image, reports):
    rows = []
    for issue in issues:
        iid = image["image_id"]
        if iid not in issue.get("image_ids", []):
            continue
        resolution = issue.get("resolutions", {}).get(iid, {})
        row = {"issue_id": issue["issue_id"], "old_version": issue.get("version"), "location": issue.get("location"),
               "original_evidence": issue.get("evidence"), "status": "pending_explicit_object_verification"}
        if (resolution.get("status") == "resolved" and resolution.get("verified_version") == image["version"]
                and resolution.get("evidence")):
            row.update(status="existing_current_version_resolution_preserved", evidence=resolution["evidence"])
        elif iid in issue.get("reassessments", {}):
            row.update(status="explicit_current_reassessment_recorded", reassessment=issue["reassessments"][iid])
        else:
            # 仅列候选；物体词重合不代表已裁定。绝不自动创建advisory。
            candidates = []
            old_text = text_of(issue)
            for report in reversed(reports):
                for index, check in enumerate(report.get("challenge_checks", [])):
                    new_text = " ".join(str(check.get(k, "")) for k in ("question", "location", "observation"))
                    anchors = [a for a in OBJECTS if a in old_text and a in new_text]
                    if anchors:
                        candidates.append({"evidence": report["evidence"], "check_index": index, "object_anchors": anchors,
                                           "actual_check_observation": check["observation"], "actual_check_result": check["result"],
                                           "actual_check_severity": check.get("severity"), "reader_impact": check.get("reader_impact")})
                if candidates:
                    break
            row["candidates_require_manual_same_object_and_panel_match"] = candidates[:3]
        rows.append(row)
    return rows


def validate_issue_decision(declaration, issue, image, reports, gate):
    errors = gate.reassessment_declaration_errors(declaration)
    if not isinstance(declaration, dict):
        return errors
    if (declaration.get("verified_version"), declaration.get("verified_sha256")) != (image["version"], image["identity"]["sha256"]):
        errors.append("旧问题重分级须绑定当前版本及SHA")
    matches = [r for r in reports if r.get("evidence") == declaration.get("evidence") and r.get("outcome") == "pass"]
    if len(matches) != 1:
        return errors + ["旧问题重分级缺少当前批次实际完整通过证据"]
    if declaration.get("evidence_kind") == "registered_main_group":
        return errors + registered_main_group_errors(ROOT, declaration, issue, image, matches[0], gate)
    if declaration.get("evidence_kind") == "registered_source_semantic_check":
        return errors + registered_source_semantic_errors(ROOT, declaration, issue, image, matches[0], gate)
    anchor = declaration.get("object_anchor")
    indices = declaration.get("followup_check_indices")
    checks = matches[0].get("challenge_checks", [])
    reason = declaration.get("object_match_reason")
    if (not gate.specific_object_anchor(anchor)
            or anchor not in text_of(issue) or not isinstance(reason, str) or not reason.strip()
            or not isinstance(indices, list) or not indices
            or any(type(n) is not int or n < 0 or n >= len(checks) for n in indices)):
        return errors + ["旧问题须逐项明确同一对象及实际检查序号"]
    if any(anchor not in " ".join(str(checks[n].get(k, "")) for k in ("question", "location", "observation"))
           or (checks[n].get("result") != "pass" and checks[n].get("severity") != "advisory") for n in indices):
        errors.append("旧问题引用的检查不对应原对象或仍有blocking")
    return errors


def semantic_support_records(root, case):
    """兼容本轮两份文本裁决的实录格式；不新增任何视觉观察。"""
    if case.get("supporting_reports"):
        return case["supporting_reports"]
    records = {}

    def target(path):
        return records.setdefault(path, {"evidence": path, "check_indices": [], "observation_indices": [], "quotes": []})

    # 明确补证优先于原错组的主复核片段。
    for entry in case.get("supporting_report_evidence", []):
        if not isinstance(entry, dict) or entry.get("source") != "challenge_checks":
            continue
        item = target(entry["report"])
        item["check_indices"].append(entry["index"])
        item["quotes"].append({"field": "challenge_checks.observation", "index": entry["index"], "quote": entry["text"]})
    parent = case.get("evidence", {})
    path = parent.get("main_report")
    if path:
        raw = read(root / path)
        item = target(path)
        for entry in parent.get("selected_current_page_records", []):
            if entry.get("source") == "challenge_checks":
                item["check_indices"].append(entry["index"])
                item["quotes"].append({"field": "challenge_checks.observation", "index": entry["index"], "quote": entry["text"]})
            elif entry.get("source") == "observations":
                indices = [n for n, observation in enumerate(raw.get("observations", []))
                           if observation.get("panel") == entry.get("panel")]
                if len(indices) != 1:
                    raise ValueError("语义观察的逐格位置不唯一")
                item["observation_indices"].append(indices[0])
                item["quotes"].append({"field": "observations.combined", "index": indices[0], "quote": entry["text"]})
    return list(records.values())


def registered_source_semantic_errors(root, declaration, issue, image, report, gate):
    """纠正旧对象词表错组时，绑定原条目及已实际完成的同版具体检查。"""
    registry_path = root / relative(ROOT, BASE) / "主复核问题分组.json"
    if declaration.get("source_group_registry") != relative(root, registry_path):
        return ["语义核对必须绑定本轮固定旧问题登记"]
    if declaration.get("source_issue_id") != issue["issue_id"]:
        return ["语义核对未绑定原issue"]
    registry = read(registry_path)
    pages = [p for p in registry.get("pages", []) if p.get("image_id") == image["image_id"]]
    if len(pages) != 1:
        return ["语义核对缺少唯一源图登记"]
    groups = [g for g in pages[0].get("audit_groups_do_not_send_to_reviewer", [])
              if issue["issue_id"] in g.get("source_issue_ids", [])]
    if len(groups) != 1 or groups[0]["group_id"] != declaration.get("source_group_id"):
        return ["语义核对不能给未登记的新失败使用，或原映射不唯一"]
    sources = [s for s in groups[0]["source_records"] if s.get("issue_id") == issue["issue_id"]]
    if len(sources) != 1 or declaration.get("per_issue_constraint") != source_expectation(sources[0]):
        return ["语义核对须完整保留原约束，不改旧映射或旧断言"]
    semantic_path = root / str(declaration.get("semantic_evidence", ""))
    allowed = {root / relative(ROOT, BASE) / name for name in
               ("旧问题对象语义裁决.json", "旧问题关键约束语义裁决.json")}
    if semantic_path not in allowed or not semantic_path.is_file():
        return ["语义核对缺少本任务实际逐case裁决文件"]
    semantic = read(semantic_path)
    cases = [c for c in semantic.get("cases", semantic.get("results", []))
             if c.get("case_id") == declaration.get("semantic_case_id")]
    if len(cases) != 1:
        return ["语义核对case_id缺失或重复"]
    case = cases[0]
    if (case.get("disposition") not in {"advisory", "covered_by_existing_resolution"}
            or issue["issue_id"] not in case.get("issue_ids", [])
            or case.get("image_id") != image["image_id"]
            or case.get("source_group_id", case.get("group_id")) != groups[0]["group_id"]
            or case.get("source_constraint") != declaration["per_issue_constraint"]
            or case.get("same_object_reason") != declaration.get("object_match_reason")
            or case.get("reader_impact") != declaration.get("reader_impact")
            or len(str(case.get("same_object_reason", ""))) < 20):
        return ["语义裁决未逐条覆盖原约束、实际对象和阅读影响，或仍有待证关键项"]
    errors = []
    if (report.get("policy_version") != POLICY or report.get("opened_image") is not True
            or report.get("review_scope") != "full_image" or not report.get("actual_reader")
            or (report.get("image_version"), report.get("image_sha256")) !=
               (image["version"], image["identity"]["sha256"])
            or gate.critical_review_errors(report) or gate.context_errors(report, batch_read=True)):
        errors.append("语义裁决必须引用当前同版实际独立完整通过")
    evidence = (root / report.get("evidence", "")).resolve()
    proof = (root / report.get("context_evidence", "")).resolve()
    if (not evidence.is_relative_to(root) or not proof.is_relative_to(root)
            or not evidence.is_file() or not proof.is_file() or read(evidence) != report):
        return errors + ["语义裁决引用的不可变完整报告/实读凭据不匹配"]
    trace = read(proof)
    card = {"image_id": image["image_id"], "version": image["version"],
            "image_sha256": image["identity"]["sha256"], "image_path": report.get("image_path")}
    if trace.get("session_meta", {}).get("id") != report.get("context_id") or trace_input_errors(root, trace, card):
        errors.append("语义核对引用的实际图像输入与当前版本或上下文不符")
    support = declaration.get("specific_support")
    if not isinstance(support, dict) or support not in semantic_support_records(root, case):
        return errors + ["语义裁决缺少逐字核证过的具体支持记录"]
    if support.get("evidence") != report.get("evidence"):
        errors.append("具体支持记录与实际完整报告不是同一份")
    quotes = support.get("quotes", [])
    if not quotes:
        errors.append("具体支持不能只引整体通过，须引用实际检查或逐格观察")
    for quote in quotes:
        field = quote.get("field", "").split(".")
        index = quote.get("index")
        valid = (len(field) == 2 and field[0] in {"challenge_checks", "observations", "legacy_issue_assessments"}
                 and type(index) is int and 0 <= index < len(report.get(field[0], [])) and quote.get("quote"))
        observed = None
        if valid:
            entry = report[field[0]][index]
            observed = (str(entry.get("visible", "")) + " " + str(entry.get("text_and_speakers", ""))
                        if field == ["observations", "combined"] else entry.get(field[1]))
        if (not valid
                or observed != quote["quote"]):
            errors.append("具体支持引文/数组序号与不可变原报告不符")
    checks = support.get("check_indices", [])
    for index in checks:
        actual = report.get("challenge_checks", [])
        if (type(index) is not int or index < 0 or index >= len(actual)
                or actual[index].get("result") != "pass" and actual[index].get("severity") != "advisory"):
            errors.append("具体支持仍有关键阻塞，不能重新分级")
    return errors


def registered_main_group_errors(root, declaration, issue, image, report, gate):
    """只接受事前登记的逐旧问题映射，逐项引用独立主复核的对象观察。"""
    registry_path = root / relative(ROOT, BASE) / "主复核问题分组.json"
    if declaration.get("source_group_registry") != relative(root, registry_path):
        return ["旧问题组依据必须指向本轮固定的事前登记表"]
    registry = read(registry_path)
    iid = image["image_id"]
    source_id = issue["issue_id"]
    if declaration.get("source_issue_id") != source_id:
        return ["组依据未逐项绑定原issue_id"]
    pages = [p for p in registry.get("pages", []) if p.get("image_id") == iid]
    if len(pages) != 1:
        return ["旧问题组登记缺少唯一图位"]
    page = pages[0]
    memberships = [g for g in page.get("audit_groups_do_not_send_to_reviewer", [])
                   if source_id in g.get("source_issue_ids", [])]
    if len(memberships) != 1 or memberships[0].get("group_id") != declaration.get("source_group_id"):
        return ["原issue不在该事前登记组中，或存在重复membership"]
    group = memberships[0]
    sources = [r for r in group.get("source_records", []) if r.get("issue_id") == source_id]
    checklist = [q for q in page.get("reviewer_checklist", []) if q.get("group_id") == group["group_id"]]
    if len(sources) != 1 or len(checklist) != 1:
        return ["登记组的原问题及中性检查对象未双向对应"]
    constraint = source_expectation(sources[0])
    errors = []
    if not constraint or declaration.get("per_issue_constraint") != constraint:
        errors.append("组依据须逐字保留本条原问题的具体约束")
    for key in ("per_issue_same_object_reason", "per_issue_reader_impact"):
        if not isinstance(declaration.get(key), str) or len(declaration[key].strip()) < 20:
            errors.append("组依据缺少本条旧问题的具体覆盖/阅读影响说明：" + key)
    if group["object"] not in str(declaration.get("per_issue_same_object_reason", "")):
        errors.append("逐项覆盖说明未对应事前登记的具体对象")
    if (report.get("reviewer") != "main" or report.get("review_phase") != "main"
            or report.get("opened_image") is not True or report.get("review_scope") != "full_image"
            or report.get("policy_version") != POLICY
            or (report.get("image_version"), report.get("image_sha256")) !=
               (image["version"], image["identity"]["sha256"])
            or gate.critical_review_errors(report) or gate.context_errors(report)):
        errors.append("组依据必须来自当前版本的独立完整主复核通过")
    evidence = (root / report.get("evidence", "")).resolve()
    proof = (root / report.get("context_evidence", "")).resolve()
    if not all(p.is_relative_to(root) and p.is_file() for p in (evidence, proof)):
        return errors + ["组依据的不可变报告及实读凭据缺失"]
    if read(evidence) != report:
        errors.append("组依据与不可变主复核报告不一致")
    trace = read(proof)
    card = {"image_id": iid, "version": image["version"], "image_sha256": image["identity"]["sha256"],
            "image_path": report.get("image_path")}
    if (trace.get("session_meta", {}).get("id") != report.get("context_id")
            or trace_input_errors(root, trace, card)):
        errors.append("组依据的实际原图/登记补图/独立上下文未核证")
    actual = report.get("legacy_issue_assessments", [])
    index = declaration.get("source_group_assessment_index")
    matching = [a for a in actual if a.get("group_id") == group["group_id"]]
    if (type(index) is not int or index < 0 or index >= len(actual)
            or len(matching) != 1 or actual[index].get("group_id") != group["group_id"]):
        return errors + ["逐对象主复核依据的实际数组序号或group_id不符"]
    assessment = actual[index]
    if (assessment.get("finding") not in {"not_present", "present_nonblocking", "uncertain"}
            or assessment.get("severity") not in {"blocking", "advisory"}
            or assessment.get("finding") != "not_present" and assessment.get("severity") != "advisory"):
        errors.append("组仍有关键阻塞或疑点，不能重新分级")
    for field in ("finding", "severity", "observation", "reader_impact"):
        if declaration.get("group_" + field) != assessment.get(field):
            errors.append("组依据不得改写实际主复核" + field)
    prompt_path = Path(report.get("original_report", "")).parent / "审核输入.txt"
    if (not prompt_path.is_file()
            or json.dumps(checklist[0], ensure_ascii=False) not in prompt_path.read_text()):
        errors.append("实际审核输入没有该事前登记中性检查对象")
    return errors


def merge_record(rows, record, errors):
    matches = [r for r in rows if (r.get("batch_id"), r.get("round")) == (record["batch_id"], record["round"])]
    if not matches:
        rows.append(record)
    elif len(matches) != 1:
        errors.append("同一批次轮次已有重复记录")
    else:
        old = matches[0]
        # 只允许增加逐问题重分级；原评分与实读事实必须和已归档报告完全一致。
        left, right = copy.deepcopy(old), copy.deepcopy(record)
        left.pop("blocking_reassessments", None)
        right.pop("blocking_reassessments", None)
        if left != right:
            errors.append("已有归档轮次与导入报告冲突，拒绝覆盖")
        elif "blocking_reassessments" in record:
            old["blocking_reassessments"] = record["blocking_reassessments"]


def source_expectation(issue):
    recorded = issue.get("resolved_source_excerpt") or {}
    excerpt = recorded.get("source_issue") or {}
    return str(excerpt.get("expected") or excerpt.get("evidence") or issue.get("expected") or issue.get("next_action")
               or issue.get("detail") or issue.get("observation") or issue.get("description") or issue.get("reader_impact") or "")


def neutral_group(issue):
    """按原文具体对象路由，旧family只作审计资料，不能当成当前视觉结论。"""
    primary = source_expectation(issue)
    if primary.lstrip().startswith("{"):
        try:
            embedded = json.loads(primary)
            primary = str(embedded.get("expected") or embedded.get("issue") or embedded.get("evidence") or primary)
        except (ValueError, AttributeError):
            pass
    location = str(issue.get("location") or "")
    content = primary + " " + location
    speech = re.search(r"气泡|泡尾|尾尖|尾巴|尾端|句尾|对白尾|说话尾|尾只|读序|排泡|说话[人者]|[首末]泡|第.{0,2}泡|[一二三四]泡|[未央友人小周张姐]泡|小泡|先读|后读|首读|[自从由]上[而往至到]下|上至下|先.{0,12}说.{0,24}再|依次.{0,20}[『「“]|逐泡|两句|三句|第.{0,2}句|第.{0,2}条|第1到4条|纵序|第[一二三]读|独由.*说|先.{0,20}[『「“]|[问答].{0,8}在[先后上下]|[问答].{0,25}在上|提[问议].{0,6}先|回应.{0,8}[后下]|随后回应|随后说明|排在更上|第一对白|本格顶部|上中下排|先.{0,16}再.{0,8}回应|先说|后说|[首末]问|(先|后).{0,10}[问答]|(先|后).{0,4}(未央|张姐|小周|程栗).{0,6}[，。]|台词|录音框|设备框|设备.*来源|蓝尾|连接.*设备", content)
    if speech:
        attribution = bool(re.search(r"泡尾|尾尖|尾巴|归属|说话[人者]|头[部旁侧边]|脸[部旁侧边]|[尾泡].{0,6}指", content))
        order = bool(re.search(r"读序|顺序|先.{0,20}再|上.{0,5}下|高度|排泡|先读|后读|接[读话]|纵|第.{0,2}读|依次", content))
        key = "speaker_order" if attribution and order else "speaker" if attribution else "reading_order"
        question = {"speaker": "逐格指出必要对白或设备播报的实际说话者/来源，画面归属是否清楚？是否存在会使读者误认说话者的指向？尾尖不贴脸本身不构成阻断。",
                    "reading_order": "按自然读序完整读出各格对话，问答、补充与回应是否能顺畅理解？说明实际先后及是否改变事件含义，不把严格纵向递降当作自动硬项。",
                    "speaker_order": "按自然读序读出相关对白并指出实际说话者，归属与问答承接是否清楚、是否改变事件含义？不以尾尖必须贴脸或气泡必须严格纵向递降代替阅读判断。"}[key]
        return key, "balloons_reading", "对白归属与自然读序", question, "literal_speech_constraint"
    if re.search(r"逐字|错字|漏字|漏句|字形|字画成|恢复准确|标点|引号|句号|文字|文本|字幕|原样写|写[『「“‘]|多[了余添].{0,3}字|[嗤啧]字|原文.*开始|[字焦].{0,4}(底|四点)|保留[『「“]|繁体|缺失|门牌|[四两]字|仅应为.*实际", content) or re.fullmatch(r"[『「“‘].+[』」”’]。?", primary.strip()):
        return "text", "exact_text", "必要画内文字", "逐格核对批准原文所需的对白、设备文字及牌面，实际是否有影响理解的错字、漏句或额外文字？给出实际文字与含义；等价标点、引号及字体样式不单独阻断。", "literal_text_constraint"
    if re.search(r"layout_rows|2\s*[/×x+]\s*2|\[2,\s*2\]|1\s*[/+]\s*1|四条|四格|横格|版式|格数|分格|两行|四行|三排|上排|满宽格|竖向分栏", content):
        return "layout", "balloons_reading", "页面分格与叙事路径", "实际分格、阅读路径和事件覆盖是否清楚？若用户或当前批准功能卡明确锁定格数/版式，请核对该明确要求；区分它与仅供制作的旧排版安排。", "literal_layout_constraint"
    if re.search(r"马尾|星[饰夹]|琥珀|脸型|发型|发色|炸发|束根|发尾|身份|眼色|人物数量|第三[个人名]|多[个人名]|短发|低髻|耳后|五十来岁|顾客|背景人物|源页.*角色|放在同一格", content) and (not re.search(r"短发(朋友|友人)", primary) or re.search(r"身份|眼色|放在同一格", primary)):
        return "identity", "identity_outfit", "人物身份、发型与明确身份不可错项", "逐格确认人物身份及数量，核对批准的脸型、眼色、发型与星饰。未央马尾须按用户明确的束根贴合、浅弧下垂和末端并拢轮廓核验；合理遮挡与明确违背不可错项须分开说明。", "literal_identity_constraint"
    wet = re.search(r"湿|淋|创可贴|贴片|脱鞋|穿鞋|卷.{0,3}裤|鞋袋|空袖|裤腿|后跟", content)
    if not wet and re.search(r"校服|[褶格]裙|[上内裤]装|内搭|衣装|衣着|换装|服装|制服|袜型|袜口|鞋款|袜子|短袜|白袜|白帆布|中袜|工作鞋|布鞋|运动鞋|外套|外衣|开衫|领[结饰口]|白[翻内]领|蓝格纹|灰白平底|备用鞋|藏蓝裙", content):
        return "wardrobe", "identity_outfit", "主要衣装与鞋袜", "核对各格主要衣装与可见鞋袜是否符合本篇批准资料及原故事，并能连贯辨认。区分身穿衣服与手持道具，说明剧情换装、合理遮挡或画外；明确不可错项仍须逐项核实。", "literal_wardrobe_constraint"
    if re.search(r"多[肢手臂指]|断[肢手臂指]|第三.{0,2}[手臂腿]|畸形|融[合连]|手[部掌指].{0,6}完整|肩.{0,10}肘.{0,10}腕", content):
        return "body_structure", "anatomy_position", "肢体结构与连接", "核对相关人物可见的肩肘腕、手指和腿脚连接，是否有明显多肢、断肢或不可能连接导致动作误解？合理遮挡、手指重叠和出框须与实际结构错误区分。", "literal_anatomy_constraint"
    for key, label, pattern in PROP_GROUPS:
        if re.search(pattern, content):
            action = bool(re.search(r"[握捏抱托端递捧剥挑穿缝推拉踩举伸弯蹲踮]|接触|动作|支撑|手[掌指]|[左右双]手|触[地碰]|鞋尖|脚[尖掌底]|放回|拿起", primary))
            category = "anatomy_position" if action else "continuity_regression"
            constraint = "interaction" if action else "state_continuity"
            question = (f"核对{label}在相关各格中的实际持有者、手/身体接触及动作阶段，当前画面能否让读者理解正在做什么、动作是否成立？"
                        "静态格可只呈现一个阶段，非剧情关键手性、合理遮挡或画外不自动判错；若确实影响理解，指出确切位置及误解。" if action else
                        f"核对{label}在相关各格和原故事中的实际状态、必要数量、持有者及空间/时序关系，是否存在会改变事件理解的关键矛盾？"
                        "说明当前可见证据；仅缺少某个制作机位、非关键细节或合理画外不自动判错。")
            return key + ":" + constraint, category, label, question, "literal_object_and_constraint"
    if re.search(r"[手脚臂肩肘腿]|下巴|[站走坐蹲抬伸]|神态|表情|气鼓鼓|[左右]侧|半身|全身|人物从头|近墙|急停|后止步", content):
        return "body_action", "anatomy_position", "人物动作、姿态与相对位置", "核对相关人物当前动作、姿态和相对位置，是否可自然理解并支持原故事的关键事件？说明实际可见接触、朝向及读者影响，不把分镜手性、单一动作阶段或合理遮挡自动升级为硬伤。", "literal_body_action"
    return "event_context", "continuity_regression", "本页关键事件与上下文", "完整阅读本页并结合批准原故事，核对相关事件、物件持有及关键因果/时序是否能理解；逐一记录当前实际所见。若仅是旧制作安排与当前画法不同，说明是否真的影响理解，不推定有错。", "parent_source_mapping_review_required"


def build_issue_groups(report, draft, root, current_roster=None):
    issues = {i["issue_id"]: i for i in draft["issues"]}
    cards = {p["image_id"]: p for p in read(current_roster)["pages"]} if current_roster else {}
    source_cache = {}
    pages, all_expected, all_mapped, missing = [], set(), set(), []
    for page in report["pages"]:
        buckets = defaultdict(list)
        preserved = []
        for item in page.get("old_issue_plan", []):
            issue_id = item["issue_id"]
            if item["status"] != "pending_explicit_object_verification":
                preserved.append(item)
                continue
            all_expected.add((page["image_id"], issue_id))
            issue = issues.get(issue_id)
            if issue is None:
                missing.append({"image_id": page["image_id"], "issue_id": issue_id})
                continue
            issue = copy.deepcopy(issue)
            if issue.get("detail") == "见原始报告":
                pointer = issue.get("evidence", "")
                ordinal = re.search(r"-INITIAL-R01-(\d+)$", issue_id)
                path = (root / pointer).resolve()
                if ordinal and path.is_relative_to(root) and path.is_file():
                    if pointer not in source_cache:
                        source_cache[pointer] = read(path)
                    raw = source_cache[pointer]
                    source_rows = raw.get("issues", [])
                    index = int(ordinal[1]) - 1
                    if index < len(source_rows):
                        issue["resolved_source_excerpt"] = {"reference": pointer, "issue_index": index,
                            "lookup": "stable_INITIAL_issue_ordinal_in_original_report", "source_issue": source_rows[index]}
            key, category, label, question, basis = neutral_group(issue)
            buckets[(key, category, label, question)].append((issue, basis))
        groups, checklist, mapping = [], [], {}
        for number, ((key, category, label, question), rows) in enumerate(sorted(buckets.items()), 1):
            gid = page["image_id"] + f"-MAIN-CHECK-{number:02d}"
            ids = [i["issue_id"] for i, _ in rows]
            locations = list(dict.fromkeys(str(i.get("location", "")) for i, _ in rows))
            expectations = list(dict.fromkeys(source_expectation(i) for i, _ in rows))
            panels = sorted({int(n) for location in locations for n in re.findall(r"(?:格|第|G|P)\s*([1-4])", location)})
            neutral = {"group_id": gid, "category": category, "object": label, "neutral_question": question,
                       "panel_scope": panels or "full_page"}
            checklist.append(neutral)
            groups.append({**neutral, "constraint_key": key, "source_issue_ids": ids,
                           "source_locations": locations, "source_expectations": expectations,
                           "source_records": [{"issue_id": i["issue_id"], "location": i.get("location"), "expected": i.get("expected"),
                                               "detail": i.get("detail"), "observation": i.get("observation"),
                                               "description": i.get("description"), "next_action": i.get("next_action"),
                                               "resolved_source_excerpt": i.get("resolved_source_excerpt"),
                                               "old_family": i.get("issue_family"), "old_category": i.get("category"),
                                               "version": i.get("version"), "evidence": i.get("evidence"), "classification_basis": basis}
                                              for i, basis in rows],
                           "requires_parent_source_mapping_review": any(basis == "parent_source_mapping_review_required" for _, basis in rows)})
            for issue_id in ids:
                if issue_id in mapping:
                    raise ValueError("重复问题映射：" + issue_id)
                mapping[issue_id] = gid
                all_mapped.add((page["image_id"], issue_id))
        card = cards.get(page["image_id"], {})
        pages.append({"image_id": page["image_id"], "image_version": card.get("version", page["frozen_version"]),
                      "image_sha256": card.get("image_sha256", page["frozen_sha256"]), "image_path": card.get("image_path"),
                      "source_issue_plan_identity": {"version": page["frozen_version"], "sha256": page["frozen_sha256"]},
                      "pending_source_issue_count": len(mapping), "check_group_count": len(groups),
                      "reviewer_checklist": checklist, "audit_groups_do_not_send_to_reviewer": groups,
                      "source_issue_to_group": mapping, "existing_current_evidence_preserved": preserved})
    counts = [p["check_group_count"] for p in pages]
    return {"policy_version": POLICY, "source_manifest": report["manifest"], "source_commit": report["summary"]["source_commit"],
            "current_identity_roster": str(current_roster) if current_roster else None,
            "purpose": "独立主复核的中性检查点；分组不是新视觉结论，不关旧问题、不降级，不代替完整自然阅读及五类审核",
            "grouping_limits": "对象词与动作/状态标签用于压缩阅读量，不证明旧要求仍然有效或所有条目已等价；父Agent须按每个source_issue_id及原约束核对新实读证据后分别处置",
            "reviewer_input_contract": "只提供reviewer_checklist及当前原图、完整批准故事、功能卡；audit_groups内旧断言/旧类别/原位置/原期望仅供父Agent核对，不传给盲审worker",
            "reviewer_output_contract": "每组返回group_id、实际location和observation、severity、reader_impact、resolved/advisory/blocking/uncertain及实际实读凭据；父Agent再逐source_issue_id核实处置，不按整组结果盲目批改",
            "summary": {"pages": len(pages), "pending_source_issues": len(all_expected), "mapped_source_issues": len(all_mapped),
                        "missing_source_issues": missing, "coverage_exact": all_expected == all_mapped,
                        "check_groups": sum(counts), "groups_per_page_min": min(counts, default=0),
                        "groups_per_page_max": max(counts, default=0), "groups_per_page_average": round(sum(counts) / len(counts), 2) if counts else 0,
                        "parent_mapping_review_groups": sum(g["requires_parent_source_mapping_review"] for p in pages for g in p["audit_groups_do_not_send_to_reviewer"])},
            "pages": pages}


def build_page(root, current_data, frozen_image, card, commit, reviews_dir, decisions, main_dir, gate, confirmed_blocking):
    image = copy.deepcopy(next(i for i in current_data["images"] if i["image_id"] == card["image_id"]))
    source, lineage = source_lineage(frozen_image, image, card, commit, gate)
    blockers = list(lineage["errors"])
    reports, report_errors = load_reports(root, reviews_dir, card, gate)
    blockers += report_errors
    if not reports:
        blockers.append("尚无真实归档重审报告")
    path = Path(card["image_path"])
    if not path.is_file() or (path.stat().st_size, path.stat().st_mtime_ns) != (card["bytes"], card["mtime_ns"]):
        blockers.append("冻结原图路径/大小/mtime已变；不读取像素或重算SHA，应先核实新身份")
    if card["image_id"] in confirmed_blocking:
        blockers.append("主审已确认真实硬伤，将实际改图；不适用existing_pixels_only")
    result = {"image_id": card["image_id"], "frozen_version": card["version"], "frozen_sha256": card["image_sha256"],
              "source_lineage": lineage, "actual_reports": [{k: r.get(k) for k in ("round", "outcome", "context_id", "evidence")} for r in reports],
              "integration_blockers": blockers}
    if source is None:
        return None, result, []
    budget = budget_lineage(root, image, source)
    result["budget_lineage"] = budget
    blockers += budget["errors"]
    bid = f"READERIMPACT-20261130:{card['image_id']}"
    history = image.setdefault("review_batch_history", [])
    same = [b for b in history if b.get("batch_id") == source["batch_id"]]
    if not same:
        history.append(copy.deepcopy(source))
    elif len(same) != 1 or same[0] != source:
        blockers.append("既有review_batch_history同源ID快照不同，拒绝替换历史对象")
    previous = image.get("review_batch") or {}
    previous_main = copy.deepcopy(image.get("main_review")) if previous.get("batch_id") == bid else None
    preservation = image.setdefault("policy_reassessment_lineage", {"source_commit": commit, "original_batch_snapshots": []})
    if previous and previous.get("batch_id") != bid:
        snapshot = {"source": "current_manifest_before_policy_integration", "batch": copy.deepcopy(previous),
                    "version": image.get("version"), "path": image.get("path"), "identity": copy.deepcopy(image.get("identity")),
                    "state": image.get("state"), "main_review": copy.deepcopy(image.get("main_review"))}
        if snapshot not in preservation["original_batch_snapshots"]:
            preservation["original_batch_snapshots"].append(snapshot)
        if previous.get("batch_id") != source["batch_id"]:
            old = [b for b in history if b.get("batch_id") == previous.get("batch_id")]
            if not old:
                history.append(copy.deepcopy(previous))
            elif previous not in old:
                blockers.append("既有历史含另一个同ID批次快照；已保留原对象但需人工处理")
    preservation["source_evidence"] = lineage
    image.update(version=card["version"], path=card["image_path"], identity={"bytes": card["bytes"], "sha256": card["image_sha256"]},
                 release_eligible=False, main_review=previous_main, state="reader_impact_rereview_recorded",
                 next_action="原像素重审；三次真实完整通过且逐问题关闭后，另行独立主复核与正式入库")
    image["policy_reassessment"] = {"policy_version": POLICY, "mode": "existing_pixels_only", "source_batch_id": source["batch_id"],
        "image_version": card["version"], "image_sha256": card["image_sha256"], "preserved_budget_id": source["budget_id"],
        "repairs_used_before": lineage["repairs_used_in_current_manifest"], "authorized_at": AUTHORIZED_AT,
        "authorization_evidence": AUTH_EVIDENCE}
    image["review_batch"] = {"batch_id": bid, "image_id": card["image_id"], "execution_mode": "continuous_review_repair",
        "policy_version": POLICY, "policy_reassessment_source_batch_id": source["batch_id"], "budget_id": source["budget_id"],
        "start_image_version": card["version"], "start_image_sha256": card["image_sha256"], "image_version": card["version"],
        "image_sha256": card["image_sha256"], "status": "in_progress", "presentation_status": "active"}
    additions = []
    for original in reports:
        review = copy.deepcopy(original)
        mapping = decisions.get("blocking_reassessments", {}).get(card["image_id"], {}).get(str(review["round"]))
        existing = next((r for r in image.get("dot_reviews", []) if r.get("batch_id") == bid and r.get("round") == review["round"]), {})
        if mapping is not None:
            review["blocking_reassessments"] = copy.deepcopy(mapping)
        elif existing.get("blocking_reassessments"):
            review["blocking_reassessments"] = copy.deepcopy(existing["blocking_reassessments"])
        merge_record(image.setdefault("dot_reviews", []), review, blockers)
        merge_record(image.setdefault("dot_repairs", []), no_pixel_action(review), blockers)
        for issue in review.get("issues", []):
            if not issue.get("issue_id"):
                blockers.append("新报告issue缺少稳定issue_id")
                continue
            new = {**copy.deepcopy(issue), "image_ids": [card["image_id"]], "story_id": card["story_id"],
                   "version": card["version"], "verified_sha256": card["image_sha256"], "policy_version": POLICY,
                   "evidence": review["evidence"], "status": "open", "resolutions": {}}
            if issue.get("severity") == "advisory":
                # 这是该原报告自己逐项给出的当版软项；与未知历史问题的候选匹配不同。
                new["reassessments"] = {card["image_id"]: {
                    "policy_version": POLICY, "severity": "advisory", "verified_version": card["version"],
                    "verified_sha256": card["image_sha256"], "evidence": review["evidence"],
                    "reader_impact": issue["reader_impact"]}}
            additions.append(new)
    active = sorted([r for r in image["dot_reviews"] if r.get("batch_id") == bid], key=lambda r: r["round"])
    for review in active:
        if "blocking_reassessments" in review:
            blockers += [f"失败第{review['round']}轮：" + e for e in gate.nonblocking_reassessment_errors(image, review, active)]
    streak = 0
    for review in active:
        streak = streak + 1 if review.get("outcome") == "pass" else 0
    if streak >= gate.MIN_FINAL_PASSES and not any("修复尚未完成" in e for e in gate.review_errors(image)):
        image["review_batch"].update(status="completed", completed_at=active[-1]["reviewed_at"])
    if main_dir and (main_dir / (card["image_id"] + ".json")).is_file():
        main = read(main_dir / (card["image_id"] + ".json"))
        if previous_main and previous_main != main:
            image.setdefault("main_review_history", []).append(previous_main)
        image["main_review"] = main
        blockers += ["主复核：" + e for e in gate.main_review_errors(image)]
        main_evidence = (root / str(main.get("evidence", ""))).resolve()
        context_evidence = (root / str(main.get("context_evidence", ""))).resolve()
        if (not main_evidence.is_relative_to(root) or not main_evidence.is_file()
                or not context_evidence.is_relative_to(root) or not context_evidence.is_file()):
            blockers.append("主复核：独立实读报告与上下文凭据须在工作树内真实可读")
        else:
            trace = read(context_evidence)
            if (trace.get("session_meta", {}).get("id") != main.get("context_id")
                    or trace_input_errors(root, trace, card)):
                blockers.append("主复核：独立实读凭据未绑定该冻结原图")
    result.update(legitimate_current_pass_streak=streak, proposed_batch=image["review_batch"],
                  proposed_policy_reassessment=image["policy_reassessment"], main_review_errors=gate.main_review_errors(image),
                  admission_errors=["冻结原图仍在外部交接位置；本工具不拷贝、不发布，正式入库必须另验工作树身份与主复核"],
                  all_existing_reviews_repairs_and_legacy_fields_preserved=True)
    return image, result, additions


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repo", type=Path, default=ROOT)
    parser.add_argument("--manifest", type=Path)
    parser.add_argument("--frozen", type=Path, default=FROZEN)
    parser.add_argument("--source-commit")
    parser.add_argument("--reviews-dir", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--issue-decisions", type=Path)
    parser.add_argument("--main-review-dir", type=Path)
    parser.add_argument("--group-output", type=Path, help="另写主复核中性问题分组及逐旧issue映射；不作任何问题裁决")
    parser.add_argument("--group-roster", type=Path, help="主复核当前身份清单；默认采用冻结清单旁的当前确认74页清单.json（若存在）")
    parser.add_argument("--image-id", action="append", help="可重复；apply时只登记这些明确图位")
    parser.add_argument("--apply", action="store_true", help="仅写清单审核记录，不拷贝或发布图；存在整合冲突时全程不写清单")
    args = parser.parse_args(argv)
    root = args.repo.resolve()
    manifest = (args.manifest or root / MANIFEST_REL).resolve()
    reviews_dir = (args.reviews_dir or root / relative(ROOT, BASE)).resolve()
    output = (args.output or reviews_dir / "清单整合dryrun.json").resolve()
    if output == manifest or output == args.frozen.resolve():
        parser.error("dry-run输出不得覆盖清单或冻结输入")
    if args.group_output and args.group_output.resolve() in {manifest, args.frozen.resolve(), output}:
        parser.error("问题分组输出不得覆盖清单、冻结输入或dry-run")
    raw_manifest = manifest.read_text(encoding="utf-8")
    data = json.loads(raw_manifest)
    freeze = read(args.frozen)
    commit = subprocess.check_output(["git", "rev-parse", args.source_commit or freeze["source_commit"]], cwd=root, text=True).strip()
    snapshot = json.loads(subprocess.check_output(["git", "show", commit + ":" + MANIFEST_REL], cwd=root, text=True))
    frozen_images = {i["image_id"]: i for i in snapshot["images"]}
    cards = freeze["pages"]
    selected = set(args.image_id or [c["image_id"] for c in cards])
    unknown = selected - {c["image_id"] for c in cards}
    if unknown:
        parser.error("不在冻结74页中的图位：" + ", ".join(sorted(unknown)))
    if args.apply and not args.image_id:
        parser.error("--apply必须显式提供--image-id，逐页审阅dry-run后登记")
    gate = load_gate(root)
    decisions = read(args.issue_decisions) if args.issue_decisions else {}
    disposition = reviews_dir / "首轮主审处置.json"
    confirmed = set(read(disposition).get("confirmed_blocking", [])) if disposition.is_file() else set()
    draft = copy.deepcopy(data)
    images = {i["image_id"]: i for i in draft["images"]}
    issues = {i["issue_id"]: i for i in draft["issues"]}
    results = []
    for card in cards:
        iid = card["image_id"]
        if iid not in selected:
            continue
        image, result, additions = build_page(root, data, frozen_images[iid], card, commit, reviews_dir, decisions,
                                             args.main_review_dir, gate, confirmed)
        results.append(result)
        if image is None:
            continue
        for addition in additions:
            if addition["issue_id"] not in issues:
                draft["issues"].append(addition)
                issues[addition["issue_id"]] = addition
        active = [r for r in image["dot_reviews"] if r.get("batch_id") == image["review_batch"]["batch_id"]]
        verified_reads = active + ([image["main_review"]] if image.get("main_review") and not gate.main_review_errors(image) else [])
        changes = decisions.get("historical_issue_reassessments", {}).get(iid, {}).copy()
        for review in active:
            changes.update(review.get("blocking_reassessments", {}))
        for issue_id, declaration in changes.items():
            issue = issues.get(issue_id)
            errors = (["不存在或未关联该图的issue"] if not issue or iid not in issue.get("image_ids", []) else
                      validate_issue_decision(declaration, issue, image, verified_reads, gate))
            if errors:
                result["integration_blockers"] += [issue_id + "：" + e for e in errors]
            else:
                issue.setdefault("reassessments", {})[iid] = copy.deepcopy(declaration)
        result["old_issue_plan"] = old_issue_plan(draft["issues"], image, active)
        result["old_issue_status_counts"] = dict(Counter(i["status"] for i in result["old_issue_plan"]))
        result["gate_errors"] = gate.image_record_errors(draft, image)
        result["apply_record_only_ready"] = not result["integration_blockers"]
        result["release_ready"] = False
        images[iid].clear()
        images[iid].update(image)
    structure_errors = gate.check_manifest(draft)
    summary = {"mode": "apply" if args.apply else "dry-run", "policy_version": POLICY,
               "source_commit": commit, "authorized_at": AUTHORIZED_AT,
               "pages": len(results), "record_only_ready": sum(r.get("apply_record_only_ready", False) for r in results),
               "integration_blocked": sum(bool(r["integration_blockers"]) for r in results),
               "three_current_actual_passes": sum(r.get("legitimate_current_pass_streak", 0) >= 3 for r in results),
               "release_ready": 0, "manifest_modified": False, "model_calls": 0, "image_reads": 0,
               "image_copies": 0, "structure_errors": structure_errors}
    report = {"summary": summary, "manifest": relative(root, manifest), "frozen": str(args.frozen.resolve()),
              "authorization_evidence": AUTH_EVIDENCE,
              "apply_contract": "只登记经审阅的图位；原始报告/评分/问题/返修/预算不改写；旧问题候选不自动定级；不拷贝图，不发布",
              "decision_input_schema": {"blocking_reassessments": "image_id -> 原轮号字符串 -> issue_id -> declaration",
                                        "historical_issue_reassessments": "image_id -> issue_id -> declaration"},
              "pages": results}
    rejected = args.apply and (structure_errors or any(r["integration_blockers"] for r in results))
    if args.apply and not rejected:
        if manifest.read_text(encoding="utf-8") != raw_manifest:
            raise RuntimeError("清单在核验期间被其他进程更改，拒绝覆盖；重跑dry-run")
        if draft != data:
            draft["updated_at"] = datetime.now(timezone.utc).isoformat()
            encoded = json.dumps(draft, ensure_ascii=False, indent=2) + "\n"
            with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=manifest.parent, delete=False) as stream:
                temp_path = Path(stream.name)
                stream.write(encoded)
            try:
                os.replace(temp_path, manifest)
            finally:
                if temp_path.exists():
                    temp_path.unlink()
            summary["manifest_modified"] = True
    if args.group_output:
        group_path = args.group_output.resolve()
        if group_path in {manifest, args.frozen.resolve(), output}:
            raise ValueError("问题分组输出不得覆盖清单、冻结输入或dry-run")
        roster = args.group_roster or args.frozen.parent / "当前确认74页清单.json"
        groups = build_issue_groups(report, draft, root, roster.resolve() if roster.is_file() else None)
        group_path.parent.mkdir(parents=True, exist_ok=True)
        group_path.write_text(json.dumps(groups, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        summary["issue_grouping"] = groups["summary"]
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({**summary, "report": str(output)}, ensure_ascii=False))
    return 2 if rejected else 0


if __name__ == "__main__":
    raise SystemExit(main())
