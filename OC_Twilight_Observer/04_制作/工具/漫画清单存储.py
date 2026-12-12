"""漫画生产清单 v1 索引。只切分原始字节，禁止重新序列化历史记录。"""
import base64
import binascii
import hashlib
import json
from pathlib import Path
import re
import subprocess
import tempfile
import zlib

MANIFEST = "OC_Twilight_Observer/04_制作/漫画生产清单.json"
PART_DIR = "OC_Twilight_Observer/04_制作/清单分块"
FORMAT = "oc-comic-manifest-index-v1"
MAX_INDEX = MAX_PART_FILE = 512 * 1024
MAX_RAW = 256 * 1024 * 1024
MAX_PARTS = 4096
MIN_PART_RAW = 224 * 1024
MAX_PART_RAW = 360 * 1024
_DIGEST = re.compile(r"[0-9a-f]{64}")
_PART = re.compile(re.escape(PART_DIR) + r"/([0-9a-f]{64})\.txt")


def _name(digest):
    return f"{PART_DIR}/{digest}.txt"


def _unique_keys(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("清单索引含重复字段")
    return obj


def _index(raw):
    if len(raw) > MAX_RAW:
        raise ValueError("清单过大")
    # 旧版单体常达数十 MB，普通路径不再额外解析整棵 JSON。
    if b'"format"' not in raw and b'"parts"' not in raw:
        return None
    if len(raw) > MAX_INDEX and FORMAT.encode() in raw:
        raise ValueError("清单索引过大")
    obj = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_keys)
    if not isinstance(obj, dict) or ("format" not in obj and not {"parts", "sha256"} <= obj.keys()):
        return None
    if (len(raw) > MAX_INDEX or obj.keys() != {"format", "sha256", "size", "parts"}
            or obj["format"] != FORMAT or type(obj["size"]) is not int
            or not 0 < obj["size"] <= MAX_RAW
            or not isinstance(obj["sha256"], str) or not _DIGEST.fullmatch(obj["sha256"])
            or not isinstance(obj["parts"], list)
            or not 0 < len(obj["parts"]) <= min(MAX_PARTS, obj["size"])
            or obj["size"] > len(obj["parts"]) * MAX_PART_RAW
            or any(not isinstance(s, str) or not _DIGEST.fullmatch(s) for s in obj["parts"])):
        raise ValueError("清单索引格式、版本或大小无效")
    return obj


def is_index(raw: bytes) -> bool:
    return _index(raw) is not None


def part_names(raw: bytes) -> set[str]:
    index = _index(raw)
    return {_name(d) for d in index["parts"]} if index else set()


def _chunks(raw):
    # 换行处用前 128 字节作局部锚点，前文增删后仍可在同一内容处恢复分界。
    # 无换行的超长记录按上限切开，保证不可压缩的片段转 Base64 后也能放下。
    start = 0
    while start < len(raw):
        limit = end = min(len(raw), start + MAX_PART_RAW)
        pos = start + MIN_PART_RAW
        while (pos := raw.find(b"\n", pos, limit) + 1):
            anchor = zlib.crc32(raw[pos - 128:pos]) % 1600 == 0
            if anchor or limit < len(raw):
                end = pos
            if anchor:
                break
        yield raw[start:end]
        start = end


def encode(raw: bytes) -> tuple[bytes, dict[str, bytes]]:
    if not raw or is_index(raw):
        raise ValueError("请提供非空的原始清单")
    parts = {}
    order = []
    for chunk in _chunks(raw):
        digest = hashlib.sha256(chunk).hexdigest()
        order.append(digest)
        name = _name(digest)
        if name not in parts:
            payload = base64.b64encode(zlib.compress(chunk, level=6))
            if len(payload) > MAX_PART_FILE:
                raise ValueError("压缩后的清单分块过大")
            parts[name] = payload
    index = {"format": FORMAT, "size": len(raw), "sha256": hashlib.sha256(raw).hexdigest(), "parts": order}
    return (json.dumps(index, indent=2) + "\n").encode("ascii"), parts


