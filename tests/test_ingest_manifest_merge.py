import ast
import io
import json
from pathlib import Path
import textwrap
import unittest


TEMPLATE = Path(__file__).resolve().parents[1] / 'manifests/01-management/xnat-upload.yaml.tpl'


def load_merge():
    text = TEMPLATE.read_text()
    block = text.split('              promote_incoming_sessions() {', 1)[1]
    block = block.split("python3 - <<'PY'\n", 1)[1].split('\n              PY', 1)[0]
    tree = ast.parse(textwrap.dedent(block))
    namespace = {'json': json, 'bucket': 'test'}
    fn = next(node for node in tree.body if isinstance(node, ast.FunctionDef)
              and node.name == 'merged_resource_manifests')
    exec(compile(ast.Module(body=[fn], type_ignores=[]), str(TEMPLATE), 'exec'), namespace)
    return namespace['merged_resource_manifests']


class Store:
    def __init__(self):
        self.bodies = {}

    def get_object(self, Bucket, Key):
        return {'Body': io.BytesIO(json.dumps(self.bodies[Key]).encode())}


class ManifestMergeTests(unittest.TestCase):
    source = 'incoming/edge/p.s.v/'
    destination = 'staged/p.s.v/'
    root = '1.SambaUpload/FILES/'

    def setUp(self):
        self.merge = load_merge()
        self.store = Store()

    def objects(self, prefix, files, checksums=None, datatype='generic/file-set'):
        objects = [{'Key': prefix + self.root + path, 'Size': size} for path, size in files.items()]
        if checksums is not None:
            key = prefix + self.root + 'MANIFEST.json'
            objects.append({'Key': key, 'Size': 100})
            self.store.bodies[key] = {'datatype': datatype, 'checksums': checksums}
        return objects

    def plan(self, source, destination):
        entries = [(obj, obj['Key'][len(self.source):]) for obj in source]
        return self.merge(self.store, self.source, self.destination, entries, destination)

    def test_appended_batch_retains_previous_manifest_entries(self):
        old = {f'meas/old{i}.dat': i + 1 for i in range(5)}
        new = {'meas/new.dat': 6, 'empty.dat': 0}
        before = {path: f'old-{path}' for path in old}
        after = {path: f'new-{path}' for path in new}
        result = self.plan(self.objects(self.source, new, after),
                           self.objects(self.destination, old, before))
        self.assertEqual(result[self.root + 'MANIFEST.json']['checksums'], before | after)

    def test_newer_batch_replaces_checksum_for_changed_nonempty_file(self):
        result = self.plan(self.objects(self.source, {'a.dat': 4}, {'a.dat': 'new'}),
                           self.objects(self.destination, {'a.dat': 3}, {'a.dat': 'old'}))
        self.assertEqual(result[self.root + 'MANIFEST.json']['checksums'], {'a.dat': 'new'})

    def test_empty_replacement_is_blocked(self):
        with self.assertRaisesRegex(ValueError, 'empty replacement'):
            self.plan(self.objects(self.source, {'a.dat': 0}, {'a.dat': 'empty'}),
                      self.objects(self.destination, {'a.dat': 3}, {'a.dat': 'old'}))

    def test_incomplete_existing_manifest_is_blocked(self):
        with self.assertRaisesRegex(ValueError, 'coverage mismatch'):
            self.plan(self.objects(self.source, {'b.dat': 4}, {'b.dat': 'new'}),
                      self.objects(self.destination, {'a.dat': 3}, {}))

    def test_missing_incoming_manifest_cannot_invalidate_existing_manifest(self):
        with self.assertRaisesRegex(ValueError, 'coverage mismatch'):
            self.plan(self.objects(self.source, {'b.dat': 4}),
                      self.objects(self.destination, {'a.dat': 3}, {'a.dat': 'old'}))

    def test_retry_after_one_file_has_already_moved(self):
        source = self.objects(self.source, {'c.dat': 5}, {'b.dat': 'b', 'c.dat': 'c'})
        destination = self.objects(self.destination, {'a.dat': 3, 'b.dat': 4}, {'a.dat': 'a'})
        result = self.plan(source, destination)
        self.assertEqual(result[self.root + 'MANIFEST.json']['checksums'],
                         {'a.dat': 'a', 'b.dat': 'b', 'c.dat': 'c'})

    def test_conflicting_datatypes_are_blocked(self):
        with self.assertRaisesRegex(ValueError, 'datatypes'):
            self.plan(self.objects(self.source, {'b.dat': 4}, {'b.dat': 'b'}, 'other/type'),
                      self.objects(self.destination, {'a.dat': 3}, {'a.dat': 'a'}))


if __name__ == '__main__':
    unittest.main()
