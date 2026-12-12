"""在同一生产提交内逐页运行 prompt-plan。快照只在本次子进程中有效。"""
from argparse import Namespace
import json
from pathlib import Path
import subprocess
import sys

from 漫画生产清单 import MANIFEST, ROOT, gate_report, load_gate_inputs, prompt_gate, published_versions
from 漫画清单存储 import MANIFEST as INDEX, PART_DIR


def check_snapshot(tip):
    if subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip() != tip:
        raise ValueError("批量预检的生产头已变化")
    if subprocess.run(["git", "diff", "--quiet", tip, "--", INDEX, PART_DIR], cwd=ROOT).returncode:
        raise ValueError("工作清单与本次固定生产头不符")


def run(tip, checks):
    check_snapshot(tip)
    data, common_errors, history, _ = load_gate_inputs(MANIFEST, "prompt-plan")
    publications = {}

    def published(images, root):
        # 同一份清单可能包含多个独立工单，已入库范围必须按各自图位集合区分。
        scope = frozenset(images)
        if scope not in publications:
            publications[scope] = published_versions(images, root)
        return publications[scope]

    results = []
    for spec in checks:
        args = Namespace(gate="prompt-plan", manifest=MANIFEST, image=spec["image"], request=Path(spec["request"]),
                         story=None, started_at=None, local_facts=[])
        try:
            errors, detail = prompt_gate(args, data, common_errors.copy(), history, published_lookup=published)
        except (AttributeError, IndexError, KeyError, OSError, StopIteration, TypeError, ValueError,
                subprocess.SubprocessError) as exc:
            errors, detail = [f"本页拟发预检异常：{exc}"], {}
        results.append({"check": spec, "exit_code": 1 if errors else 0,
                        "result": gate_report(args.gate, data, detail, errors)})
    check_snapshot(tip)
    return results


if __name__ == "__main__":
    print(json.dumps(run(sys.argv[1], json.load(sys.stdin)), ensure_ascii=False))
