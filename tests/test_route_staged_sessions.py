"""Run the sorter's routing script: batches are renamed whole, never merged."""

import json
import re
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

TEMPLATE = Path(__file__).parents[1] / "manifests/02-edge/xnat-ingest.yaml.tpl"


class RouteStagedSessionsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.staging = self.root / "staging"
        self.staging.mkdir()
        text = TEMPLATE.read_text()
        body = re.search(r"  route-staged-sessions.py: \|\n(.*?)\n  stage-samba-uploads.py:", text, re.S)
        (self.root / "route.py").write_text(textwrap.dedent(body.group(1)))
        # The test metadata is JSON, so PyYAML is not needed here
        (self.root / "yaml.py").write_text("import json\nsafe_load = json.load\n")

    def route(self, **files):
        build = self.root / "build"
        build.mkdir(exist_ok=True)
        if files:
            resource = build / "p.s.v" / "1" / "DICOM"
            resource.mkdir(parents=True)
            (build / "p.s.v" / "METADATA.yaml").write_text("{}")
            for name, content in files.items():
                (resource / name).write_text(content)
            (resource / "MANIFEST.json").write_text(json.dumps({"checksums": dict.fromkeys(files, "")}))
        subprocess.run([sys.executable, "-B", self.root / "route.py", build, self.staging],
                       check=True, capture_output=True)
        self.assertEqual(list(build.iterdir()), [])

    def files(self, path):
        return {p.name: p.read_text() for p in (path / "1" / "DICOM").iterdir() if p.name != "MANIFEST.json"}

    def test_batches_queue_in_order_and_stay_whole(self):
        self.route(a="1")
        self.route(a="corrected", b="2")
        self.route(c="3")
        session, queue = self.staging / "p.s.v", self.staging / "__queued__" / "p.s.v"
        self.assertEqual(self.files(session), {"a": "1"})
        self.assertEqual(sorted(p.name for p in queue.iterdir()), ["000001", "000002"])

        session.rename(self.root / "taken1")  # as the uploader does
        self.route(d="4")
        self.assertEqual(self.files(session), {"a": "corrected", "b": "2"})
        manifest = json.loads((session / "1" / "DICOM" / "MANIFEST.json").read_text())
        self.assertEqual(sorted(manifest["checksums"]), ["a", "b"])

        session.rename(self.root / "taken2")
        self.route()
        self.assertEqual(self.files(session), {"c": "3"})
        session.rename(self.root / "taken3")
        self.route()
        self.assertEqual(self.files(session), {"d": "4"})
        self.assertFalse(queue.exists())


if __name__ == "__main__":
    unittest.main()
