"""End-to-end check of the central uploader against a live XNAT.

Run inside a pod that runs the xnat-upload.yaml.tpl loop on a TEST bucket:

    kubectl exec -i <canary-pod> -- python3 - run < uploader-canary.py

It stages sessions the way the edge does (xnat-ingest v5 layout), waits for the
pod's own loop to import them into a private project it creates, and compares
every byte. The project and the staged test data are always removed.
"""
import base64
import hashlib
import io
import json
import os
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

import boto3
from pydicom.dataset import FileDataset, FileMetaDataset
from pydicom.uid import ExplicitVRLittleEndian, generate_uid

BUCKET = os.environ["S3_BUCKET"]
assert "canary" in BUCKET, f"refusing to run against bucket {BUCKET!r}"
HOST = os.environ["ACFLOW_HOST"].rstrip("/")
PROJECT = "ingest_canary_" + uuid.uuid4().hex[:8]
CONTEXT = ssl._create_unverified_context()
AUTH = base64.b64encode(
    f"{os.environ['ACFLOW_USER']}:{os.environ['ACFLOW_PASS']}".encode()
).decode()
JSESSION = None
MR = "1.2.840.10008.5.1.4.1.1.4"

s3 = boto3.client(
    "s3",
    endpoint_url=os.environ["AWS_ENDPOINT_URL"],
    aws_access_key_id=os.environ["S3_ACCESS_KEY"],
    aws_secret_access_key=os.environ["S3_SECRET_KEY"],
    region_name="us-east-1",
)


def xnat(method, path, data=None, ok=(200, 201), basic=False):
    request = urllib.request.Request(HOST + path, data=data, method=method)
    if basic:
        request.add_header("Authorization", f"Basic {AUTH}")
    else:
        request.add_header("Cookie", f"JSESSIONID={JSESSION}")
    if data is not None:
        request.add_header("Content-Type", "application/octet-stream")
    try:
        with urllib.request.urlopen(request, timeout=120, context=CONTEXT) as response:
            status, body = response.status, response.read()
    except urllib.error.HTTPError as exc:
        status, body = exc.code, exc.read()
    assert status in ok, (method, path, status, body[:300])
    return body


def rows(path):
    body = xnat("GET", path + "?format=json", ok=(200, 404))
    try:
        return json.loads(body)["ResultSet"]["Result"]
    except (ValueError, KeyError):
        return []


def dicom(study, series, number, sop=MR, modality="MR", padding=0):
    uid = generate_uid()
    meta = FileMetaDataset()
    meta.TransferSyntaxUID = ExplicitVRLittleEndian
    meta.MediaStorageSOPClassUID = sop
    meta.MediaStorageSOPInstanceUID = uid
    ds = FileDataset(None, {}, file_meta=meta, preamble=b"\0" * 128)
    ds.SOPClassUID, ds.SOPInstanceUID, ds.Modality = sop, uid, modality
    ds.PatientID, ds.PatientName = "canary", "SYNTHETIC^CANARY"
    ds.StudyDate, ds.StudyID = "20260101", "1"
    ds.StudyInstanceUID, ds.SeriesInstanceUID = study, series
    ds.SeriesNumber, ds.InstanceNumber = number, 1
    ds.SeriesDescription = f"series{number}"
    ds.ImageComments = "x" * padding
    stream = io.BytesIO()
    ds.save_as(stream, enforce_file_format=True)
    return f"{uid}.dcm", stream.getvalue()


def stage(session, resources, metadata):
    """Publish a session as the edge uploader does, marker last."""
    prefix = f"incoming/edge-canary/{session}/"
    for (path, datatype), files in resources.items():
        for name, body in files.items():
            s3.put_object(Bucket=BUCKET, Key=f"{prefix}{path}/{name}", Body=body)
        manifest = {
            "datatype": datatype,
            "checksums": {n: hashlib.md5(b).hexdigest() for n, b in files.items()},
        }
        s3.put_object(
            Bucket=BUCKET,
            Key=f"{prefix}{path}/MANIFEST.json",
            Body=json.dumps(manifest).encode(),
        )
    s3.put_object(
        Bucket=BUCKET, Key=prefix + "METADATA.yaml", Body=json.dumps(metadata).encode()
    )
    s3.put_object(Bucket=BUCKET, Key=prefix + ".upload_complete", Body=b"done")


