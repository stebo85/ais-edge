#!/usr/bin/env python3
"""Run under the pinned xnat-ingest image, or a venv containing release 0.15.6."""
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch
from urllib.parse import quote, unquote

from xnat_ingest.api.assign_api import assign
from xnat_ingest.model.session import ImagingSession

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("stanford", ROOT / "charts/edge/files/stanford-ingest.py")
stanford = importlib.util.module_from_spec(spec)
spec.loader.exec_module(stanford)

sys.path.insert(0, str(ROOT / "charts/mgmt/files"))
spec = importlib.util.spec_from_file_location("upload", ROOT / "charts/mgmt/files/stanford-upload.py")
upload = importlib.util.module_from_spec(spec)
spec.loader.exec_module(upload)


def exercise_append(session_dir):
    root = session_dir / "1.SambaUpload/FILES"
    (root / "raw.bin").unlink()
    files = {"meas/a/raw.bin": b"existing", "meas/b/raw.bin": b"new", "meas/blank file": b""}
    for path, data in files.items():
        (root / path).parent.mkdir(exist_ok=True, parents=True)
        (root / path).write_bytes(data)
    checksums = {key: hashlib.md5(value).hexdigest() for key, value in files.items()}
    (root / "__MANIFEST__.json").write_text(json.dumps(
        {"datatype": "generic/file-set", "checksums": checksums}))

    bucket = Mock()
    bucket.download_fileobj.side_effect = lambda key, stream: stream.write(
        (session_dir.parent / key.removeprefix("staged/")).read_bytes())
    objects = []
    for path in session_dir.rglob("*"):
        if path.is_file():
            key = "staged/" + str(path.relative_to(session_dir.parent))
            objects.append(SimpleNamespace(key=key, size=path.stat().st_size, last_modified=datetime.now(timezone.utc)))
    bucket.objects.filter.return_value = objects

    remote = {}
    resource = Mock(uri="/resource")

    def put(local, path, overwrite):
        assert not overwrite and unquote(path) not in remote
        remote[unquote(path)] = local.read_bytes()

    def extract(stream, filename, extract, overwrite):
        assert extract and not overwrite
        with tarfile.open(fileobj=stream) as tar:
            member, = tar.getmembers()
            assert member.name not in remote
            remote[member.name] = tar.extractfile(member).read()

    resource.upload.side_effect = put
    resource.upload_data.side_effect = extract
    connection = MagicMock()
    project = SimpleNamespace(experiments={}, xnat_session=Mock())
    connection.projects = {"openrecon": project}
    session = SimpleNamespace(id="E1", scans={"1": SimpleNamespace(resources={"FILES": resource})})
    project.xnat_session.classes.MrSessionData.return_value = session

    def rows():
        return {"ResultSet": {"Result": [{"URI": "/resource/files/" + quote(key), "Size": str(len(value)),
                                           "digest": hashlib.md5(value).hexdigest()}
                                          for key, value in remote.items()]}}

    connection.get.return_value.json.side_effect = rows

    def run(cache, dry_run=False):
        with patch.dict(os.environ, SAMBA_VISIT="samba_upload"), \
                patch.object(upload.remotes, "S3SessionListing", upload.StanfordListing), \
                patch.object(upload.remotes.boto3, "resource") as s3:
            s3.return_value.Bucket.return_value = bucket
            errors = upload.upload_api.upload(
                "s3://bucket/staged", SimpleNamespace(connection=connection),
                store_credentials=Mock(), s3_cache_dir=session_dir.parent / cache,
                raise_errors=True, dry_run=dry_run)
            assert not errors, errors

    run("dry", dry_run=True)
    bucket.download_fileobj.assert_not_called()

    with patch.object(upload.upload_api, "get_xnat_resource", return_value=(resource, None)):
        run("initial")
    assert project.xnat_session.classes.MrSessionData.call_args.kwargs["label"] == "test_samba_upload"
    assert remote == files
    project.experiments["test_samba_upload"] = session
    remote["older"] = b"keep"
    del remote["meas/b/raw.bin"]
    resource.upload.reset_mock()
    run("append")
    run("retry")
    resource.upload.assert_called_once()
    assert remote == {**files, "older": b"keep"}
    assert connection.put.call_count == 2
    remote["meas/blank file"] = b"complete"
    del remote["meas/b/raw.bin"]
    try:
        run("conflict")
    except ValueError as error:
        assert "conflicting XNAT file" in str(error)
    else:
        raise AssertionError("empty file would replace existing XNAT data")
    resource.upload.assert_called_once()
    assert remote["meas/blank file"] == b"complete"
    print("PASS: nested raw creation, selective append, empty file, retry and conflict protection")


