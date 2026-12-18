"""Stanford's Samba append adapter for the pinned xnat-ingest 0.15.6 CLI."""
import hashlib
import io
import json
import os
import re
import tarfile
from urllib.parse import quote

import xnat
from xnat_ingest.api import upload_api
from xnat_ingest.cli import cli
from xnat_ingest.helpers import remotes

from stanford_raw import identifiers, missing, staged


_create_jsession = xnat._create_jsession


def create_jsession(requests_session, server, user, password, provider, debug, logger):
    # The XNAT landing page can take longer than xnatpy's 10s alias-login limit.
    if re.fullmatch(r"[\da-f]{8}(?:-[\da-f]{4}){3}-[\da-f]{12}", user, re.I):
        response = requests_session.get(server.rstrip("/"), timeout=60, auth=(user, password))
        return response.cookies.get("JSESSIONID")
    return _create_jsession(requests_session, server, user, password, provider, debug, logger)


def send_file(resource, local, path):
    if local.stat().st_size:
        resource.upload(local, quote(path), overwrite=False)
        return
    # A direct zero-byte PUT is ignored. Extract a single empty tar member
    # only for an absent path, never to replace an existing file.
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as archive:
        archive.addfile(tarfile.TarInfo(path))
    stream.seek(0)
    resource.upload_data(stream, "empty.tar", extract=True, overwrite=False)


def append_raw(listing, connection):
    project, _, label = identifiers(listing.name)
    objects = {"/".join(parts): obj for parts, obj in listing.objects}

    def read_json(path):
        stream = io.BytesIO()
        listing.bucket.download_fileobj(objects[path].key, stream)
        return json.loads(stream.getvalue())

    scan, name, root, files, checksums = staged(
        {path: obj.size for path, obj in objects.items()}, read_json)
    xproject = connection.projects[project]

    def remaining(resource):
        return missing(connection.get(resource.uri + "/files?format=json").json(), files, checksums)

    try:
        xsession = xproject.experiments[label]
        resource = xsession.scans[scan].resources[name]
    except KeyError:
        resource = None
        wanted = set(files)
    else:
        wanted = remaining(resource)
        if not wanted:
            return

    # The generic FileSet checksum base can drop a shared subdirectory.
    # Verify against the actual resource root before making any XNAT writes.
    directory = listing.cache_path / root
    for path in wanted:
        with (directory / path).open("rb") as stream:
            if hashlib.file_digest(stream, "md5").hexdigest() != checksums[path]:
                raise ValueError(f"staged checksum mismatch at {path!r}")
    if resource is None:
        session = upload_api.ImagingSession.load(
            listing.cache_path, require_manifest=True, check_checksums=False)
        session.session_id = label
        xsession = upload_api.get_xnat_session(session, xproject)
        resource, _ = upload_api.get_xnat_resource(session.scans[scan].resources[name], xsession)
        if resource is None:
            raise RuntimeError("resource appeared during creation, retrying next pass")

    for path in sorted(wanted):
        send_file(resource, directory / path, path)
    if remaining(resource):
        raise RuntimeError("XNAT has not catalogued every uploaded path")
    upload_api.logger.info("Successfully uploaded all files in '%s'", listing.name)
    connection.put(f"/data/experiments/{xsession.id}?triggerPipelines=true")


class StanfordListing(remotes.S3SessionListing):
    def all_uploaded(self, connection):
        if not self.name.endswith("." + os.environ["SAMBA_VISIT"]):
            return super().all_uploaded(connection)
        # 0.15.6 calls this after the dry-run guard, inside per-session error
        # handling. Complete raw appends here so the generic basename-only
        # comparison cannot skip, flatten or re-upload a nested resource.
        append_raw(self, connection)
        return True


if __name__ == "__main__":
    xnat._create_jsession = create_jsession
    remotes.S3SessionListing = StanfordListing
    cli()
