"""Run the adapter from xnat-upload.yaml.tpl inside the pinned upstream image.

Skipped where accessionflow is not installed. To run it:

    docker run --rm --network none -v "$PWD:/w:ro" -w /w --entrypoint python3 \\
      ghcr.io/australian-imaging-service/accessionflow:0.21.1 \\
      -m unittest tests.test_store_adapter
"""
import hashlib
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import textwrap
from types import SimpleNamespace
import unittest
from unittest import mock

TEMPLATE = Path(__file__).resolve().parents[1] / "manifests/01-management/xnat-upload.yaml.tpl"


def adapter_source():
    block = TEMPLATE.read_text().split("              store_staged_sessions() {", 1)[1]
    return textwrap.dedent(block.split("<<'PY'\n", 1)[1].split("\n              PY", 1)[0])


def load_adapter():
    """Apply the adjustments once, without starting the upload."""
    if not getattr(load_adapter, "done", False):
        with mock.patch("accessionflow.cli.cli") as cli, mock.patch.object(
            sys, "argv", ["-", "s3://b/staged", "http://x"]
        ):
            exec(compile(adapter_source(), "adapter", "exec"), {"__name__": "adapter"})
        cli.assert_called_once_with(
            ["store", "xnat", "s3://b/staged", "http://x"], prog_name="accessionflow"
        )
        load_adapter.done = True


class SourceTests(unittest.TestCase):
    def test_no_installed_source_is_rewritten(self):
        self.assertNotIn("write_text", adapter_source())

    def test_no_old_environment_names_remain(self):
        # accessionflow ignores XINGEST_* without any error.
        self.assertNotIn("XINGEST_", TEMPLATE.read_text())


@unittest.skipUnless(importlib.util.find_spec("accessionflow"), "needs the upstream image")
class AdapterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        load_adapter()
        from accessionflow.stores.xnat import remotes
        from accessionflow.stores.xnat.api import store_api

        cls.remotes, cls.store_api = remotes, store_api

    def compare(self, local, remote):
        """Compare {name: (digest, size)} staged files with those on XNAT."""
        on_xnat = self.remotes.XnatChecksums()
        on_xnat.update({n: d for n, (d, _) in remote.items()})
        on_xnat.sizes = {n: s for n, (_, s) in remote.items()}
        return self.store_api.compare_resource_with_xnat(
            {n: d for n, (d, _) in local.items()}, on_xnat, {n: s for n, (_, s) in local.items()}
        )

    def test_both_callers_use_the_adjusted_comparison(self):
        self.assertIs(
            self.remotes.compare_resource_with_xnat, self.store_api.compare_resource_with_xnat
        )

    def test_later_batch_sends_only_its_new_files(self):
        result = self.compare({"new": ("a", 5)}, {"old": ("", 9)})
        self.assertTrue(result.repairable)
        self.assertEqual(result.missing, {"new"})

    def test_files_only_on_xnat_do_not_make_it_incomplete(self):
        self.assertTrue(self.compare({"a": ("a", 5)}, {"a": ("", 5), "old": ("", 9)}).complete)

    def test_truncated_file_is_sent_again(self):
        for digest in ("", "other"):
            result = self.compare({"a": ("a", 5), "b": ("b", 5)}, {"a": (digest, 2), "b": ("", 5)})
            self.assertTrue(result.repairable)
            self.assertEqual(result.missing, {"a"})

    def test_same_size_is_never_sent_again(self):
        self.assertTrue(self.compare({"a": ("a", 5)}, {"a": ("", 5)}).complete)
        changed = self.compare({"a": ("a", 5)}, {"a": ("other", 5)})
        self.assertEqual((changed.missing, changed.differing), (set(), {"a"}))
        self.assertFalse(changed.repairable)

    def staged(self, tmp, metadata):
        session = Path(tmp) / "proj.subj.samba_upload"
        resource = session / "1.SambaUpload" / "FILES"
        (resource / "only").mkdir(parents=True)
        (resource / "only" / "a b.dat").write_bytes(b"data")
        checksums = {"only/a b.dat": hashlib.md5(b"data").hexdigest()}
        (resource / "MANIFEST.json").write_text(
            json.dumps({"datatype": "generic/file-set", "checksums": checksums})
        )
        if metadata:
            (session / "METADATA.yaml").write_text(json.dumps(metadata))
        return session

    def test_edge_session_gets_label_modality_and_nested_paths(self):
        from accessionflow.model.accession import Accession

        with tempfile.TemporaryDirectory() as tmp:
            loaded = Accession.load(self.staged(tmp, {"Modality": "MR"}), require_manifest=False)
        self.assertEqual(
            loaded.labels, {"project": "proj", "subject": "subj", "session": "subj_samba_upload"}
        )
        self.assertEqual(loaded.modalities, ("MR",))
        (resource,) = loaded.resources
        self.assertEqual(set(resource.checksums), {"only/a b.dat"})

    def test_listing_and_upload_use_the_same_label(self):
        listing = self.remotes.XnatLocalSessionListing(Path("/x/proj.subj.v1"))
        self.assertEqual(listing.session_id, "subj_v1")
        self.assertEqual((listing.project_id, listing.subject_id), ("proj", "subj"))

    def test_uploads_overwrite_by_default(self):
        import xnat.mixin

        calls = []
        fake = SimpleNamespace(
            uri="/r",
            xnat_session=SimpleNamespace(upload_file=lambda *a, **k: calls.append((a, k))),
            files=SimpleNamespace(clearcache=lambda: None),
        )
        bound = xnat.mixin.AbstractResource.__dict__["upload"].__get__(fake)
        bound("/x/a.dat", "a.dat")
        self.assertTrue(calls[0][1]["overwrite"])

    def test_file_names_are_encoded_once(self):
        import requests
        import xnat.mixin

        calls = []
        fake = SimpleNamespace(
            uri="/r",
            xnat_session=SimpleNamespace(upload_file=lambda *a, **k: calls.append(a[0])),
            files=SimpleNamespace(clearcache=lambda: None),
        )
        bound = xnat.mixin.AbstractResource.__dict__["upload"].__get__(fake)
        bound("/x/a", "sub/a [1]+#?é.dat")
        bound("/x/b+1.dat")
        sent = [requests.Request("PUT", "http://h" + uri).prepare().path_url for uri in calls]
        self.assertEqual(
            sent, ["/r/files/sub/a%20%5B1%5D%2B%23%3F%C3%A9.dat", "/r/files/b%2B1.dat"]
        )


if __name__ == "__main__":
    unittest.main()