client = Mock()
client.get.return_value.cookies = {"JSESSIONID": "session"}
alias = "00000000-0000-0000-0000-000000000000"
assert upload.create_jsession(client, "https://example/", alias, "secret", None, False, None) == "session"
client.get.assert_called_once_with("https://example", timeout=60, auth=(alias, "secret"))
with patch.object(upload, "_create_jsession") as normal_login:
    upload.create_jsession(client, "https://example/", "nonalias", "secret", None, False, None)
    normal_login.assert_called_once()
print("PASS: only the alias landing-page login gets the longer timeout")

with tempfile.TemporaryDirectory() as temp:
    root = Path(temp)
    source, output, archive = (root / p for p in ("raw", "assigned", "archive"))
    subject = source / "polimeni/openrecon/test"
    subject.mkdir(parents=True)
    (subject / "raw.bin").write_bytes(b"raw")
    subprocess.run([sys.executable, str(ROOT / "charts/edge/files/stanford-stage-raw.py"),
                    str(source), str(output), str(archive)], check=True,
                   env={**os.environ, "AIS_EDGE_SAMBA_UPLOAD_ENABLED": "1",
                        "AIS_EDGE_SAMBA_UPLOAD_WAIT_PERIOD": "0", "AIS_EDGE_SAMBA_UPLOAD_ALLOWED_PROJECTS": ""})
    loaded = ImagingSession.load(output / "openrecon.test.samba_upload")
    assert loaded.project_id == "openrecon"
    assert loaded.subject_id == "test"
    assert loaded.metadata["SourceGroup"] == "polimeni"
    assert loaded.scans["1"].resources["FILES"].checksums == {"raw.bin": hashlib.md5(b"raw").hexdigest()}
    print("PASS: raw session loads with the pinned uploader's metadata and checksums")
    exercise_append(output / "openrecon.test.samba_upload")

    # A grouped session uses the new pre-assignment prefix and metadata filename.
    grouped = root / "grouped"
    session = grouped / "_.1.2.3"
    resource = session / "1.Raw/FILES"
    resource.mkdir(parents=True)
    (resource / "test.bin").write_bytes(b"test")
    (resource / "__MANIFEST__.json").write_text(json.dumps({"datatype": "generic/file-set",
        "checksums": {"test.bin": hashlib.md5(b"test").hexdigest()}}))
    metadata = {"__uid__": "1.2.3", "Modality": "MR", "PatientID": "subject@polimeni/openrecon", "AccessionNumber": "visit"}
    config = {"fallbackProject": "misc", "routing": {"enabled": True, "field": "PatientID", "visitFields": ["AccessionNumber"]}}
    stanford.route_metadata(metadata, config)
    (session / "__METADATA__.json").write_text(json.dumps(metadata))
    errors = assign(grouped, root / "build", "StanfordProject", "StanfordSubject", "StanfordVisit", unlink_source="all", raise_errors=True)
    assert not errors, errors
    result = ImagingSession.load(root / "build/openrecon.subject.visit")
    assert result.metadata["SourceGroup"] == "polimeni"
    assert result.project_id == "openrecon"
    assert not session.exists()
    print("PASS: pinned assign honors routed IDs and carries SourceGroup into upload metadata")
