import ast
import io
from pathlib import Path
import tempfile
import textwrap
from types import SimpleNamespace
import unittest
import urllib.parse


TEMPLATE = Path(__file__).resolve().parents[1] / 'manifests/01-management/xnat-upload.yaml.tpl'


class ArchiveCompletionTests(unittest.TestCase):
    prefix = 'staged/p.s.v/'

    def setUp(self):
        block = TEMPLATE.read_text().split('              archive_uploaded_sessions() {', 1)[1]
        block = block.split("<<'PY'\n", 1)[1].split('\n              PY', 1)[0]
        tree = ast.parse(textwrap.dedent(block))
        wanted = {'xnat_session_matches_staged_files', 'stored_file_paths',
                  'same_content', 'content_differences'}
        functions = [node for node in tree.body if isinstance(node, ast.FunctionDef)
                     and node.name in wanted]
        self.assertEqual({node.name for node in functions}, wanted)
        self.code = namespace = {'urllib': urllib, 'bucket': 'b'}
        exec(compile(ast.Module(body=functions, type_ignores=[]), str(TEMPLATE), 'exec'), namespace)
        self.matches = namespace['xnat_session_matches_staged_files']
        self.tree = tree

    def check_files(self, staged, remote, status=200):
        objects = [{'Key': self.prefix + key, 'Size': size} for key, size in staged.items()]
        rows = [{'URI': '/resource/files/' + urllib.parse.quote(path), 'Size': str(size)}
                for path, size in remote.items()]
        response = SimpleNamespace(status_code=status, json=lambda: {'ResultSet': {'Result': rows}})
        session = SimpleNamespace(id='XNAT_TEST', xnat_session=SimpleNamespace(get=lambda *a, **kw: response))
        return self.matches(session, objects, self.prefix)

    def test_existing_session_count_cannot_hide_missing_appended_file(self):
        self.assertFalse(self.check_files({'1.Raw/FILES/new.dat': 100},
                                         {'old1.dat': 100, 'old2.dat': 100}))

    def test_same_path_with_wrong_size_is_incomplete(self):
        self.assertFalse(self.check_files({'1.Raw/FILES/meas/raw.dat': 100}, {'meas/raw.dat': 20}))

    def test_nested_and_escaped_paths_match(self):
        self.assertTrue(self.check_files({'1.Raw/FILES/meas/raw file%.dat': 100},
                                        {'meas/raw file%.dat': 100, 'older.dat': 20}))

    def test_empty_file_must_exist_with_zero_size(self):
        self.assertTrue(self.check_files({'1.Raw/FILES/empty.dat': 0}, {'empty.dat': 0}))
        self.assertFalse(self.check_files({'1.Raw/FILES/empty.dat': 0}, {'empty.dat': 100}))

    def test_missing_resource_is_incomplete(self):
        self.assertFalse(self.check_files({'1.Raw/FILES/a.dat': 100}, {}, status=404))

    def test_session_resource_is_supported(self):
        self.assertTrue(self.check_files({'FILES/nested/a.dat': 10}, {'nested/a.dat': 10}))

    def test_metadata_alone_is_incomplete(self):
        self.assertFalse(self.check_files({'METADATA.yaml': 10, '1.Raw/FILES/MANIFEST.json': 30}, {}))

    def check_scan_resources(self, staged, resources, missing_status=200):
        def get(uri, **_kwargs):
            name = uri.split('/files?', 1)[0].rsplit('/', 1)[-1]
            rows = [{'URI': '/resource/files/' + path, 'Size': str(size)}
                    for path, size in resources.get(name, {}).items()]
            return SimpleNamespace(status_code=200 if name in resources else missing_status,
                                   json=lambda: {'ResultSet': {'Result': rows}})
        objects = [{'Key': self.prefix + key, 'Size': size} for key, size in staged.items()]
        session = SimpleNamespace(id='XNAT_TEST', xnat_session=SimpleNamespace(get=get))
        return self.matches(session, objects, self.prefix)

    def test_dicom_stored_as_secondary_is_complete(self):
        # XNAT may answer 200 with no rows, or 404, for the absent DICOM resource.
        for status in (200, 404):
            with self.subTest(status=status):
                self.assertEqual(
                    self.check_scan_resources(
                        {'8.relB1/DICOM/a.dcm': 100}, {'secondary': {'a.dcm': 100}}, status),
                    [('/data/experiments/XNAT_TEST/scans/8/resources/secondary',
                      'a.dcm', self.prefix + '8.relB1/DICOM/a.dcm')])

    def test_secondary_must_hold_every_file_with_matching_size(self):
        staged = {'8.relB1/DICOM/a.dcm': 100, '8.relB1/DICOM/b.dcm': 100}
        for remote in ({'a.dcm': 100}, {'a.dcm': 100, 'b.dcm': 20}):
            with self.subTest(remote=remote):
                self.assertFalse(self.check_scan_resources(staged, {'secondary': remote}))

    def test_secondary_is_not_accepted_for_other_resources(self):
        self.assertFalse(self.check_scan_resources(
            {'8.Raw/FILES/a.dat': 100}, {'secondary': {'a.dat': 100}}))
        self.assertFalse(self.check_scan_resources(
            {'DICOM/a.dcm': 100}, {'secondary': {'a.dcm': 100}}))

    def compare(self, stored, staged, extra_paths=()):
        """stored and staged: path in the resource -> bytes."""
        with tempfile.TemporaryDirectory() as archive:
            self.code['xnat_archive'] = archive
            root = Path(archive, 'P/arc001/S/SCANS/1/FILES')
            for path, data in stored.items():
                (root / path).parent.mkdir(parents=True, exist_ok=True)
                (root / path).write_bytes(data)
            rows = [{'absolutePath': str(root / path)} for path in stored]
            rows += [{'absolutePath': path} for path in extra_paths]
            session = SimpleNamespace(get=lambda uri: SimpleNamespace(
                json=lambda: {'ResultSet': {'Result': rows}}))
            s3 = SimpleNamespace(get_object=lambda Bucket, Key: {'Body': io.BytesIO(staged[Key])})
            files = [('/r/1', path, path) for path in staged]
            return [d['staged'] for d in self.code['content_differences'](session, s3, files)]

    def test_same_size_correction_is_found(self):
        self.assertEqual(self.compare({'a.dat': b'old', 'b.dat': b'same'},
                                      {'a.dat': b'new', 'b.dat': b'same'}), ['a.dat'])

    def test_identical_content_and_older_files_are_accepted(self):
        big = bytes(range(256)) * 10000
        self.assertEqual(self.compare({'m/big.dat': big, 'empty': b'', 'older': b'x'},
                                      {'m/big.dat': big, 'empty': b''}), [])

    def test_difference_in_the_last_byte_is_found(self):
        big = b'x' * (3 << 20)
        self.assertEqual(self.compare({'a': big}, {'a': big[:-1] + b'y'}), ['a'])

    def test_nested_file_of_the_same_name_is_not_compared(self):
        self.assertEqual(self.compare({'sub/a.dat': b'two', 'a.dat': b'one'},
                                      {'a.dat': b'one'}), [])
        self.assertEqual(self.compare({'sub/a.dat': b'one', 'a.dat': b'two'},
                                      {'a.dat': b'one'}), ['a.dat'])

    def test_unknown_or_foreign_location_is_an_error(self):
        with self.assertRaises(RuntimeError):
            self.compare({'other': b'x'}, {'a.dat': b'x'})
        with self.assertRaises(RuntimeError):
            self.compare({}, {'a.dat': b'x'}, extra_paths=['/etc/a.dat'])

    def run_main(self, difference=(), fail=None):
        """Run main() for one staged session; return its filer and S3 writes."""
        import datetime
        import json
        import os
        old = datetime.datetime(2020, 1, 1, tzinfo=datetime.timezone.utc)
        writes = []

        def differences(*_args):
            if fail:
                raise fail
            return list(difference)

        class Connection:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

        s3 = SimpleNamespace(
            get_paginator=lambda _name: SimpleNamespace(
                paginate=lambda **_kw: [{'CommonPrefixes': [{'Prefix': self.prefix}]}]),
            put_object=lambda **kw: writes.append(('put', kw['Key'])))
        env = {'XINGEST_HOST': 'h', 'XINGEST_USER': 'u', 'XINGEST_PASS': 'p'}
        code = {
            'datetime': datetime, 'json': json, 'wait_period': 300, 'bucket': 'b',
            'bucket_path': '/buckets/b', 's3_client': lambda: s3,
            'os': SimpleNamespace(environ=env, path=os.path),
            'xnat': SimpleNamespace(connect=lambda *_a, **_kw: Connection()),
            'list_objects': lambda _s3, _p: [{'Key': self.prefix + '1.R/FILES/a', 'Size': 1,
                                             'LastModified': old}],
            'expected_staged_file_count': lambda *_a: 1,
            'staged_session_uploaded_with_files': lambda *_a: [('/r', 'a', 'k')],
            'content_differences': differences,
            # A marker newer than the staged data: an unchanged session is deleted.
            'session_backup_marker': lambda _s: str(TEMPLATE),
            'filer_delete': lambda path: writes.append(('delete', path)),
            'filer_move': lambda a, b: writes.append(('move', a, b)),
        }
        main = next(n for n in self.tree.body if isinstance(n, ast.FunctionDef) and n.name == 'main')
        exec(compile(ast.Module(body=[main], type_ignores=[]), str(TEMPLATE), 'exec'), code)
        code['main']()
        return writes

    def test_conflicting_session_is_held_even_if_backed_up(self):
        writes = self.run_main([{'staged': 'k', 'xnat': '/r/files/a'}])
        self.assertEqual([w[0] for w in writes], ['put', 'move'])
        report, (_, source, held) = writes[0][1], writes[1]
        self.assertEqual(source, '/buckets/b/staged/p.s.v')
        self.assertRegex(held, r'^/buckets/b/conflicts/\d{8}T\d{6}Z/p\.s\.v$')
        self.assertEqual('/buckets/b/' + report, held + '.differences.json')

    def test_failed_comparison_keeps_the_session_staged(self):
        self.assertEqual(self.run_main(fail=OSError('gone')), [])

    def test_identical_backed_up_session_is_still_discarded(self):
        self.assertEqual(self.run_main(), [('delete', '/buckets/b/staged/p.s.v')])


if __name__ == '__main__':
    unittest.main()
