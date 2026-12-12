#!/usr/bin/env python3
"""在只支持 UTF-8、小文件的 GitHub 连接器中无损读取原件；不生图。"""
from __future__ import annotations
import argparse
import base64
import gzip
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import sys
import tempfile

BEGIN = 'OC_GIT_TEXT_BRIDGE_V1_BEGIN\n'
END = '\nOC_GIT_TEXT_BRIDGE_V1_END'
INDEX = '读取索引.txt'
CHUNK_CHARS = 96 * 1024
MAX_BYTES = 128 * 1024 * 1024
ID_PATTERN = re.compile(r'[a-zA-Z0-9][a-zA-Z0-9_-]{0,79}\Z')


def contained(root: Path, relative: str) -> Path:
    p = PurePosixPath(relative)
    if p.is_absolute() or '..' in p.parts or '\\' in relative or not p.parts:
        raise ValueError('拒绝仓库外路径')
    result = (root / Path(*p.parts)).resolve()
    if not result.is_relative_to(root.resolve()):
        raise ValueError('拒绝越界或符号链接路径')
    return result


def envelope(value: dict) -> str:
    return BEGIN + json.dumps(value, ensure_ascii=True, separators=(',', ':')) + END + '\n'


def document(text: str) -> dict:
    if not text.startswith(BEGIN) or not text.endswith(END + '\n'):
        raise ValueError('兼容文本不完整或格式不符')
    result = json.loads(text[len(BEGIN):-len(END + '\n')])
    if not isinstance(result, dict) or result.get('schema') != 1:
        raise ValueError('不支持的读取协议')
    return result


def atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
        tmp = Path(f.name)
    try:
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def git_blob(raw: bytes) -> str:
    return hashlib.sha1(b'blob ' + str(len(raw)).encode() + b'\0' + raw).hexdigest()


def export(root: Path, bridge: Path, assets: dict[str, str], known: dict[str, str], *,
           only: bool = False, refresh_id: str | None = None) -> dict:
    index_path = bridge / INDEX
    if only and not index_path.is_file():
        raise ValueError('增量导出需要当前提交的完整读取索引')
    old = document(index_path.read_text()) if index_path.exists() else {'entries': {}}
    entries = dict(old['entries'])
    if only:
        if refresh_id is not None:
            if refresh_id not in entries or refresh_id in assets:
                raise ValueError('待刷新 ID 必须已登记，且不能与新增 ID 重复')
            assets = {refresh_id: entries[refresh_id]['source_path'], **assets}
        if known.keys() - assets.keys():
            raise ValueError('摘要只可指定给本次导出的 ID')
    else:
        if refresh_id is not None:
            raise ValueError('指定单项刷新需要 --only')
        assets = {**{key: value['source_path'] for key, value in entries.items()}, **assets}
    if not assets:
        raise ValueError('没有待发布的原件')
    for key, source in assets.items():
        if not ID_PATTERN.fullmatch(key):
            raise ValueError('原件 ID 不合法')
        previous = old['entries'].get(key, {})
        if only and previous and source != previous['source_path']:
            raise ValueError(f'{key} 已登记其他源路径，请为新原件使用新 ID')
        raw = contained(root, source).read_bytes()
        if not 0 < len(raw) <= MAX_BYTES:
            raise ValueError('原件大小超出约定')
        blob = git_blob(raw)
        same_blob = previous.get('source_git_blob') == blob
        if only and previous and key != refresh_id and not same_blob:
            raise ValueError(f'{key} 已登记不同原件，请为新版本使用新 ID')
        if only and key in known and known[key] != hashlib.sha256(raw).hexdigest():
            raise ValueError(f'{key} 的源文件与指定 SHA-256 不符')
        if same_blob and ((only and key != refresh_id) or all(contained(bridge, p['path']).is_file() for p in previous['parts'])):
            entries[key] = previous
            continue
        digest = known.get(key) or (previous.get('sha256') if same_blob else None)
        if digest is not None and not re.fullmatch('[0-9a-f]{64}', digest):
            raise ValueError('已登记原件摘要格式不符')
        digest = digest or hashlib.sha256(raw).hexdigest()
        encoded = base64.b64encode(gzip.compress(raw, mtime=0)).decode('ascii')
        parts = []
        for number, offset in enumerate(range(0, len(encoded), CHUNK_CHARS)):
            data = encoded[offset:offset + CHUNK_CHARS]
            path = f'{key}/{blob[:12]}/part-{number:04d}.txt'
            part = {'schema': 1, 'kind': 'part', 'entry': key, 'number': number, 'data': data}
            atomic(contained(bridge, path), envelope(part).encode('ascii'))
            parts.append({'path': path, 'chars': len(data)})
        predecessors = previous.get('previous_sources', [])
        if previous.get('source_git_blob') and previous['source_git_blob'] != blob:
            predecessors = [{k: previous[k] for k in ('source_git_blob', 'bytes', 'sha256')}] + predecessors
        entries[key] = {'source_path': source, 'source_git_blob': blob, 'bytes': len(raw), 'sha256': digest,
                        'encoding': 'gzip+base64', 'parts': parts, 'previous_sources': predecessors[:8]}
    result = {'schema': 1, 'kind': 'index', 'source_ref': 'same_git_commit_as_this_index',
              'entries': entries, 'restore_program': Path(__file__).read_text(encoding='utf-8')}
    atomic(bridge / INDEX, envelope(result).encode('ascii'))
    # 只移除旧索引明确登记且当前不再引用的生成文本；历史提交中的原件不动。
    keep = {p['path'] for entry in entries.values() for p in entry['parts']}
    for entry in old['entries'].values():
        for part in entry['parts']:
            if part['path'] not in keep:
                contained(bridge, part['path']).unlink(missing_ok=True)
    return result


