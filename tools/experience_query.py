#!/usr/bin/env python3
"""Query image decisions or search archived text without opening image files."""
import argparse
import json
import re
from pathlib import Path


def records(root, kind):
    for shard in sorted(root.glob(kind + '-*.jsonl')):
        with shard.open(encoding='utf-8') as stream:
            for line in stream:
                yield json.loads(line)


def image_evidence(root, image_id):
    image_id = image_id.upper()
    if re.fullmatch(r'F[0-9]{5}', image_id):
        evidence_files = [root / 'image-decisions.json']
    elif re.fullmatch(r'N[0-9]{8}_[0-9]{3}', image_id):
        evidence_files = sorted((root / '精选收录记录').glob(f'{image_id[1:9]}_*.json'))
    else:
        raise SystemExit('图片ID示例为 F00070 或 N20261121_006。')

    matches = []
    for evidence_file in evidence_files:
        decisions = json.loads(evidence_file.read_text(encoding='utf-8'))
        matches.extend((evidence_file, row) for row in decisions['images'] if row['id'] == image_id)
    if len(matches) != 1:
        raise SystemExit(f'未找到唯一图片ID：{image_id}')

    evidence_file, observation = matches[0]
    retained = json.loads((root / 'curated-images.json').read_text(encoding='utf-8'))
    files = [row for row in retained if row['id'] == image_id]
    if len(files) != int(observation['selected']):
        raise SystemExit(f'图片ID的保留状态与文件清单不一致：{image_id}')
    current_file = None
    if files:
        path = files[0]['path']
        current_file = {'path': path, 'exists': (root / path).is_file(),
                        'asset_kind': files[0]['asset_kind']}
    return {'id': image_id, 'evidence_file': evidence_file.relative_to(root).as_posix(),
            'observation': observation, 'retained_file': current_file,
            'original_source_is_historical': True,
            'note': '只读取JSON文字与文件存在性；审核判断不是本次看图结论，保留不等于用户批准。'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--find', help='原始路径包含的文字')
    group.add_argument('--read', help='精确原始路径，输出对应完整正文')
    group.add_argument('--grep', help='正文包含的文字，输出关联原始路径')
    group.add_argument('--image-id', help='图片ID对应的审核文字、历史来源及实际保留路径；不读取图片')
    parser.add_argument('--archive', help='同名文件限定来源ZIP')
    parser.add_argument('--limit', type=int, default=30)
    args = parser.parse_args()
    assert args.limit > 0
    repository = Path(__file__).resolve().parents[1]
    if args.image_id is not None:
        if args.archive:
            parser.error('--archive 只用于历史文字来源，不能与 --image-id 合用。')
        print(json.dumps(image_evidence(repository, args.image_id), ensure_ascii=False, indent=2))
        return
    root = repository / 'experience'
    matched = set()
    if args.grep is not None:
        for row in records(root, 'bodies'):
            if args.grep in row['text']:
                matched.add(row['body_id'])
    sources = []
    for row in records(root, 'sources'):
        path = row['path']
        if args.archive and row.get('archive') != args.archive:
            continue
        if ((args.find is not None and args.find in path)
                or (args.read is not None and args.read == path)
                or (args.grep is not None and row['body_id'] in matched)):
            sources.append(row)
    if args.read is None:
        for row in sources[:args.limit]:
            print(json.dumps(row, ensure_ascii=False))
        print(f'共 {len(sources)} 个来源；显示 {min(len(sources), args.limit)} 个。')
        return
    if not sources:
        raise SystemExit('未找到该原始路径；先用 --find 定位。')
    ids = {row['body_id'] for row in sources}
    chunks = {bid: {} for bid in ids}
    counts = {}
    for row in records(root, 'bodies'):
        bid = row['body_id']
        if bid in ids:
            chunks[bid][row['chunk_index']] = row['text']
            counts[bid] = row['chunk_count']
    for bid in sorted(ids):
        assert len(chunks[bid]) == counts[bid]
        if len(ids) > 1:
            print(f'\n--- 不同历史正文 {bid} ---\n')
        print(''.join(chunks[bid][n] for n in range(counts[bid])), end='\n')


if __name__ == '__main__':
    main()
