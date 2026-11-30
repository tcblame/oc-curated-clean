#!/usr/bin/env python3
"""登记三张真实原生编辑的完整确认；默认dry-run，不改图、不关闭旧问题。"""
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
OUT = Path('/mnt/c/Users/15875/.codex/visualizations/2026/11/30/01a22ae8-ca12-7771-949e-750ddb72c01b/74页重审_20261130')
IDS = {'DS20261126-05-P06', 'DS20261126-08-P02', 'DS20261126-09-P06'}


def read(path):
    return json.loads(Path(path).read_text())


def save(path, data):
    path = Path(path)
    with tempfile.NamedTemporaryFile('w', encoding='utf-8', dir=path.parent, delete=False) as stream:
        temp = Path(stream.name)
        stream.write(json.dumps(data, ensure_ascii=False, indent=2) + '\n')
    os.replace(temp, path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', type=Path, default=ROOT)
    parser.add_argument('--output', type=Path, default=BASE / '原生三页整合核验.json')
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    root = args.repo.resolve()
    spec = importlib.util.spec_from_file_location('current_integration', BASE / '整合清单重审.py')
    integration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(integration)
    gate = integration.load_gate(root)
    manifest = root / integration.MANIFEST_REL
    original = manifest.read_text()
    data = json.loads(original)
    draft = copy.deepcopy(data)
    cards = {c['image_id']: c for c in read(OUT / '当前确认74页清单.json')['pages']}
    issues = {i['issue_id']: i for i in draft['issues']}
    rows = []
    for image in draft['images']:
        iid = image['image_id']
        if iid not in IDS:
            continue
        card = cards[iid]
        batch = image['review_batch']
        bid = batch['batch_id']
        errors = []
        if (card.get('review_batch_id') != bid or batch.get('policy_version') != 'reader-impact-v1'
                or (image['version'], image['identity']['sha256']) != (card['version'], card['image_sha256'])):
            errors.append('当前真实原生方案/身份与审核卡不一致')
        source = Path(card['image_path'])
        if (source.stat().st_size, source.stat().st_mtime_ns) != (card['bytes'], card['mtime_ns']):
            errors.append('当前模型原图登记已变')
        for folder in sorted(BASE.glob('第*轮')):
            path = folder / (iid + '.json')
            if not path.is_file():
                continue
            review = read(path)
            if review.get('batch_id') != bid:
                continue
            errors += gate.critical_review_errors(review) + gate.context_errors(review, batch_read=True)
            proof_path = root / review.get('context_evidence', '')
            if not proof_path.is_relative_to(root) or not proof_path.is_file():
                errors.append('缺少仓库内的实际独立读图凭据')
                continue
            trace = read(proof_path)
            source_card = {**card, 'version': review['image_version'], 'image_sha256': review['image_sha256'],
                           'image_path': trace.get('actual_image_path')}
            errors += integration.trace_input_errors(root, trace, source_card)
            if (trace.get('session_meta', {}).get('id') != review.get('context_id')
                    or not trace.get('models')
                    or any(m != {'model': 'gpt-6-luna', 'effort': 'max'} for m in trace['models'])):
                errors.append('原生确认的实际会话/模型凭据不匹配')
            integration.merge_record(image.setdefault('dot_reviews', []), review, errors)
            existing = next((r for r in image.get('dot_repairs', [])
                             if r.get('batch_id') == bid and r.get('round') == review['round']), None)
            if existing is None:
                if review['outcome'] != 'pass':
                    errors.append('原生未通过轮缺少已有真实修复；本工具不编造返修')
                else:
                    image.setdefault('dot_repairs', []).append(integration.no_pixel_action(review))
            for issue in review.get('issues', []):
                key = issue.get('issue_id')
                if not key:
                    errors.append('当前真实审核问题缺少ID')
                    continue
                if key not in issues:
                    new = {**copy.deepcopy(issue), 'image_ids': [iid], 'story_id': card['story_id'],
                           'version': review['image_version'], 'verified_sha256': review['image_sha256'],
                           'policy_version': 'reader-impact-v1', 'evidence': review['evidence'],
                           'status': 'open', 'resolutions': {}}
                    if issue.get('severity') == 'advisory' and review['image_version'] == card['version']:
                        new['reassessments'] = {iid: {'policy_version': 'reader-impact-v1', 'severity': 'advisory',
                            'verified_version': card['version'], 'verified_sha256': card['image_sha256'],
                            'evidence': review['evidence'], 'reader_impact': issue['reader_impact']}}
                    draft['issues'].append(new)
                    issues[key] = new
        ordered = sorted((r for r in image['dot_reviews'] if r.get('batch_id') == bid), key=lambda r: r['round'])
        streak = 0
        for r in ordered:
            streak = (streak + 1 if r['outcome'] == 'pass' and
                      (r['image_version'], r['image_sha256']) == (card['version'], card['image_sha256']) else 0)
        if streak >= 3:
            batch.update(status='completed', completed_at=ordered[-1]['reviewed_at'], current_round=ordered[-1]['round'])
        else:
            errors.append('当前原生像素尚不足三次真实连续完整通过')
        main_path = BASE / '独立主复核' / (iid + '.json')
        if main_path.is_file():
            main_review = read(main_path)
            if image.get('main_review') and image['main_review'] != main_review:
                history = image.setdefault('main_review_history', [])
                if image['main_review'] not in history:
                    history.append(copy.deepcopy(image['main_review']))
            image['main_review'] = main_review
            main_trace = read(root / main_review['context_evidence'])
            errors += integration.trace_input_errors(root, main_trace, card)
        errors += gate.review_errors(image) + gate.main_review_errors(image)
        image.update(state='reader_impact_confirmed_pending_issue_dispositions', release_eligible=False,
                     next_action='真实确认与主复核已登记；逐项处置旧问题后才进入整批入库')
        rows.append({'image_id': iid, 'batch_id': bid, 'version': card['version'],
                     'actual_rounds': [r['round'] for r in ordered], 'actual_current_pass_streak': streak,
                     'actual_repaired_rounds': [r['round'] for r in image['dot_repairs']
                                               if r.get('batch_id') == bid and r.get('action') == 'repaired'],
                     'errors': errors, 'unresolved_issue_errors': gate.image_record_errors(draft, image)})
    structural = gate.check_manifest(draft)
    blocked = structural or any(r['errors'] for r in rows) or len(rows) != 3
    modified = False
    if args.apply and not blocked:
        if manifest.read_text() != original:
            raise RuntimeError('清单被其他进程更改，拒绝覆盖')
        if draft != data:
            draft['updated_at'] = datetime.now(timezone.utc).isoformat()
            save(manifest, draft)
            modified = True
    report = {'mode': 'apply' if args.apply else 'dry-run', 'at': datetime.now(timezone.utc).isoformat(),
              'source_identity_and_repairs_preserved': True, 'old_issues_automatically_closed': 0,
              'model_calls': 0, 'image_reads': 0, 'image_copies': 0, 'rows': rows,
              'structure_errors': structural, 'apply_blocked': bool(blocked), 'manifest_modified': modified}
    save(args.output, report)
    print(json.dumps({'mode': report['mode'], 'apply_blocked': bool(blocked), 'manifest_modified': modified,
                      'pages': [{k: r[k] for k in ['image_id', 'actual_rounds', 'actual_current_pass_streak', 'actual_repaired_rounds', 'errors']} for r in rows]}, ensure_ascii=False))
    return 1 if args.apply and blocked else 0


if __name__ == '__main__':
    raise SystemExit(main())