def keys(prefix):
    pages = s3.get_paginator("list_objects_v2").paginate(Bucket=BUCKET, Prefix=prefix)
    return [o["Key"] for page in pages for o in page.get("Contents", [])]


def wait_drained(sessions, minutes=9):
    """Wait until the loop has moved every session out of incoming/ and staged/."""
    deadline = time.time() + minutes * 60
    while time.time() < deadline:
        left = [
            s
            for s in sessions
            if keys(f"incoming/edge-canary/{s}/") or keys(f"staged/{s}/")
        ]
        if not left:
            return
        time.sleep(5)
    raise AssertionError(f"still staged after {minutes} minutes: {left}")


def session_url(label):
    subject = label.split("_", 1)[0]
    return f"/data/projects/{PROJECT}/subjects/{subject}/experiments/{label}"


def check(name, label, scan, resource, expected):
    base = f"{session_url(label)}/scans/{scan}/resources/{resource}/files"
    found = {urllib.parse.unquote(r["URI"].split("/files/", 1)[1]) for r in rows(base)}
    assert found == expected.keys(), (name, sorted(found), sorted(expected))
    for path, body in expected.items():
        # XNAT lists some names unescaped, so build the address here.
        got = xnat("GET", f"{base}/{urllib.parse.quote(path)}")
        assert hashlib.sha256(got).digest() == hashlib.sha256(body).digest(), (name, path)
    print(f"PASS {name}: {len(expected)} files identical", flush=True)


def raw_metadata(subject):
    return {
        "Modality": "MR",
        "Source": "samba-upload",
        "SourceGroup": "canary",
        "SourceProject": PROJECT,
        "SourceSubject": subject,
    }


