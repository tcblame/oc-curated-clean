#!/usr/bin/env python3
"""只应用父Agent已明确采纳的逐问题决定；默认dry-run，不改审核或像素。"""
from __future__ import annotations

import argparse
import copy
from datetime import datetime, timezone
import importlib.util
import json
import os
from pathlib import Path
import tempfile

BASE = Path(__file__).resolve().parent
ROOT = BASE.parents[3]


def save(path, data):
    path = Path(path)
    with tempfile.NamedTemporaryFile('w', encoding='utf-8', dir=path.parent, delete=False) as stream:
        temp = Path(stream.name)
        stream.write(json.dumps(data, ensure_ascii=False, indent=2) + '\n')
    os.replace(temp, path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', type=Path, default=ROOT)
    parser.add_argument('--decisions', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    root = args.repo.resolve()
    spec = importlib.util.spec_from_file_location('accepted_issue_integration', BASE / '整合清单重审.py')
    integration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(integration)
    # 本次进程内复用未变文本的解析，不跳过路径/大小/mtime检查或更改证据语义。
    original_read, cache = integration.read, {}

    def cached_read(path):
        p = Path(path)
        st = p.stat()
        key = (str(p), st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
        if key not in cache:
            cache[key] = original_read(p)
        return cache[key]

    integration.read = cached_read
    gate = integration.load_gate(root)
    manifest = root / integration.MANIFEST_REL
    original = manifest.read_text()
    data = json.loads(original)
    draft = copy.deepcopy(data)
    decisions = json.loads(args.decisions.read_text())
    if decisions.get('parent_acceptance') != 'main':
        raise ValueError('输入须为主Agent明确采纳的决定，不能直接应用子Agent候选')
    images = {i['image_id']: i for i in draft['images']}
    issues = {i['issue_id']: i for i in draft['issues']}
    errors, accepted, changed = [], [], []
    for iid, declarations in decisions.get('historical_issue_reassessments', {}).items():
        image = images.get(iid)
        if not image or iid == 'DS20261126-02-P03':
            errors.append({'image_id': iid, 'errors': ['不在本轮可处置图位，或仍受旧unknown请求阻塞']})
            continue
        source_errors = gate.review_errors(image) + gate.main_review_errors(image)
        if source_errors:
            errors.append({'image_id': iid, 'errors': source_errors})
            continue
        bid = image['review_batch']['batch_id']
        actual = [r for r in image.get('dot_reviews', []) if r.get('batch_id') == bid]
        actual.append(image['main_review'])
        for issue_id, declaration in declarations.items():
            issue = issues.get(issue_id)
            problems = (['原问题不存在或不关联本图'] if not issue or iid not in issue.get('image_ids', []) else
                        integration.validate_issue_decision(declaration, issue, image, actual, gate))
            if problems:
                errors.append({'image_id': iid, 'issue_id': issue_id, 'errors': problems})
                continue
            resolved = (issue.get('resolutions') or {}).get(iid, {})
            if resolved.get('status') == 'resolved' and resolved.get('verified_version') == image['version']:
                accepted.append({'image_id': iid, 'issue_id': issue_id, 'action': 'preserved_existing_actual_resolution'})
                continue
            previous = issue.get('reassessments')
            if previous is not None and not isinstance(previous, dict):
                errors.append({'image_id': iid, 'issue_id': issue_id, 'errors': ['既有重分级字段类型异常，拒绝覆盖']})
                continue
            if previous is None:
                issue['reassessments'] = {}
            if issue['reassessments'].get(iid) != declaration:
                issue['reassessments'][iid] = copy.deepcopy(declaration)
                changed.append(issue_id)
            accepted.append({'image_id': iid, 'issue_id': issue_id, 'action': 'current_policy_advisory_only'})
    structural = gate.check_manifest(draft)
    modified = False
    if args.apply and not errors and not structural:
        if manifest.read_text() != original:
            raise RuntimeError('清单在验证期间改变，拒绝覆盖')
        if draft != data:
            draft['updated_at'] = datetime.now(timezone.utc).isoformat()
            save(manifest, draft)
            modified = True
    scope = set(draft['review_policy']['reader_impact_rereview']['page_ids']) - {'DS20261126-02-P03'}
    remaining = [{'image_id': iid, 'record_errors': gate.image_record_errors(draft, images[iid])} for iid in sorted(scope)]
    report = {'at': datetime.now(timezone.utc).isoformat(), 'mode': 'apply' if args.apply else 'dry-run',
              'decisions': str(args.decisions.resolve()), 'accepted_count': len(accepted), 'changed_issue_count': len(changed),
              'errors': errors, 'structure_errors': structural, 'manifest_modified': modified,
              'raw_outcomes_changed': False, 'issue_status_fields_changed': False, 'pixels_changed': False,
              'image_reads': 0, 'model_calls': 0, 'release_eligible_flags_changed': False,
              'fully_record_eligible_pages': sum(not r['record_errors'] for r in remaining),
              'remaining_record_errors': sum(len(r['record_errors']) for r in remaining),
              'accepted': accepted, 'remaining_by_page': remaining}
    save(args.output, report)
    print(json.dumps({k: report[k] for k in ['mode', 'accepted_count', 'changed_issue_count', 'fully_record_eligible_pages',
                                          'remaining_record_errors', 'manifest_modified']}, ensure_ascii=False))
    if errors or structural:
        print(json.dumps({'errors': errors[:8], 'structure_errors': structural}, ensure_ascii=False))
    return 2 if errors or structural else 0


if __name__ == '__main__':
    raise SystemExit(main())
