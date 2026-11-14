"""用户反馈到 Personal KB 的窄适配层。

KB 是可恢复的旁作用；本地用户裁决回执才是反馈入口的权威状态。
适配器只负责解析脚本、调用一个稳定函数并把结果归一化，不让 KB
异常穿透本地归档流程。
"""
from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
from typing import Any


def _script_path(root: Path) -> Path:
    return root.parent / ".agents" / "skills" / "personal-kb" / "scripts" / "kb_outcome_event.py"


def link_feedback(*, feedback: dict[str, Any], spec: dict[str, Any], root: Path) -> dict[str, Any]:
    """尝试补写 KB 链路，始终返回可写入本地 receipt 的结果契约。

    ``linked`` 表示 KB 已持久化；``skipped`` 表示没有唯一、真实的
    generation outcome；``unavailable`` 表示脚本或导入环境不可用；
    ``failed`` 表示调用或持久化失败；``conflict`` 表示 KB 已有不同身份
    的事件且未被覆盖；``pending`` 保留给适配器未来报告
    的可重试状态。任何非 linked 结果都不会宣称同步成功。
    """
    script = _script_path(root)
    if not script.is_file():
        return {"status": "unavailable", "reason": "kb_outcome_event.py unavailable"}
    try:
        module_spec = importlib.util.spec_from_file_location("twilight_kb_outcome_event", script)
        if module_spec is None or module_spec.loader is None:
            return {"status": "unavailable", "reason": "kb outcome module unavailable"}
        if str(script.parent) not in sys.path:
            sys.path.insert(0, str(script.parent))
        module = importlib.util.module_from_spec(module_spec)
        module_spec.loader.exec_module(module)
        append = getattr(module, "append_generation_feedback", None)
        if not callable(append):
            return {"status": "unavailable", "reason": "append_generation_feedback unavailable"}
        linked = append(
            event_id=feedback["event_id"],
            task_id=spec["task_id"],
            output_sha256=feedback["output_sha256"],
            user_verdict="mixed" if feedback["verdict"] == "accepted" and feedback["scope"] != ["PAGE"] else feedback["verdict"],
            scope=feedback["scope"],
            evidence_path=feedback["evidence"]["path"],
            evidence_quote=feedback["evidence"]["quote"],
        )
    except (ImportError, ModuleNotFoundError) as exc:
        return {"status": "unavailable", "reason": f"kb import failed: {exc}"}
    except Exception as exc:  # KB is advisory; preserve the exact failure for recovery.
        conflict_hint = f"{type(exc).__name__}: {exc}".lower()
        if "conflict" in conflict_hint or "different feedback identity" in conflict_hint or "already exists" in conflict_hint:
            return {"status": "conflict", "reason": f"kb identity conflict: {type(exc).__name__}: {exc}"}
        return {"status": "failed", "reason": f"kb append failed: {type(exc).__name__}: {exc}"}
    if linked is None:
        return {"status": "skipped", "reason": "no exact task/output generation outcome with real retrieval application"}
    if isinstance(linked, dict) and linked.get("status") in {"pending", "skipped", "unavailable", "failed"}:
        return dict(linked)
    return {
        "status": "linked",
        "event_id": linked.get("event_id", feedback["event_id"]),
        "supersedes": linked.get("supersedes_event_ids", []),
    }