def decode_part(name: str, data: bytes) -> bytes:
    match = _PART.fullmatch(name)
    if not match or not 0 < len(data) <= MAX_PART_FILE:
        raise ValueError(f"清单分块路径或大小无效 {name}")
    decoder = zlib.decompressobj()
    try:
        compressed = base64.b64decode(data, validate=True)
        chunk = decoder.decompress(compressed, MAX_PART_RAW + 1)
    except (binascii.Error, zlib.error) as exc:
        raise ValueError(f"清单分块编码损坏 {name}") from exc
    if (not 0 < len(chunk) <= MAX_PART_RAW or not decoder.eof or decoder.unused_data
            or decoder.unconsumed_tail or base64.b64encode(compressed) != data
            or hashlib.sha256(chunk).hexdigest() != match[1]):
        raise ValueError(f"清单分块解压或摘要校验失败 {name}")
    return chunk


def expand(raw: bytes, load) -> bytes:
    index = _index(raw)
    if index is None:
        return raw
    result = bytearray()
    for digest in index["parts"]:
        name = _name(digest)
        chunk = decode_part(name, load(name))
        if len(result) + len(chunk) > index["size"]:
            raise ValueError("还原清单超过索引声明的大小")
        result.extend(chunk)
    if len(result) != index["size"] or hashlib.sha256(result).hexdigest() != index["sha256"]:
        raise ValueError("还原清单大小或摘要校验失败")
    return bytes(result)


def _read_file(path, limit):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > limit:
        raise ValueError(f"清单文件缺失、过大或非普通文件 {path}")
    with path.open("rb") as stream:
        return stream.read(limit + 1)


def read_bytes(path: Path) -> bytes:
    path = Path(path)
    directory = path.parent / Path(PART_DIR).name

    def load(name):
        if directory.is_symlink():
            raise ValueError(f"清单分块目录不能是符号链接 {directory}")
        return _read_file(directory / Path(name).name, MAX_PART_FILE)

    return expand(_read_file(path, MAX_RAW), load)


def read_git(root: Path, ref: str) -> bytes:
    """固定同一棵 Git 树的对象和文件模式，空 ref 只取暂存区。"""
    args = ["ls-tree", "-rz", "--end-of-options", ref] if ref else ["ls-files", "-sz"]
    listing = subprocess.run(["git", *args, "--", MANIFEST, PART_DIR], cwd=root,
                             stdout=subprocess.PIPE, check=True).stdout
    blobs = {}
    for entry in listing.split(b"\0"):
        if not entry:
            continue
        fields, name = entry.split(b"\t", 1)
        mode, first, second = fields.split()
        if mode in (b"100644", b"100755") and (first == b"blob" if ref else second == b"0"):
            blobs[name] = second if ref else first

    # 每次只读一个有界对象，复用同一个 cat-file 进程。
    with subprocess.Popen(["git", "cat-file", "--batch"], cwd=root, stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE) as git:
        def load(name):
            oid = blobs.get(name.encode("utf-8"))
            if not oid:
                raise ValueError(f"Git 中缺少清单文件或非普通文件 {name}")
            git.stdin.write(oid + b"\n")
            git.stdin.flush()
            fields = git.stdout.readline().split()
            limit = MAX_RAW if name == MANIFEST else MAX_PART_FILE
            if (len(fields) != 3 or fields[:2] != [oid, b"blob"] or not fields[2].isdigit()
                    or int(fields[2]) > limit):
                raise ValueError(f"Git 清单对象无效或过大 {name}")
            size = int(fields[2])
            data = git.stdout.read(size)
            if len(data) != size or git.stdout.read(1) != b"\n":
                raise ValueError(f"Git 清单对象不完整 {name}")
            return data

        restored = expand(load(MANIFEST), load)
        git.stdin.close()
        if git.wait():
            raise ValueError("读取 Git 清单对象失败")
        return restored


BRIDGE_DIR = "OC_Twilight_Observer/04_制作/素材读取桥接"
BRIDGE_ID = "production_manifest"
BRIDGE_INDEX = f"{BRIDGE_DIR}/读取索引.txt"
BRIDGE_PARTS = f"{BRIDGE_DIR}/{BRIDGE_ID}"
_BRIDGE_PART = re.compile(r"production_manifest/[0-9a-f]{12}/part-[0-9]{4}\.txt")


