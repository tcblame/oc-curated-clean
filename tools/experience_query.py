#!/usr/bin/env python3
"""Search archived text by original path or read its sanitized complete body."""
import argparse
import json
from pathlib import Path


def records(root, kind):
    for shard in sorted(root.glob(kind + '-*.jsonl')):
        with shard.open(encoding='utf-8') as stream:
            for line in stream:
                yield json.loads(line)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--find', help='原始路径包含的文字')
    group.add_argument('--read', help='精确原始路径，输出对应完整正文')
    group.add_argument('--grep', help='正文包含的文字，输出关联原始路径')
    parser.add_argument('--archive', help='同名文件限定来源ZIP')
    parser.add_argument('--limit', type=int, default=30)
    args = parser.parse_args()
    assert args.limit > 0
    root = Path(__file__).resolve().parents[1] / 'experience'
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
