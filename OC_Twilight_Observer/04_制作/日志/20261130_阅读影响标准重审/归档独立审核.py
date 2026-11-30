#!/usr/bin/env python3
"""核原始会话的单图输入与型号，再归档独立审核；不改图片或沿用旧通过。"""
import argparse
from collections import Counter, defaultdict
from datetime import datetime, timezone
import importlib.util
import json
from pathlib import Path
import sys


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def update_main_index(path, record):
    if path.exists():
        current = json.loads(path.read_text())
        stamp = lambda r: datetime.fromisoformat(r['reviewed_at'].replace('Z', '+00:00'))
        if stamp(current) > stamp(record):
            return
    write(path, record)


def locate_session(thread_id):
    roots = [Path('/mnt/c/Users/15875/.codex/sessions/2026/11/30'), Path('/home/tcblame/.codex/sessions/2026/11/30')]
    found = [p for root in roots if root.exists() for p in root.glob(f'*{thread_id}.jsonl')]
    if len(found) != 1:
        raise ValueError(f'无法唯一定位本次原始会话：{thread_id}')
    return found[0]


def actual_read_trace(thread_id, expected_image_inputs=1):
    path = locate_session(thread_id)
    result = {'session_jsonl': str(path), 'image_inputs': [], 'models': []}
    for number, line in enumerate(path.open(), 1):
        event = json.loads(line)
        payload = event.get('payload', {})
        if event.get('type') == 'session_meta':
            result['session_meta'] = {k: payload.get(k) for k in ['id', 'timestamp', 'cwd', 'source', 'parent_thread_id', 'agent_path']}
        if event.get('type') == 'turn_context':
            result['models'].append({'model': payload.get('model'), 'effort': payload.get('effort') or payload.get('reasoning_effort')})
        if event.get('type') == 'response_item' and payload.get('type') == 'message':
            for item in payload.get('content', []):
                if item.get('type') in ['input_image', 'image']:
                    url = item.get('image_url') or item.get('url') or ''
                    if isinstance(url, dict):
                        url = url.get('url', '')
                    result['image_inputs'].append({'jsonl_line': number, 'timestamp': event.get('timestamp'), 'encoded_chars': len(url) if isinstance(url, str) else None})
    if result.get('session_meta', {}).get('id') != thread_id or len(result['image_inputs']) != expected_image_inputs:
        raise ValueError(f'本轮实际图像输入数与预登记不符：{thread_id}')
    if not result['models'] or any(x != {'model': 'gpt-6-luna', 'effort': 'max'} for x in result['models']):
        raise ValueError(f'未核实Luna Max：{thread_id}')
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--repo', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--round', type=int, required=True)
    parser.add_argument('--story')
    parser.add_argument('--roster', type=Path)
    parser.add_argument('--phase', choices=['confirmation', 'main'], default='confirmation')
    args = parser.parse_args()
    base = args.repo / 'OC_Twilight_Observer/04_制作/日志/20261130_阅读影响标准重审'
    sys.path.insert(0, str(args.repo / 'OC_Twilight_Observer/04_制作/工具'))
    spec = importlib.util.spec_from_file_location('reader_gate_archive', args.repo / 'OC_Twilight_Observer/04_制作/工具/漫画生产清单.py')
    gate = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gate)
    cards = json.loads((args.roster or args.output / '冻结74页清单.json').read_text())['pages']
    cards = {c['image_id']: c for c in cards if not args.story or c['story_id'] == args.story}
    imported = []
    label = '独立主复核' if args.phase == 'main' else f'第{args.round:02d}轮'
    pattern = '**/完整审核.json' if args.phase == 'main' else '*/完整审核.json'
    for source in sorted((args.output / label).glob(pattern)):
        raw = json.loads(source.read_text())
        iid = raw['image_id']
        if iid not in cards:
            continue
        card = cards[iid]
        if args.phase == 'main' and raw.get('image_version') != card['version']:
            continue
        epoch = raw.get('execution', {}).get('main_review_epoch', 0)
        suffix = f'_复核{epoch:02d}' if epoch else ''
        name = f'{iid}_{card["version"]}{suffix}.json' if args.phase == 'main' else f'{iid}.json'
        destination = base / label / name
        if destination.exists():
            previous = json.loads(destination.read_text())
            if (previous['image_version'], previous['image_sha256']) != (card['version'], card['image_sha256']):
                raise ValueError('不覆盖不同版本已归档实读：' + iid)
            imported.append(previous)
            if args.phase == 'main':
                update_main_index(base / label / f'{iid}.json', previous)
            continue
        execution = raw['execution']
        trace = actual_read_trace(execution['thread_id'], expected_image_inputs=execution.get('image_input_count', 1))
        stat = Path(card['image_path']).stat()
        if (stat.st_size, stat.st_mtime_ns) != (card['bytes'], card['mtime_ns']):
            raise ValueError('原图已变：' + iid)
        evidence = destination.relative_to(args.repo).as_posix()
        creation = base / '读图凭据' / label / name
        method = ('one_full_original_plus_approved_identity_reference' if execution.get('approved_reference_inputs') else
                  'one_full_original_plus_registered_diagnostic_crop' if execution.get('diagnostic_inputs') else
                  'single_initial_original_image_attachment')
        write(creation, {**trace, 'image_id': iid, 'image_version': card['version'], 'image_sha256': card['image_sha256'], 'actual_image_path': card['image_path'], 'read_method': method,
                         'registered_diagnostic_inputs': execution.get('diagnostic_inputs', []),
                         'registered_approved_reference_inputs': execution.get('approved_reference_inputs', []),
                         'note': '完整原图为第一附件；如有第二附件，按登记用途区分同源诊断裁切与批准身份参考。未声称view_image调用，无图片数据进入本文件。'})
        started = execution.get('started_at') or trace['session_meta']['timestamp']
        ended = execution.get('completed_at') or datetime.fromtimestamp(Path(execution['events']).stat().st_mtime, timezone.utc).isoformat()
        record = {k: v for k, v in raw.items() if k != 'execution'}
        local_round = args.round - card.get('confirmation_starts_at_round', 1) + 1 if args.phase == 'confirmation' else args.round
        record.update(image_id=iid, batch_id=card.get('review_batch_id', f'READERIMPACT-20261130:{iid}'), batch_round_id=f'WEIYANG-20261126-READER-IMPACT-R{args.round:02d}', round=local_round,
                      image_version=card['version'], image_sha256=card['image_sha256'], image_path=card['image_path'],
                      reviewer='main' if args.phase == 'main' else 'Luna Max',
                      reviewer_model='Luna Max', actual_reader=execution['thread_id'], reviewer_role='independent_reviewer',
                      context_mode='fresh_session', context_id=execution['thread_id'], context_evidence=creation.relative_to(args.repo).as_posix(),
                      history_inherited=False, memory_attached=None, previous_reviews_visible=None, kb_used=False,
                      opened_image=True, opened_at=started, reviewed_at=ended, review_scope='full_image',
                      decision_basis='current_image_and_acceptance', prior_verdict_used_as_evidence=False,
                      focus=['identity_outfit', 'balloons_reading', 'continuity_regression'][(args.round - 1) % 3], evidence=evidence,
                      input_read_method=method, original_report=str(source), source_manifest_commit=card['source_commit'],
                      review_phase=args.phase, source_global_review_round=args.round)
        if args.phase == 'main':
            record['reviewed_through_round'] = card['reviewed_through_round']
            record['main_review_epoch'] = epoch
        record['issue_ids'] = []
        for n, issue in enumerate(record['issues'], 1):
            issue_id = (f'READERIMPACT-MAIN-{iid}-{card["version"]}-{execution["thread_id"]}-{n:02d}'
                        if args.phase == 'main' else f'READERIMPACT-{iid}-R{args.round:02d}-{n:02d}')
            issue['issue_id'] = issue_id
            record['issue_ids'].append(issue_id)
        errors = gate.critical_review_errors(record) + gate.context_errors(record, batch_read=True)
        if errors:
            raise ValueError(iid + ': ' + '; '.join(errors))
        write(destination, record)
        if args.phase == 'main':
            # 固定版本报告是不可变证据；无版本名文件只是当前版本索引，供整合器读取。
            update_main_index(base / label / f'{iid}.json', record)
        imported.append(record)
    counts = Counter(r['outcome'] for r in imported)
    summary = {'policy_version': 'reader-impact-v1', 'round': args.round, 'phase': args.phase, 'scope_story': args.story, 'verified_original_reads': len(imported), 'outcomes': dict(counts),
               'all_five_categories_checked': all(set(r['checked_categories']) == gate.FOCUSES for r in imported),
               'same_context_reused_for_same_page': False, 'source_identity_rechecked_by': 'unchanged original path, size and mtime; prior registered SHA reused',
               'note': '本轮实读结论，不等于三次确认或生产主复核放行。'}
    name = f'{args.story}_{label}核验.json' if args.story else f'{label}核验.json'
    write(base / name, summary)
    print(json.dumps(summary, ensure_ascii=False))


if __name__ == '__main__':
    main()