def _bridge_entry(raw):
    from GitHub原件读取桥接 import document

    entry = document(raw.decode("ascii"))["entries"][BRIDGE_ID]
    if entry["source_path"] != MANIFEST or not entry["parts"] or any(
            not _BRIDGE_PART.fullmatch(part["path"]) for part in entry["parts"]):
        raise ValueError("生产清单镜像的源路径或分片路径不合法")
    return entry


def _git(root, *args):
    result = subprocess.run(["git", *args], cwd=root, capture_output=True)
    if result.returncode:
        raise ValueError(result.stderr.decode(errors="replace").strip() or f"Git {args[0]} 执行失败")
    return result.stdout


def check_git_bridge(root: Path, ref: str = "") -> None:
    """检查暂存区或指定 Git 提交的清单源文件与镜像，始终从同一版本读取。"""
    from GitHub原件读取桥接 import decode_entry, git_blob

    try:
        scope = [MANIFEST, BRIDGE_INDEX, BRIDGE_PARTS]
        if ref:
            revision = _git(root, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}").decode().strip()
            listing = _git(root, "ls-tree", "-rz", revision, "--", *scope)
        else:
            listing = _git(root, "ls-files", "-sz", "--", *scope)
        objects = {}
        for row in listing.split(b"\0"):
            if row:
                header, name = row.split(b"\t", 1)
                mode, first, second = header.split()
                if mode in {b"100644", b"100755"} and (first == b"blob" if ref else second == b"0"):
                    objects[name.decode()] = (second if ref else first).decode()

        def load(path):
            if path not in objects:
                raise ValueError(f"缺少普通文件 {path}")
            return _git(root, "cat-file", "blob", objects[path])

        source = load(MANIFEST)
        entry = _bridge_entry(load(BRIDGE_INDEX))
        if entry["source_git_blob"] != git_blob(source):
            raise ValueError("镜像登记与同一版本的清单源 Git blob 不符")
        mirrored = decode_entry(entry, BRIDGE_ID, lambda name: load(f"{BRIDGE_DIR}/{name}"))
        if mirrored != source:
            raise ValueError("镜像还原字节与清单源不符")
    except (ValueError, KeyError, OSError, TypeError, EOFError) as exc:
        raise ValueError(f"生产清单镜像核验失败：{exc}") from exc


def _work_path(root, name):
    path = root / name
    if path.is_symlink() or path.resolve() != path:
        raise ValueError(f"清单或镜像路径不能经过符号链接：{name}")
    return path


def _require_clean_paths(root):
    if _git(root, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--",
            MANIFEST, PART_DIR, BRIDGE_INDEX, BRIDGE_PARTS):
        raise ValueError("清单或生产镜像存在未提交异动，请保留原修改并在独立工作树写入")


def _prepare_worktree_changes(root, raw):
    from GitHub原件读取桥接 import decode_entry, export, git_blob

    index, parts = encode(raw)
    existing = _work_path(root, MANIFEST).read_bytes()
    index_before = _work_path(root, BRIDGE_INDEX).read_bytes()
    entry_before = _bridge_entry(index_before)
    if existing == index and entry_before["source_git_blob"] == git_blob(index):
        try:
            check_git_bridge(root, "HEAD")
        except ValueError:
            pass
        else:
            if read_bytes(root / MANIFEST) == raw:
                return {}

    # 在临时目录复用生产镜像导出器，确保成功后才替换工作树里的索引。
    with tempfile.TemporaryDirectory() as directory:
        temp = Path(directory)
        source = temp / MANIFEST
        source.parent.mkdir(parents=True)
        source.write_bytes(index)
        mirror = temp / BRIDGE_DIR
        mirror.mkdir()
        (temp / BRIDGE_INDEX).write_bytes(index_before)
        # 仅在源 blob 不变时复用既有分片。核验失败时，强制由源重新导出。
        if entry_before["source_git_blob"] == git_blob(index):
            try:
                decode_entry(entry_before, BRIDGE_ID, lambda name: _work_path(root, f"{BRIDGE_DIR}/{name}").read_bytes())
            except (ValueError, OSError, KeyError, TypeError, EOFError):
                pass
            else:
                for part in entry_before["parts"]:
                    relative = f"{BRIDGE_DIR}/{part['path']}"
                    destination = temp / relative
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    destination.write_bytes(_work_path(root, relative).read_bytes())
        new = export(temp, mirror, {}, {}, only=True, refresh_id=BRIDGE_ID)
        entry_after = new["entries"][BRIDGE_ID]
        if decode_entry(entry_after, BRIDGE_ID, lambda name: (mirror / name).read_bytes()) != index:
            raise ValueError("写入前核验失败：镜像还原字节与清单源不符")
        updates = {}
        for name, payload in parts.items():
            path = _work_path(root, name)
            if path.exists():
                decode_part(name, _read_file(path, MAX_PART_FILE))
            else:
                updates[name] = payload
        current = {part["path"] for part in entry_after["parts"]}
        for name in sorted(current):
            relative = f"{BRIDGE_DIR}/{name}"
            path = _work_path(root, relative)
            data = (mirror / name).read_bytes()
            if not path.exists() or path.read_bytes() != data:
                updates[relative] = data
        if existing != index:
            updates[MANIFEST] = index
        index_after = (temp / BRIDGE_INDEX).read_bytes()
        if index_before != index_after:
            updates[BRIDGE_INDEX] = index_after
        for part in entry_before["parts"]:
            name = part["path"]
            if name not in current:
                relative = f"{BRIDGE_DIR}/{name}"
                if _work_path(root, relative).exists():
                    updates[relative] = None
        return updates