def main():
    raw = ("1.SambaUpload/FILES", "generic/file-set")
    label = {s: f"{s}_samba_upload" for s in ("alpha", "beta", "gamma", "delta")}
    session = {s: f"{PROJECT}.{s}.samba_upload" for s in label}
    study_session, study_label = f"{PROJECT}.scan.1", "scan_1"
    study = generate_uid()
    series = {n: generate_uid() for n in (1, 2, 3, 4, 5, 99)}

    scans = {
        1: dict(dicom(study, series[1], 1) for _ in range(4)),
        2: dict([dicom(study, series[2], 2, "1.2.840.10008.5.1.4.1.1.4.3")]),
        3: dict([dicom(study, series[3], 3, "1.2.840.10008.5.1.4.1.1.11.3", "PR")]),
        4: dict([dicom(study, series[4], 4, "1.2.840.10008.5.1.4.1.1.4.2")]),
    }
    phoenix = dict([dicom(study, series[99], 99, "1.2.840.10008.5.1.4.1.1.88.22", "SR")])

    def study_resources():
        out = {(f"{n}.series{n}/DICOM", "medimage/dicom-series"): f for n, f in scans.items()}
        out["99.PhoenixZIPReport/DICOM", "medimage/dicom-series"] = phoenix
        return out

    files = {
        "alpha": {"S001-1_physio/pulse one.log": b"pulse" * 50, "meas/a [1]+#é.dat": os.urandom(5000)},
        "beta": {"only/nested.dat": os.urandom(70000)},
        "gamma": {"g1.dat": b"original-content", "g2.dat": b"unchanged"},
        "delta": {"big.dat": os.urandom(1 << 20) * 300},
    }
    print("first import", flush=True)
    stage(study_session, study_resources(), {"Modality": ["MR", "PR", "SR"], "PatientID": f"scan@canary/{PROJECT}"})
    for s, f in files.items():
        stage(session[s], {raw: f}, raw_metadata(s))
    wait_drained([study_session, *session.values()])
    for s, f in files.items():
        check(f"raw upload {s}", label[s], "1", "FILES", f)
    for n, resource in ((1, "DICOM"), (2, "secondary"), (3, "secondary"), (4, "secondary")):
        check(f"DICOM scan {n}", study_label, n, resource, scans[n])
    listed = rows(f"{session_url(study_label)}/scans")
    types = {r["ID"]: r["xsiType"] for r in listed}
    assert types == {
        "1": "xnat:mrScanData", "2": "xnat:mrScanData",
        "3": "xnat:otherDicomScanData", "4": "xnat:otherDicomScanData",
    }, types
    print("PASS scan types; PhoenixZIPReport left out", flush=True)
    experiments = rows(f"/data/projects/{PROJECT}/experiments")
    assert {e["label"] for e in experiments} == {study_label, *label.values()}
    assert {e["xsiType"] for e in experiments} == {"xnat:mrSessionData"}, experiments
    print("PASS session labels and types", flush=True)

    print("second import", flush=True)
    # alpha: a later batch with only new files
    extra = {"meas/later.dat": os.urandom(4000)}
    stage(session["alpha"], {raw: extra}, raw_metadata("alpha"))
    # beta: XNAT holds a truncated copy; the complete file is sent again
    path = f"{session_url(label['beta'])}/scans/1/resources/FILES/files/only/nested.dat"
    xnat("PUT", path + "?inbody=true&overwrite=true", files["beta"]["only/nested.dat"][:1000])
    assert len(xnat("GET", path)) == 1000
    stage(session["beta"], {raw: files["beta"]}, raw_metadata("beta"))
    # gamma: corrected content of the same size must not replace XNAT's copy
    corrected = {**files["gamma"], "g1.dat": b"CORRECTED-bytes!"}
    assert len(corrected["g1.dat"]) == len(files["gamma"]["g1.dat"])
    stage(session["gamma"], {raw: corrected}, raw_metadata("gamma"))
    # scan: the study is sent again with one late image and one late series
    scans[1].update([dicom(study, series[1], 1)])
    scans[5] = dict([dicom(study, series[5], 5)])
    stage(study_session, study_resources(), {"Modality": ["MR", "PR", "SR"], "PatientID": f"scan@canary/{PROJECT}"})
    wait_drained([study_session, session["alpha"], session["beta"], session["gamma"]])
    check("appended batch", label["alpha"], "1", "FILES", files["alpha"] | extra)
    check("truncated file repaired", label["beta"], "1", "FILES", files["beta"])
    check("same-size correction left alone", label["gamma"], "1", "FILES", files["gamma"])
    held = keys("conflicts/")
    assert any(k.endswith(f"/{session['gamma']}/1.SambaUpload/FILES/g1.dat") for k in held), held
    assert any(k.endswith(f"/{session['gamma']}.differences.json") for k in held), held
    assert not any(session[s] in k for s in ("alpha", "beta") for k in held), held
    print("PASS correction held in conflicts/", flush=True)
    check("late image", study_label, 1, "DICOM", scans[1])
    check("late series", study_label, 5, "DICOM", scans[5])
    check("unchanged scan", study_label, 3, "secondary", scans[3])
    uploaded = keys("uploaded/")
    assert any(f"/{session['delta']}/" in k for k in uploaded)
    print("PASS all", flush=True)


if __name__ == "__main__" and sys.argv[1:] == ["run"]:
    JSESSION = xnat("POST", "/data/JSESSION", b"", basic=True).decode().strip()
    if not any(b["Name"] == BUCKET for b in s3.list_buckets()["Buckets"]):
        s3.create_bucket(Bucket=BUCKET)
    xnat("PUT", f"/data/projects/{PROJECT}?name={PROJECT}&accessibility=private", b"")
    print("created private project", PROJECT, flush=True)
    try:
        main()
    finally:
        assert PROJECT.startswith("ingest_canary_")
        xnat("DELETE", f"/data/projects/{PROJECT}?removeFiles=true")
        for prefix in ("incoming/", "staged/", "uploaded/", "conflicts/"):
            for key in keys(prefix):
                s3.delete_object(Bucket=BUCKET, Key=key)
        print("removed the test project and staged data", flush=True)
        xnat("DELETE", "/data/JSESSION")
