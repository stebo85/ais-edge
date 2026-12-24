import ast
from pathlib import Path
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
        fn = next(node for node in tree.body if isinstance(node, ast.FunctionDef)
                  and node.name == 'xnat_session_matches_staged_files')
        namespace = {'urllib': urllib}
        exec(compile(ast.Module(body=[fn], type_ignores=[]), str(TEMPLATE), 'exec'), namespace)
        self.matches = namespace['xnat_session_matches_staged_files']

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
                self.assertTrue(self.check_scan_resources(
                    {'8.relB1/DICOM/a.dcm': 100}, {'secondary': {'a.dcm': 100}}, status))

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


if __name__ == '__main__':
    unittest.main()
