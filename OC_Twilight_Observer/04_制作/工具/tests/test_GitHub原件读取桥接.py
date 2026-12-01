import importlib.util
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('git_material_bridge', Path(__file__).parents[1] / 'GitHub原件读取桥接.py')
bridge = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bridge)


class MaterialBridgeRegression(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.source = self.base / 'source'
        self.source.mkdir()
        self.raw = b'\x89PNG\r\n\x1a\n' + bytes(range(256)) * 400
        (self.source / 'original.bin').write_bytes(self.raw)
        self.parts = self.base / 'parts'
        self.index = bridge.export(self.source, self.parts, {'asset': 'original.bin'}, {})
        self.destination = self.base / 'restored'

    def test_exact_restore_and_unchanged_file_is_reused(self):
        result = bridge.restore(self.destination, self.parts, 'asset', self.index['entries']['asset']['source_git_blob'])
        self.assertEqual((self.destination / 'original.bin').read_bytes(), self.raw)
        self.assertFalse(result['reused_verified_file'])
        with patch.object(bridge.gzip, 'GzipFile', side_effect=AssertionError('重复还原')):
            self.assertTrue(bridge.restore(self.destination, self.parts, 'asset')['reused_verified_file'])

    def test_different_existing_file_is_not_overwritten(self):
        self.destination.mkdir()
        output = self.destination / 'original.bin'
        output.write_bytes(b'existing-user-content')
        with self.assertRaisesRegex(ValueError, '拒绝覆盖'):
            bridge.restore(self.destination, self.parts, 'asset')
        self.assertEqual(output.read_bytes(), b'existing-user-content')

    def test_truncated_part_is_rejected_before_writing(self):
        path = self.parts / self.index['entries']['asset']['parts'][0]['path']
        item = bridge.document(path.read_text())
        item['data'] = item['data'][:-1]
        path.write_text(bridge.envelope(item))
        with self.assertRaisesRegex(ValueError, '截断'):
            bridge.restore(self.destination, self.parts, 'asset')
        self.assertFalse((self.destination / 'original.bin').exists())

    def test_stale_source_is_rejected(self):
        with self.assertRaisesRegex(ValueError, '当前提交原件不一致'):
            bridge.restore(self.destination, self.parts, 'asset', '0' * 40)

    def test_manifest_cannot_escape_destination(self):
        self.index['entries']['asset']['source_path'] = '../outside.bin'
        (self.parts / bridge.INDEX).write_text(bridge.envelope(self.index))
        with self.assertRaisesRegex(ValueError, '仓库外路径'):
            bridge.restore(self.destination, self.parts, 'asset')
        self.assertFalse((self.base / 'outside.bin').exists())

    def test_verified_unchanged_file_can_upgrade_to_next_git_version(self):
        bridge.restore(self.destination, self.parts, 'asset')
        (self.source / 'original.bin').write_bytes(b'published-next-version')
        bridge.export(self.source, self.parts, {}, {})
        result = bridge.restore(self.destination, self.parts, 'asset')
        self.assertTrue(result['updated_verified_previous_version'])
        self.assertEqual((self.destination / 'original.bin').read_bytes(), b'published-next-version')

    def test_uncached_known_published_previous_version_can_upgrade(self):
        self.destination.mkdir()
        (self.destination / 'original.bin').write_bytes(self.raw)
        (self.source / 'original.bin').write_bytes(b'published-next-version')
        bridge.export(self.source, self.parts, {}, {})
        result = bridge.restore(self.destination, self.parts, 'asset')
        self.assertTrue(result['updated_verified_previous_version'])

    def test_pending_local_changes_are_preserved_during_remote_update(self):
        bridge.restore(self.destination, self.parts, 'asset')
        target = self.destination / 'original.bin'
        target.write_bytes(b'user-uncommitted-work')
        (self.source / 'original.bin').write_bytes(b'published-next-version')
        bridge.export(self.source, self.parts, {}, {})
        with self.assertRaisesRegex(ValueError, '拒绝覆盖'):
            bridge.restore(self.destination, self.parts, 'asset')
        self.assertEqual(target.read_bytes(), b'user-uncommitted-work')

    def test_manual_revert_to_an_older_published_version_is_not_overwritten(self):
        bridge.restore(self.destination, self.parts, 'asset')
        (self.source / 'original.bin').write_bytes(b'published-second-version')
        bridge.export(self.source, self.parts, {}, {})
        bridge.restore(self.destination, self.parts, 'asset')
        target = self.destination / 'original.bin'
        target.write_bytes(self.raw)
        (self.source / 'original.bin').write_bytes(b'published-third-version')
        bridge.export(self.source, self.parts, {}, {})
        with self.assertRaisesRegex(ValueError, '拒绝覆盖'):
            bridge.restore(self.destination, self.parts, 'asset')
        self.assertEqual(target.read_bytes(), self.raw)

    def test_adding_a_new_original_preserves_existing_entries(self):
        (self.source / 'next.bin').write_bytes(b'new version, no visual judgement')
        old_entry = self.index['entries']['asset']
        updated = bridge.export(self.source, self.parts, {'next': 'next.bin'}, {})
        self.assertEqual(set(updated['entries']), {'asset', 'next'})
        self.assertEqual(updated['entries']['asset'], old_entry)
        self.assertTrue(all((self.parts / part['path']).is_file() for part in old_entry['parts']))

    def test_refresh_updates_only_changed_entry(self):
        (self.source / 'other.txt').write_text('保留另一项')
        first = bridge.export(self.source, self.parts, {'asset': 'original.bin', 'other': 'other.txt'}, {})
        old_asset = first['entries']['asset']
        (self.source / 'other.txt').write_text('实际更新')
        second = bridge.export(self.source, self.parts, {}, {})
        self.assertEqual(second['entries']['asset'], old_asset)
        self.assertNotEqual(first['entries']['other']['source_git_blob'], second['entries']['other']['source_git_blob'])

    def test_incremental_add_needs_only_index_and_new_source(self):
        sparse = self.base / 'sparse'
        sparse.mkdir()
        shutil.copyfile(self.parts / bridge.INDEX, sparse / bridge.INDEX)
        (self.source / 'original.bin').unlink()
        (self.source / 'next.bin').write_bytes(b'new work image')
        updated = bridge.export(self.source, sparse, {'next': 'next.bin'}, {}, only=True)
        self.assertEqual(updated['entries']['asset'], self.index['entries']['asset'])
        self.assertFalse((sparse / 'asset').exists())
        result = bridge.restore(self.destination, sparse, 'next', bridge.git_blob(b'new work image'))
        self.assertEqual(Path(result['path']).read_bytes(), b'new work image')

    def test_incremental_refresh_and_new_image_on_sparse_copy(self):
        original = self.index['entries']['asset']
        (self.source / 'manifest.json').write_bytes(b'{}')
        before = bridge.export(self.source, self.parts, {'manifest': 'manifest.json'}, {})
        (self.source / 'original.bin').unlink()
        (self.source / 'manifest.json').write_bytes(b'{"updated":true}')
        (self.source / 'next.bin').write_bytes(b'new image')
        updated = bridge.export(self.source, self.parts, {'next': 'next.bin'}, {}, only=True, refresh_id='manifest')
        self.assertEqual(updated['entries']['asset'], original)
        self.assertTrue(all((self.parts / part['path']).is_file() for part in original['parts']))
        new_manifest = updated['entries']['manifest']
        self.assertEqual(new_manifest['previous_sources'][0]['source_git_blob'], before['entries']['manifest']['source_git_blob'])
        self.assertEqual(new_manifest['source_git_blob'], bridge.git_blob(b'{"updated":true}'))
        self.assertEqual(updated['entries']['next']['source_git_blob'], bridge.git_blob(b'new image'))

    def test_incremental_rejects_conflicts_and_preserves_published_index(self):
        index_before = (self.parts / bridge.INDEX).read_bytes()
        (self.source / 'other.bin').write_bytes(b'different image')
        for args in [
            ({'asset': 'other.bin'}, {}, None),
            ({'asset': 'original.bin'}, {}, 'asset'),
            ({'new': 'other.bin'}, {'new': '0' * 64}, None),
            ({'missing': 'missing.bin'}, {}, None),
            ({'new': '../outside.bin'}, {}, None),
            ({}, {}, 'unknown'),
            ({}, {}, None),
        ]:
            with self.subTest(args=args), self.assertRaises((ValueError, FileNotFoundError)):
                bridge.export(self.source, self.parts, args[0], args[1], only=True, refresh_id=args[2])
            self.assertEqual((self.parts / bridge.INDEX).read_bytes(), index_before)
        bridge.export(self.source, self.parts, {'asset': 'original.bin'}, {}, only=True)
        self.assertEqual((self.parts / bridge.INDEX).read_bytes(), index_before)
        (self.source / 'original.bin').write_bytes(b'different content in the same path')
        with self.assertRaisesRegex(ValueError, '已登记不同原件'):
            bridge.export(self.source, self.parts, {'asset': 'original.bin'}, {}, only=True)
        self.assertEqual((self.parts / bridge.INDEX).read_bytes(), index_before)
        self.assertEqual(Path(bridge.restore(self.destination, self.parts, 'asset')['path']).read_bytes(), self.raw)

    def test_incremental_export_requires_an_existing_index(self):
        with self.assertRaisesRegex(ValueError, '完整读取索引'):
            bridge.export(self.source, self.base / 'empty', {'new': 'original.bin'}, {}, only=True)


if __name__ == '__main__':
    unittest.main()