def write(root: Path, raw: bytes, *, stage: bool = False) -> list[str]:
    """将生产清单原始字节转成分块，同时更新 Dot 镜像。返回所有本次变更的 Git 路径。"""
    from GitHub原件读取桥接 import atomic

    root = Path(root).resolve()
    if Path(_git(root, "rev-parse", "--show-toplevel").decode().strip()).resolve() != root:
        raise ValueError("请指定 Git 仓库根目录")
    if not isinstance(json.loads(raw), dict):
        raise ValueError("生产清单必须为 JSON 对象")
    lock = Path(_git(root, "rev-parse", "--absolute-git-dir").decode().strip()) / "oc-manifest-write.lock"
    try:
        handle = lock.open("xb")
    except FileExistsError as exc:
        raise ValueError(f"生产清单正在写入：{lock}") from exc
    with handle:
        try:
            _require_clean_paths(root)
            updates = _prepare_worktree_changes(root, raw)
            if not updates:
                return []
            _require_clean_paths(root)
            originals = {}
            staged = False
            try:
                for name, payload in updates.items():
                    path = _work_path(root, name)
                    originals[name] = path.read_bytes() if path.exists() else None
                    if payload is None:
                        path.unlink()
                    else:
                        atomic(path, payload)
                if read_bytes(root / MANIFEST) != raw:
                    raise ValueError("生产清单写入后的回读字节不一致")
                if stage:
                    _git(root, "add", "-A", "--", *updates)
                    staged = True
                    check_git_bridge(root)
                    if read_git(root, "") != raw:
                        raise ValueError("暂存生产清单回读字节不一致")
            except BaseException:
                try:
                    if staged:
                        _git(root, "restore", "--staged", "--", *updates)
                finally:
                    for name, payload in reversed(list(originals.items())):
                        path = _work_path(root, name)
                        if payload is None:
                            path.unlink(missing_ok=True)
                        elif not path.exists() or path.read_bytes() != payload:
                            atomic(path, payload)
                raise
            return list(updates)
        finally:
            lock.unlink()


def main():
    import argparse
    import sys

    parser = argparse.ArgumentParser(description="写入生产清单并同步 Dot 镜像，或核对暂存区和指定提交。")
    commands = parser.add_subparsers(dest="command", required=True)
    writer = commands.add_parser("write")
    writer.add_argument("--repo-root", type=Path, default=Path.cwd())
    writer.add_argument("--input", type=Path, required=True)
    writer.add_argument("--stage", action="store_true")
    checker = commands.add_parser("check-bridge")
    checker.add_argument("--repo-root", type=Path, default=Path.cwd())
    checker.add_argument("--ref", default="")
    args = parser.parse_args()
    try:
        if args.command == "write":
            paths = write(args.repo_root, args.input.read_bytes(), stage=args.stage)
            print(json.dumps({"ok": True, "paths": paths}, ensure_ascii=False))
        else:
            check_git_bridge(args.repo_root, args.ref)
            print(json.dumps({"ok": True}))
    except (ValueError, KeyError, OSError, TypeError, subprocess.CalledProcessError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
