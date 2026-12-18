"""Publish a Samba batch to a possibly populated resource using the edge's rclone."""
import json
from pathlib import Path
import re
import subprocess
import sys

MANIFEST = "__MANIFEST__.json"


def checksums(manifest):
    values = manifest["checksums"]
    if (manifest["datatype"] != "generic/file-set" or not isinstance(values, dict)
            or not all(re.fullmatch("[a-f0-9]{32}", value) for value in values.values())):
        raise ValueError("invalid raw resource manifest")
    return values


def listing(remote):
    result = subprocess.run(
        ["rclone", "lsjson", remote, "--recursive", "--files-only", "--no-modtime"],
        stdout=subprocess.PIPE,
    )
    if result.returncode == 3:  # rclone: directory does not exist (first pickup)
        return {}
    result.check_returncode()
    return {row["Path"]: row["Size"] for row in json.loads(result.stdout)}


def publish(source, remote, options):
    metadata = json.loads((source / "__METADATA__.json").read_bytes())
    if metadata.get("Source") != "samba-upload":
        raise ValueError("expected Samba upload metadata")
    # The raw stager publishes exactly one scan resource per batch.
    manifest_path, = source.glob("*/*/" + MANIFEST)
    resource = manifest_path.parent
    root = resource.relative_to(source).as_posix()
    remote_dir = remote.rstrip("/") + "/" + root + "/"
    incoming = json.loads(manifest_path.read_bytes())
    new = checksums(incoming)
    local = {path.relative_to(resource).as_posix(): path.stat().st_size
             for path in resource.rglob("*") if path.is_file() and path != manifest_path}
    if not local or local.keys() != new.keys():
        raise ValueError("incoming manifest does not cover the raw resource")

    previous = listing(remote_dir)
    merged = {}
    if MANIFEST in previous:
        old = json.loads(subprocess.check_output(["rclone", "cat", remote_dir + MANIFEST]))
        merged.update(checksums(old))
        del previous[MANIFEST]
    if any(size == 0 and previous.get(path, 0) > 0 for path, size in local.items()):
        raise ValueError("empty file would replace non-empty staged data")
    # A retry may already have copied part of this batch before publishing
    # its manifest. Only entries accounted for by one of the two are safe.
    expected = {**previous, **local}
    merged.update(new)
    if expected.keys() != merged.keys():
        raise ValueError("merged manifest does not cover the staged resource")

    # Exclude the unmerged sidecar from the parallel transfer. Keep the local
    # batch intact until the combined manifest is durable. A failure here
    # leaves the existing manifest available for the next attempt.
    subprocess.run(["rclone", "copy", str(source), remote, *options,
                    "--exclude", "/" + root + "/" + MANIFEST, "--checksum"], check=True)
    actual = listing(remote_dir)
    actual.pop(MANIFEST, None)
    if actual != expected:
        raise ValueError("staged files changed during transfer")
    body = json.dumps(dict(incoming, checksums=merged), sort_keys=True).encode()
    subprocess.run(["rclone", "rcat", remote_dir + MANIFEST], input=body, check=True)


if __name__ == "__main__":
    publish(Path(sys.argv[1]), sys.argv[2], sys.argv[3:])
