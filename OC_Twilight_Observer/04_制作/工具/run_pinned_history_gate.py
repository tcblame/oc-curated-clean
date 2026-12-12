"""Opt-in, local read-only entry into existing historical evidence gates."""
import argparse
import json
import os
from pathlib import Path
import sys

from pinned_historical_reads import PinnedHistoricalReads
from 漫画清单存储 import check_git_bridge, read_bytes
from 漫画生产清单 import (MANIFEST, ROOT, batch_gate, recovered_historical_repairs,
                         staged_gate)
from 漫画提示词留档 import prompt_archive_gate


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("gate", choices=("prompt-work", "prompt-staged", "batch-review", "staged"))
    p.add_argument("--repo", type=Path, required=True)
    p.add_argument("--trusted-tip", required=True)
    p.add_argument("--commit-map", type=Path, required=True)
    p.add_argument("--map-sha256", required=True)
    p.add_argument("--evidence-spec", type=Path, required=True)
    p.add_argument("--spec-sha256", required=True)
    p.add_argument("--image")
    p.add_argument("--work-order")
    x = p.parse_args(argv)
    try:
        os.environ["GIT_OPTIONAL_LOCKS"] = "0"
        root = x.repo.resolve(strict=True)
        h = PinnedHistoricalReads(root, commit_map=x.commit_map, map_sha256=x.map_sha256,
                                  trusted_tip=x.trusted_tip, evidence_spec=x.evidence_spec,
                                  spec_sha256=x.spec_sha256)
        h.anchor(root, "HEAD")
        current = (root / MANIFEST.relative_to(ROOT)).resolve(strict=True)
        if not current.is_relative_to(root):
            raise ValueError("current manifest must be in the authorized local snapshot")
        data = json.loads(read_bytes(current))
        detail = {}
        if x.gate.startswith("prompt-"):
            if x.work_order is not None:
                raise ValueError("prompt mode uses optional --image, not --work-order")
            view = x.gate.split("-", 1)[1]
            errors, detail = prompt_archive_gate(root, data, view=view, image_id=x.image, history=h,
                require_review=True, historical_repairs=recovered_historical_repairs(data, root, history=h))
        elif x.gate == "batch-review":
            # Inspect the original review gate, never execute a historical job or run a submit.
            errors, detail = batch_gate(data, "review", x.image, root=root, work_order=x.work_order, history=h)
        else:
            if x.image:
                raise ValueError("--image is not available for the staged gate")
            # 本地提交不像 Dot 的候选树，暂存时就必须已经同步好镜像。
            check_git_bridge(root)
            errors = staged_gate(data, root, work_order=x.work_order, history=h)
        h.anchor(root, "HEAD")
        result = {"ok": not errors, "errors": errors, "detail": detail}
    except (OSError, ValueError, KeyError, TypeError) as exc:
        result = {"ok": False, "errors": [str(exc)]}
    result.update(map_sha256=x.map_sha256, spec_sha256=x.spec_sha256, trusted_tip=x.trusted_tip,
                  publish_authorized=False, request_replayed=False)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
