import base64
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock
import zlib

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import 漫画清单存储 as store


class ManifestStorageTests(unittest.TestCase):
    def setUp(self):
        self.raw = '{\r\n  "故事": [1,  2, 3]\r\n}\r\n'.encode()
        self.index, self.parts = store.encode(self.raw)
        self.name, self.data = next(iter(self.parts.items()))

    def test_exact_legacy_and_deterministic_index(self):
        load = Mock()
        self.assertFalse(store.is_index(self.raw))
        self.assertEqual(store.part_names(self.raw), set())
        self.assertEqual(store.expand(self.raw, load), self.raw)
        load.assert_not_called()
        self.assertTrue(store.is_index(self.index))
        self.assertEqual(store.part_names(self.index), set(self.parts))
        self.assertEqual(store.encode(self.raw), (self.index, self.parts))
        self.assertEqual(store.expand(self.index, self.parts.__getitem__), self.raw)
        self.assertEqual(self.name, f"{store.PART_DIR}/{hashlib.sha256(self.raw).hexdigest()}.txt")
        self.assertEqual(self.data, base64.b64encode(zlib.compress(self.raw, 6)))
        with self.assertRaises(ValueError):
            store.encode(self.index)

    def test_repeated_parts_and_incompressible_data(self):
        block = hashlib.shake_256(b"fixture").digest(store.MAX_PART_RAW).replace(b"\n", b" ")
        raw = block * 3 + b"trailer"
        index, parts = store.encode(raw)
        self.assertEqual(len(parts), 2)
        self.assertEqual(len(json.loads(index)["parts"]), 4)
        self.assertLessEqual(max(map(len, parts.values())), store.MAX_PART_FILE)
        self.assertEqual(store.expand(index, parts.__getitem__), raw)

    def test_small_insertion_resynchronizes_at_line_boundary(self):
        body = b"".join(hashlib.sha256(str(n).encode()).hexdigest().encode() + b"\n" for n in range(40000))
        _, before = store.encode(body)
        after = b"new entry\n" + body
        index, parts = store.encode(after)
        self.assertEqual(store.expand(index, parts.__getitem__), after)
        self.assertGreaterEqual(len(parts), 6)
        self.assertEqual(len(set(parts) - set(before)), 1)

    def test_invalid_index_fails_before_loading(self):
        index = json.loads(self.index)
        load = Mock()
        for invalid in ({"parts": ["../bad"]}, {"parts": ["0" * 63 + "A"]}, {"parts": []},
                        {"parts": ["0" * 64] * (store.MAX_PARTS + 1)}, {"format": "other"},
                        {"size": True}, {"size": 0}, {"size": store.MAX_RAW + 1},
                        {"sha256": "x"}, {"extra": []}):
            with self.subTest(key=next(iter(invalid))), self.assertRaises(ValueError):
                store.expand(json.dumps(index | invalid).encode(), load)
        for bad in (self.index + b" " * store.MAX_INDEX, b'{"parts": [],' + self.index[1:]):
            with self.assertRaises(ValueError):
                store.expand(bad, load)
        load.assert_not_called()

    def test_wrong_size_or_whole_digest(self):
        index = json.loads(self.index)
        for invalid in ({"size": len(self.raw) - 1}, {"size": len(self.raw) + 1}, {"sha256": "1" * 64}):
            with self.assertRaises(ValueError):
                store.expand(json.dumps(index | invalid).encode(), self.parts.__getitem__)

    def test_bad_part_truncated_concatenated_wrong_or_too_large(self):
        compressed = base64.b64decode(self.data)
        for bad in (b"!?", self.data + b"\n", b"A" * (store.MAX_PART_FILE + 1),
                    base64.b64encode(compressed[:-1]), base64.b64encode(compressed * 2),
                    base64.b64encode(zlib.compress(b"wrong")),
                    base64.b64encode(zlib.compress(b"x" * (store.MAX_PART_RAW + 1)))):
            with self.assertRaises(ValueError):
                store.expand(self.index, lambda _: bad)
        with self.assertRaises(ValueError):
            store.decode_part("../" + self.name, self.data)

    def test_worktree_staged_and_commit_are_independent(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            path = root / store.MANIFEST
            part = root / self.name
            part.parent.mkdir(parents=True)

            def git(*args):
                subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.org",
                                "-c", "commit.gpgsign=false", "-c", "core.autocrlf=false", *args],
                               cwd=root, check=True, stdout=subprocess.PIPE)

            git("init", "-q")
            path.write_bytes(b'{"legacy": true}')
            git("add", store.MANIFEST)
            git("commit", "-qm", "legacy")
            path.write_bytes(self.index)
            git("add", store.MANIFEST)
            with self.assertRaises(ValueError):
                store.read_git(root, "")
            with self.assertRaises(ValueError):
                store.read_bytes(path)
            part.write_bytes(self.data)
            self.assertEqual(store.read_bytes(path), self.raw)
            git("add", self.name)
            part.write_bytes(b"damaged")
            with self.assertRaises(ValueError):
                store.read_bytes(path)
            self.assertEqual(store.read_git(root, ""), self.raw)
            self.assertEqual(store.read_git(root, "HEAD"), b'{"legacy": true}')
            git("commit", "-qm", "index")
            git("add", self.name)
            with self.assertRaises(ValueError):
                store.read_git(root, "")
            self.assertEqual(store.read_git(root, "HEAD"), self.raw)
            self.assertEqual(store.read_git(root, "HEAD~1"), b'{"legacy": true}')
            self.assertEqual(store.read_bytes(root / self.name), b"damaged")
            part.unlink()
            part.symlink_to(path)
            with self.assertRaises(ValueError):
                store.read_bytes(path)
            git("add", self.name)
            with self.assertRaises(ValueError):
                store.read_git(root, "")


if __name__ == "__main__":
    unittest.main()
