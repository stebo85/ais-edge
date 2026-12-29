import ast
import contextlib
import datetime
import io
import json
from pathlib import Path
import tempfile
import textwrap
from types import SimpleNamespace
import unittest
from unittest import mock
import urllib.parse
import urllib.request


TEMPLATE = Path(__file__).resolve().parents[1] / 'manifests/01-management/xnat-upload.yaml.tpl'


class ArchiveCompletionTests(unittest.TestCase):
    prefix = 'staged/p.s.v/'

    def setUp(self):
        block = TEMPLATE.read_text().split('              archive_uploaded_sessions() {', 1)[1]
        block = block.split("<<'PY'\n", 1)[1].split('\n              PY', 1)[0]
        tree = ast.parse(textwrap.dedent(block))
        fn = next(node for node in tree.body if isinstance(node, ast.FunctionDef)
                  and node.name == 'xnat_session_matches_staged_files')
        namespace = {'urllib': urllib}
        exec(compile(ast.Module(body=[fn], type_ignores=[]), str(TEMPLATE), 'exec'), namespace)
        self.matches = namespace['xnat_session_matches_staged_files']
        self.block = block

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
                    [('/data/experiments/XNAT_TEST/scans/8/resources/DICOM',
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

    def run_archive(self, staged, stored, fail_move=(), backed_up=(), hide=(), unreadable=(),
                    fail_put=False):
        """Run the complete archive step for sessions in a fake XNAT and bucket.

        staged: session -> {path: bytes}. stored: session -> {'<scan>/<resource>/<path>': bytes}.
        hide: archive paths missing from the absolutePath listing.
        unreadable: staged keys that fail to download.
        Returns the filer operations, the report written and the log.
        """
        block = textwrap.dedent(self.block)
        old = datetime.datetime(2020, 1, 1, tzinfo=datetime.timezone.utc)
        operations, reports = [], {}
        with tempfile.TemporaryDirectory() as archive:
            def disk(session, path):
                scan, resource, rest = path.split('/', 2)
                return Path(archive, 'P/arc001', session, 'SCANS', scan, resource, rest)
            for session, files in stored.items():
                for path, data in files.items():
                    disk(session, path).parent.mkdir(parents=True, exist_ok=True)
                    disk(session, path).write_bytes(data)

            def xnat_get(uri, accepted_status=(200,)):
                path, _, query = uri.partition('?')
                _, _, _, session, _, scan, _, resource, _ = path.split('/')
                prefix = f'{scan}/{resource}/'
                names = [n for n in stored[session] if n.startswith(prefix)]
                if 'absolutePath' in query:
                    rows = [{'absolutePath': str(disk(session, n))} for n in names if n not in hide]
                else:
                    rows = [{'URI': '/x/files/' + urllib.parse.quote(n[len(prefix):]),
                             'Size': str(len(stored[session][n]))} for n in names]
                if not names:
                    self.assertIn(404, accepted_status)
                return SimpleNamespace(status_code=200 if names else 404,
                                       json=lambda: {'ResultSet': {'Result': rows}})

            class Experiments:
                def __getitem__(self, label):
                    visit = label.split('_')[-1]
                    return SimpleNamespace(id=visit, xnat_session=connection)

            connection = SimpleNamespace(
                get=xnat_get, projects={'p': SimpleNamespace(experiments=Experiments())})

            @contextlib.contextmanager
            def connect(*_args, **_kwargs):
                yield connection

            contents = {f'staged/p.s.{session}/{path}': data
                        for session, files in staged.items() for path, data in files.items()}

            def paginate(Bucket, Prefix, Delimiter=None):
                if Delimiter:
                    return [{'CommonPrefixes': [{'Prefix': f'staged/p.s.{s}/'} for s in staged]}]
                return [{'Contents': [{'Key': k, 'Size': len(v), 'LastModified': old}
                                      for k, v in contents.items() if k.startswith(Prefix)]}]

            def get_object(Bucket, Key):
                if Key in unreadable:
                    raise OSError('cannot read ' + Key)
                return {'Body': io.BytesIO(contents[Key])}

            def put_object(Bucket, Key, Body, ContentType):
                if fail_put:
                    raise OSError('cannot write ' + Key)
                reports[Key] = json.loads(Body)

            s3 = SimpleNamespace(
                get_paginator=lambda _name: SimpleNamespace(paginate=paginate),
                get_object=get_object, put_object=put_object)

            def urlopen(request, timeout):
                url = urllib.parse.urlparse(request.full_url)
                source = urllib.parse.parse_qs(url.query).get('mv.from', [''])[0]
                if source.rsplit('.', 1)[-1] in fail_move and source:
                    raise OSError('filer down')
                operations.append((request.get_method(), source, url.path))
                return contextlib.nullcontext(SimpleNamespace(read=lambda: b'', status=204))

            for session in backed_up:
                marker = Path(archive, 'store/p', f's_{session}', '.backup_complete')
                marker.parent.mkdir(parents=True)
                marker.touch()
            block = block.replace('"/data/xnat/archive"', repr(archive))
            environ = {'S3_BUCKET': 'b', 'AWS_ENDPOINT_URL': 'e', 'S3_ACCESS_KEY': 'a',
                       'S3_SECRET_KEY': 's', 'XINGEST_HOST': 'h', 'XINGEST_USER': 'u',
                       'XINGEST_PASS': 'p', 'FILER_URL': 'http://filer',
                       'OBJECT_STORE_SESSIONS': archive + '/store'}
            modules = {'boto3': SimpleNamespace(client=lambda *_a, **_kw: s3),
                       'xnat': SimpleNamespace(connect=connect)}
            log = io.StringIO()
            with mock.patch.dict('sys.modules', modules), mock.patch.dict('os.environ', environ), \
                    mock.patch('sys.argv', ['-', '300']), \
                    mock.patch('urllib.request.urlopen', urlopen), \
                    contextlib.redirect_stdout(log), contextlib.redirect_stderr(log):
                exec(compile(block, str(TEMPLATE), 'exec'), {'__name__': 'archive'})
        return operations, reports, log.getvalue()

    def assert_held(self, operations, session):
        (method, source, target), = [o for o in operations if o[1].endswith('.' + session)]
        self.assertEqual((method, source), ('POST', f'/buckets/b/staged/p.s.{session}'))
        self.assertRegex(target, rf'^/buckets/b/conflicts/\d{{8}}T\d{{6}}Z/p\.s\.{session}$')

    def test_same_size_correction_is_held_even_if_backed_up(self):
        operations, reports, _ = self.run_archive(
            {'v': {'1.R/FILES/a b.dat': b'new', '1.R/FILES/same': b'x', '1.R/FILES/MANIFEST.json': b'{}'}},
            {'v': {'1/FILES/a b.dat': b'old', '1/FILES/same': b'x', '1/FILES/older': b'y'}},
            backed_up=['v'])
        self.assertEqual(len(operations), 1)
        self.assert_held(operations, 'v')
        (key, report), = reports.items()
        self.assertTrue(key.endswith('/p.s.v.differences.json'))
        self.assertEqual(report, [{'xnat': ['/data/experiments/v/scans/1/resources/FILES/files/a%20b.dat'],
                                   'staged': 'staged/p.s.v/1.R/FILES/a b.dat'}])

    def test_identical_session_is_archived_or_discarded(self):
        big = bytes(range(256)) * 10000
        staged = {'v': {'1.R/FILES/m/big': big, '1.R/FILES/empty': b'', '2.S/DICOM/a.dcm': b'd'}}
        stored = {'v': {'1/FILES/m/big': big, '1/FILES/empty': b'', '2/secondary/a.dcm': b'd'}}
        (operation,), reports, _ = self.run_archive(staged, stored)
        self.assertRegex(operation[2], r'^/buckets/b/uploaded/\w+/p\.s\.v$')
        (operation,), _, _ = self.run_archive(staged, stored, backed_up=['v'])
        self.assertEqual(operation, ('DELETE', '', '/buckets/b/staged/p.s.v'))
        self.assertEqual(reports, {})

    def test_last_byte_and_secondary_differences_are_held(self):
        big = b'x' * (3 << 20)
        for staged, stored in (({'1.R/FILES/a': big[:-1] + b'y'}, {'1/FILES/a': big}),
                               ({'1.R/DICOM/a.dcm': b'new'}, {'1/secondary/a.dcm': b'old'})):
            with self.subTest(stored=list(stored)):
                self.assert_held(self.run_archive({'v': staged}, {'v': stored})[0], 'v')

    def test_nested_file_of_the_same_name_is_never_compared_instead(self):
        stored = {'v': {'1/FILES/a': b'old', '1/FILES/sub/a': b'new'}}
        self.assert_held(self.run_archive({'v': {'1.R/FILES/a': b'new'}}, stored)[0], 'v')
        # The second listing lost the real file: refuse, do not compare sub/a.
        operations, _, log = self.run_archive(
            {'v': {'1.R/FILES/a': b'new'}}, stored, hide=['1/FILES/a'])
        self.assertEqual(operations, [])
        self.assertIn('do not match its files', log)

    def test_two_scan_folders_with_one_scan_id_are_reported_independently(self):
        operations, reports, _ = self.run_archive(
            {'v': {'8.A/DICOM/a.dcm': b'old', '8.B/DICOM/a.dcm': b'new'}},
            {'v': {'8/DICOM/a.dcm': b'old'}})
        self.assert_held(operations, 'v')
        (report,), = reports.values()
        self.assertEqual(report['staged'], 'staged/p.s.v/8.B/DICOM/a.dcm')

    def test_report_names_both_resources_whichever_one_is_damaged(self):
        base = '/data/experiments/v/scans/1/resources/'
        staged = {'v': {'1.R/DICOM/a': b'new', '1.R/DICOM/b': b'bbb'}}
        for damaged, intact in (('DICOM', 'secondary'), ('secondary', 'DICOM')):
            with self.subTest(damaged=damaged):
                operations, reports, _ = self.run_archive(staged, {'v': {
                    f'1/{damaged}/a': b'old', f'1/{damaged}/b': b'b',
                    f'1/{intact}/a': b'img', f'1/{intact}/b': b'bbb'}})
                self.assert_held(operations, 'v')
                report, = reports.values()
                self.assertEqual({e['staged'][-1]: e['xnat'] for e in report}, {
                    'a': [base + 'DICOM/files/a', base + 'secondary/files/a'],
                    'b': [base + 'DICOM/files/b', base + 'secondary/files/b']})

    def test_each_differing_file_lists_every_resource_holding_its_name(self):
        base = '/data/experiments/v/scans/1/resources/'
        stored = {'v': {'1/DICOM/a': b'old', '1/DICOM/b': b'b', '1/secondary/a': b'sec'}}
        in_a = {'xnat': [base + 'DICOM/files/a', base + 'secondary/files/a'],
                'staged': 'staged/p.s.v/1.A/DICOM/a'}
        in_b = {'xnat': [base + 'DICOM/files/a', base + 'secondary/files/a'],
                'staged': 'staged/p.s.v/1.B/DICOM/a'}
        for b, expected in ((b'sec', [in_a]), (b'new', [in_a, in_b])):
            with self.subTest(b=b):
                operations, reports, _ = self.run_archive(
                    {'v': {'1.A/DICOM/a': b'cor', '1.A/DICOM/b': b'b', '1.B/DICOM/a': b}}, stored)
                self.assert_held(operations, 'v')
                self.assertEqual(list(reports.values()), [expected])

    def test_unreadable_second_source_keeps_the_session_staged(self):
        operations, reports, log = self.run_archive(
            {'v': {'8.A/DICOM/a.dcm': b'new', '8.B/DICOM/a.dcm': b'old'}},
            {'v': {'8/DICOM/a.dcm': b'old'}}, unreadable=['staged/p.s.v/8.B/DICOM/a.dcm'])
        self.assertEqual((operations, reports), ([], {}))
        self.assertIn('uploaded check failed', log)

    def test_dicom_stored_in_both_resources(self):
        staged = {'v': {'1.R/DICOM/a.dcm': b'new', '1.R/DICOM/b.dcm': b'b'}}
        # Already stored as secondary; the unrelated DICOM file is no conflict.
        (operation,), reports, _ = self.run_archive(staged, {'v': {
            '1/DICOM/a.dcm': b'img', '1/DICOM/b.dcm': b'b',
            '1/secondary/a.dcm': b'new', '1/secondary/b.dcm': b'b'}})
        self.assertIn('/uploaded/', operation[2])
        self.assertEqual(reports, {})
        # In neither: name both places, so that a person must choose.
        operations, reports, _ = self.run_archive(staged, {'v': {
            '1/DICOM/a.dcm': b'img', '1/DICOM/b.dcm': b'b',
            '1/secondary/a.dcm': b'old', '1/secondary/b.dcm': b'b'}})
        self.assert_held(operations, 'v')
        (report,), = reports.values()
        base = '/data/experiments/v/scans/1/resources/'
        self.assertEqual(report['xnat'], [base + 'DICOM/files/a.dcm', base + 'secondary/files/a.dcm'])

    def test_a_session_that_cannot_be_held_does_not_block_the_next(self):
        operations, reports, log = self.run_archive(
            {'v': {'1.R/FILES/a': b'new'}, 'w': {'1.R/FILES/a': b'ok'}},
            {'v': {'1/FILES/a': b'old'}, 'w': {'1/FILES/a': b'ok'}}, fail_move=['v'])
        self.assertEqual([o[1] for o in operations], ['/buckets/b/staged/p.s.w'])
        self.assertIn('could not hold it', log)

    def test_session_is_not_moved_without_its_report(self):
        operations, reports, _ = self.run_archive(
            {'v': {'1.R/FILES/a': b'new'}}, {'v': {'1/FILES/a': b'old'}}, fail_put=True)
        self.assertEqual((operations, reports), ([], {}))

    def test_scan_folders_sharing_an_id_are_matched_separately(self):
        # A is stored as secondary, B as DICOM. A's name in DICOM is another image.
        staged = {'1.A/DICOM/a.dcm': b'aaa', '1.B/DICOM/b.dcm': b'bbb'}
        stored = {'1/DICOM/a.dcm': b'img', '1/DICOM/b.dcm': b'bbb', '1/secondary/a.dcm': b'aaa'}
        (operation,), reports, _ = self.run_archive({'v': staged}, {'v': stored})
        self.assertIn('/uploaded/', operation[2])
        _, reports, _ = self.run_archive({'v': staged}, {'v': {**stored, '1/secondary/a.dcm': b'old'}})
        (report,), = reports.values()
        self.assertEqual(len(report['xnat']), 2)
        self.assertEqual(report['staged'], 'staged/p.s.v/1.A/DICOM/a.dcm')

    def test_unrelated_file_does_not_redirect_a_shared_scan_id(self):
        # a is stored as DICOM and b as secondary; secondary/a is another image.
        (operation,), reports, _ = self.run_archive(
            {'v': {'1.A/DICOM/a.dcm': b'aaa', '1.B/DICOM/b.dcm': b'bbb'}},
            {'v': {'1/DICOM/a.dcm': b'aaa', '1/secondary/a.dcm': b'img', '1/secondary/b.dcm': b'bbb'}})
        self.assertIn('/uploaded/', operation[2])
        self.assertEqual(reports, {})

    def test_nested_manifest_is_data_and_never_discarded(self):
        operations, _, log = self.run_archive(
            {'v': {'1.R/FILES/a': b'x', '1.R/FILES/MANIFEST.json': b'{}', '1.R/FILES/sub/MANIFEST.json': b'd'}},
            {'v': {'1/FILES/a': b'x'}}, backed_up=['v'])
        self.assertEqual(operations, [])
        self.assertIn('sub/MANIFEST.json', log)

    def test_only_the_session_metadata_file_is_ignored(self):
        operations, reports, _ = self.run_archive(
            {'v': {'METADATA.yaml': b'?', '1.R/FILES/sub/METADATA.yaml': b'new', '1.R/FILES/a': b'x'}},
            {'v': {'1/FILES/sub/METADATA.yaml': b'old', '1/FILES/a': b'x'}})
        self.assert_held(operations, 'v')

    def test_uploader_leaves_matching_files_alone(self):
        """The startup patch may resume a resource only if a staged file is missing or differs."""
        source = TEMPLATE.read_text()
        start = source.index('complete_without_checksums = (')
        code = source[start:source.index('\\n        if checksums', start)].replace('\\n', '\n')
        for local, complete in (({'a': 1}, True), ({'a': 2}, False), ({'a': 1, 'new': 1}, False), ({}, False)):
            with self.subTest(local=local):
                scope = {'checksums': {'a': '', 'older': ''}, 'local_sizes': local,
                         'remote_sizes': {'a': 1, 'older': 5}}
                exec(code, scope)
                self.assertEqual(scope['complete_without_checksums'], complete)


if __name__ == '__main__':
    unittest.main()
