import base64
import hashlib
import importlib.util
from pathlib import Path
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("git_text_handoff", Path(__file__).parents[1] / "Git文字交接.py")
handoff = importlib.util.module_from_spec(spec)
spec.loader.exec_module(handoff)


class TextBlobTests(unittest.TestCase):
    def test_chinese_and_literal_escapes_keep_exact_utf8_bytes(self):
        text = '对白“贴合现实”。\n{"path":"C:\\\\folder"}\n'
        seen = []
        def create_blob(endpoint, *, method, body):
            seen.append((endpoint, method, body))
            data = base64.b64decode(body["content"])
            self.assertEqual(data, text.encode("utf-8"))
            return {"sha": hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest()}
        with patch.object(handoff, "api", side_effect=create_blob):
            rows = handoff.make_tree_entries([{"path": "故事/正文.md", "mode": "100644", "content": text}])
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0][0:2], ("git/blobs", "POST"))
        self.assertEqual(rows[0]["path"], "故事/正文.md")
        self.assertNotIn("content", rows[0])

    def test_remote_byte_identity_mismatch_stops_before_commit(self):
        with patch.object(handoff, "api", return_value={"sha": "wrong"}):
            with self.assertRaises(RuntimeError):
                handoff.make_tree_entries([{"path": "故事.md", "mode": "100644", "content": "正文"}])

    def test_empty_changes_do_not_create_any_remote_object(self):
        with patch.object(handoff, "api") as api:
            self.assertEqual(handoff.make_tree_entries([]), [])
            api.assert_not_called()


if __name__ == "__main__":
    unittest.main()
