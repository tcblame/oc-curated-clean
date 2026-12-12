"""漫画生产清单 v1 索引。只切分原始字节，禁止重新序列化历史记录。"""
import base64
import binascii
import hashlib
import json
from pathlib import Path
import re
import subprocess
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
