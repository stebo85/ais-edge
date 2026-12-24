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


if __name__ == '__main__':
    unittest.main()