def _entry_size(entry: dict) -> int:
    size = entry['bytes']
    if type(size) is not int or not 0 < size <= MAX_BYTES or entry['encoding'] != 'gzip+base64':
        raise ValueError('原件大小或编码不符')
    return size


def decode_entry(entry: dict, key: str, load) -> bytes:
    size = _entry_size(entry)
    chunks = []
    for number, part in enumerate(entry['parts']):
        item = document(load(part['path']).decode('ascii'))
        if item.get('kind') != 'part' or item.get('entry') != key or item.get('number') != number:
            raise ValueError('分片编号或原件归属不符')
        data = item['data']
        if len(data) != part['chars'] or len(data) > CHUNK_CHARS:
            raise ValueError('分片缺失、截断或过大')
        chunks.append(data)
    compressed = base64.b64decode(''.join(chunks), validate=True)
    with gzip.GzipFile(fileobj=io.BytesIO(compressed)) as f:
        raw = f.read(size + 1)
    if len(raw) != size or hashlib.sha256(raw).hexdigest() != entry['sha256'] or git_blob(raw) != entry['source_git_blob']:
        raise ValueError('还原原件与登记字节不一致')
    return raw


def restore(root: Path, bridge: Path, key: str, expected_blob: str | None = None) -> dict:
    index = document((bridge / INDEX).read_text(encoding='ascii'))
    entry = index['entries'][key]
    if expected_blob is not None and entry['source_git_blob'] != expected_blob:
        raise ValueError('文本镜像与当前提交原件不一致，必须先刷新')
    size = _entry_size(entry)
    target = contained(root, entry['source_path'])
    cache_name = hashlib.sha256(str(target).encode()).hexdigest() + '.json'
    cache = Path(tempfile.gettempdir()) / 'oc-git-material-verified' / cache_name
    registered = None
    if cache.exists() and target.is_file():
        try:
            registered = json.loads(cache.read_text())
        except (OSError, ValueError):
            registered = None
        stat = target.stat()
        if registered == {'blob': entry['source_git_blob'], 'sha256': entry['sha256'], 'size': stat.st_size, 'mtime_ns': stat.st_mtime_ns}:
            return {'path': str(target), 'bytes': stat.st_size, 'sha256': entry['sha256'], 'reused_verified_file': True}
    raw = decode_entry(entry, key, lambda path: contained(bridge, path).read_bytes())
    upgraded = False
    if target.exists() and target.read_bytes() != raw:
        stat = target.stat()
        cached_unchanged = (isinstance(registered, dict) and registered.get('size') == stat.st_size
                            and registered.get('mtime_ns') == stat.st_mtime_ns)
        # 兼容尚未写本地登记的已发布旧镜像；不覆盖任何未知的本地内容。
        previous_blobs = {p['source_git_blob'] for p in entry.get('previous_sources', [])}
        known_published = registered is None and bool(previous_blobs) and git_blob(target.read_bytes()) in previous_blobs
        if not (cached_unchanged or known_published):
            raise ValueError('目标已有不同文件，拒绝覆盖')
        upgraded = True
    if not target.exists() or upgraded:
        atomic(target, raw)
    stat = target.stat()
    atomic(cache, json.dumps({'blob': entry['source_git_blob'], 'sha256': entry['sha256'], 'size': stat.st_size, 'mtime_ns': stat.st_mtime_ns}).encode())
    return {'path': str(target), 'bytes': size, 'sha256': entry['sha256'], 'reused_verified_file': False, 'updated_verified_previous_version': upgraded}


def pairs(values: list[str]) -> dict[str, str]:
    result = {}
    for value in values:
        key, sep, val = value.partition('=')
        if not sep or not val or key in result:
            raise ValueError('参数须为唯一 ID=值')
        result[key] = val
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['export', 'restore'])
    parser.add_argument('--repo-root', type=Path, required=True)
    parser.add_argument('--bridge-dir', type=Path, required=True)
    parser.add_argument('--asset', action='append', default=[])
    parser.add_argument('--known-sha', action='append', default=[])
    parser.add_argument('--only', action='store_true', help='export 只处理本次指定的项目，沿用固定提交中的其余索引条目')
    parser.add_argument('--id', help='还原已登记 ID；export --only 时按该 ID 的登记源路径刷新')
    parser.add_argument('--expected-git-blob')
    args = parser.parse_args()
    if args.action == 'export':
        result = export(args.repo_root.resolve(), args.bridge_dir.resolve(), pairs(args.asset), pairs(args.known_sha),
                        only=args.only, refresh_id=args.id)
        print(json.dumps({'entries': len(result['entries']), 'parts': sum(len(e['parts']) for e in result['entries'].values())}))
    else:
        if args.only:
            parser.error('--only 仅用于 export')
        if not args.id:
            parser.error('restore需要--id')
        result = restore(args.repo_root.resolve(), args.bridge_dir.resolve(), args.id, args.expected_git_blob)
        print(json.dumps(result, ensure_ascii=False))
        print(result['path'])


if __name__ == '__main__':
    try:
        main()
    except (ValueError, KeyError, OSError) as exc:
        print(f'读取失败：{exc}', file=sys.stderr)
        sys.exit(1)
