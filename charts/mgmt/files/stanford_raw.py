"""Samba resource checks shared by the uploader and S3 reclaimer (stdlib only)."""
import base64
import json
import os
import re
import ssl
import subprocess
import sys
from urllib.parse import unquote
from urllib.request import Request, urlopen


def identifiers(name):
    project, subject, visit = name.split(".")
    if not all(re.fullmatch(r"[\w-]+", part) for part in (project, subject, visit)):
        raise ValueError("invalid Samba session name")
    return project, subject, f"{subject}_{visit}"


def staged(objects, read_json):
    """Expect the one scan resource and two sidecars emitted by stanford-stage-raw."""
    for path in objects:
        if any(p in ("", ".", "..") for p in path.split("/")) or "\\" in path:
            raise ValueError("unsafe staged path")
    manifest, = [p for p in objects if p.endswith("/__MANIFEST__.json")]
    scan, resource, _ = manifest.split("/")
    scan_id, _ = scan.split(".", 1)
    if not all(re.fullmatch(r"[\w-]+", p) for p in (scan_id, resource)):
        raise ValueError("invalid scan or resource")
    if read_json("__METADATA__.json").get("Source") != "samba-upload":
        raise ValueError("expected Samba metadata")
    data = read_json(manifest)
    root = f"{scan}/{resource}/"
    files = {path[len(root):]: size for path, size in objects.items()
             if path.startswith(root) and path != manifest}
    checksums = data["checksums"]
    if (data["datatype"] != "generic/file-set" or not files or len(files) + 2 != len(objects)
            or not isinstance(checksums, dict) or files.keys() != checksums.keys()
            or not all(re.fullmatch("[a-f0-9]{32}", digest) for digest in checksums.values())):
        raise ValueError("staged manifest does not cover exactly the raw resource")
    return scan_id, resource, root, files, checksums


def missing(payload, files, checksums):
    """Older batches may exist. Every overlapping relative path must agree."""
    seen = set()
    for row in payload["ResultSet"]["Result"]:
        _, path = row["URI"].split("/files/", 1)
        path = unquote(path)
        if not path or path in seen:
            raise ValueError("ambiguous XNAT file listing")
        seen.add(path)
        if path in files:
            digest = row.get("digest") or row.get("Digest")
            if int(row["Size"]) != files[path] or (digest and digest.lower() != checksums[path]):
                raise ValueError(f"conflicting XNAT file at {path!r}")
    return files.keys() - seen


def verify_archive(name, bucket, prefix, listing):
    """Verify the same S3 snapshot the archive copy will use."""
    project, subject, label = identifiers(name)
    if listing.get("IsTruncated"):
        raise ValueError("incomplete S3 listing")
    objects = {}
    for item in listing["Contents"]:
        key = item["Key"]
        if not key.startswith(prefix):
            raise ValueError("unexpected S3 prefix")
        if not key.endswith("/"):
            objects[key[len(prefix):]] = item["Size"]

    def read_json(path):
        return json.loads(subprocess.check_output(
            ["aws", "s3", "cp", f"s3://{bucket}/{prefix}{path}", "-", "--only-show-errors"]))

    scan, resource, _, files, checksums = staged(objects, read_json)
    url = (os.environ["XNAT_SERVER"].rstrip("/") + f"/data/projects/{project}/subjects/{subject}"
           f"/experiments/{label}/scans/{scan}/resources/{resource}/files?format=json")
    request = Request(url)
    # Match reclaim-staged.sh's fallback when /data/JSESSION is unavailable.
    # Never forward credentials to a redirect target.
    if os.environ.get("XNAT_JSESSION"):
        request.add_unredirected_header("Cookie", "JSESSIONID=" + os.environ["XNAT_JSESSION"])
    else:
        auth = f'{os.environ["XNAT_USER"]}:{os.environ["XNAT_PASS"]}'.encode()
        request.add_unredirected_header("Authorization", "Basic " + base64.b64encode(auth).decode())
    context = ssl._create_unverified_context() if os.getenv("XNAT_VERIFY_SSL") == "false" else None
    with urlopen(request, timeout=60, context=context) as response:
        if missing(json.load(response), files, checksums):
            raise ValueError("missing staged paths in XNAT")


if __name__ == "__main__":
    verify_archive(*sys.argv[1:], json.load(sys.stdin))
