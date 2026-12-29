"""Apply the real startup patches from xnat-upload.yaml.tpl and test appending to existing XNAT resources."""

import contextlib
import hashlib
import io
import logging
import math
import os
import pprint
import shutil
import tempfile
import textwrap
from pathlib import Path
from types import SimpleNamespace
import unittest
import urllib.parse


TEMPLATE = Path(__file__).resolve().parents[1] / "manifests/01-management/xnat-upload.yaml.tpl"

# Minimal verbatim excerpts from unpatched ghcr.io/akshitbeniwal/xnat-ingest:v5
# so the real startup patch block from xnat-upload.yaml.tpl runs unmodified.
UNPATCHED_RESOURCE = """\
        fileset = datatype(fspaths)
        resource = cls(name=resource_dir.name, fileset=fileset, checksums=checksums)
"""

UNPATCHED_FILESET = """\
        return Path(os.path.commonpath([p.parent for p in self.fspaths]))
"""

UNPATCHED_MIXIN = """\
            for file_path in directory.rglob("*"):
                if os.path.getsize(file_path) == 0:
                    continue
"""

UNPATCHED_XNAT_INIT = """\
        response = requests_session.get(server.rstrip("/"), timeout=10, auth=(user, password))
"""

UNPATCHED_REMOTES = """\
import hashlib
import pprint
import tempfile
import typing as ty
from pathlib import Path


def get_xnat_resource(resource: ImagingResource, xsession: ty.Any) -> ty.Any:
    xclasses = xsession.xnat_session.classes
    resource_name = resource.name

    if resource.scan is None:
        try:
            xresource = xsession.resources[resource_name]
        except KeyError:
            pass
        else:
            checksums = get_xnat_checksums(xresource)
            if checksums != resource.checksums:
                difference = {
                    k: (v, resource.checksums[k])
                    for k, v in checksums.items()
                    if v != resource.checksums[k]
                }
                logger.error(
                    "'%s' session resource already exists on XNAT. Please delete on XNAT to overwrite:\\n%s",
                    resource_name,
                    pprint.pformat(difference),
                )
            return None
        logger.debug("Creating session resource %s in %s", resource_name, xsession.label)
        uri = f"{xsession.uri}/resources/{resource_name}"
        xsession.xnat_session.put(uri)
        xsession.clearcache()
        return xsession.xnat_session.create_object(uri)

    try:
        xscan = xsession.scans[resource.scan.id]
    except KeyError:
        if isinstance(xsession, xclasses.MrSessionData):
            default_scan_modality = "MR"
        elif isinstance(xsession, xclasses.PetSessionData):
            default_scan_modality = "PT"
        else:
            default_scan_modality = "CT"
        if resource.metadata:
            image_type = resource.metadata.get("ImageType")
            if image_type and image_type[:2] == [
                "DERIVED",
                "SECONDARY",
            ]:
                modality = "SC"
                resource_name = "secondary"
            else:
                modality = resource.metadata.get("Modality", default_scan_modality)
        else:
            modality = default_scan_modality
        if modality == "SC":
            ScanClass = xclasses.ScScanData
        elif modality == "MR":
            ScanClass = xclasses.MrScanData
        elif modality == "PT":
            ScanClass = xclasses.PetScanData
        elif modality == "CT":
            ScanClass = xclasses.CtScanData
        else:
            SessionClass = type(xsession)
            if SessionClass is xclasses.PetSessionData:
                ScanClass = xclasses.PetScanData
            elif SessionClass is xclasses.CtSessionData:
                ScanClass = xclasses.CtScanData
            else:
                ScanClass = xclasses.MrScanData
            logger.info(
                "Can't determine modality of %s-%s scan, defaulting to the "
                "default for %s sessions, %s",
                resource.scan.id,
                resource.scan.type,
                SessionClass,
                ScanClass,
            )
        logger.debug(
            "Creating scan %s in %s", resource.scan.id, resource.scan.session.path
        )
        xscan = ScanClass(
            id=resource.scan.id,
            type=resource.scan.type,
            parent=xsession,
        )
    try:
        xresource = xscan.resources[resource_name]
    except KeyError:
        pass
    else:
        checksums = get_xnat_checksums(xresource)
        if checksums != resource.checksums:
            difference = {
                k: (v, resource.checksums[k])
                for k, v in checksums.items()
                if v != resource.checksums[k]
            }
            logger.error(
                "'%s' resource in '%s' already exists on XNAT with "
                "different checksums. Please delete on XNAT to overwrite:\\n%s",
                resource_name,
                resource.scan.path,
                pprint.pformat(difference),
            )
        # Ensure that catalog is rebuilt if the file counts are 0
        if not xscan.files:
            xresource.xnat_session.post(
                "/data/services/refresh/catalog?options=populateStats,append,delete,checksum&"
                f"resource=/archive/experiments/{xsession.id}/scans/{xscan.id}"
            )
            if not xscan.files:
                logger.error(
                    "'%s' resource in '%s' already exists on XNAT with "
                    "and is empty. Please delete on XNAT to overwrite\\n",
                    resource_name,
                    resource.scan.path,
                )
        return None
    logger.debug(
        "Creating resource %s in %s",
        resource_name,
        resource.scan.path,
    )
    xresource = xscan.create_resource(resource_name)
    return xresource


def get_xnat_checksums(xresource: ty.Any) -> dict[str, str]:
    result = xresource.xnat_session.get(xresource.uri + "/files")
    if result.status_code != 200:
        raise RuntimeError(
            "Could not download metadata for resource {}. Files "
            "may have been uploaded but cannot check checksums".format(xresource.id)
        )
    return dict((r["Name"], r["digest"]) for r in result.json()["ResultSet"]["Result"])


def calculate_checksums(scan: FileSet) -> ty.Dict[str, str]:
    checksums = {}
    for fspath in scan.fspaths:
        try:
            hsh = hashlib.md5()
            with open(fspath, "rb") as f:
                for chunk in iter(lambda: f.read(HASH_CHUNK_SIZE), b""):
                    hsh.update(chunk)
            checksum = hsh.hexdigest()
        except OSError:
            raise RuntimeError(f"Could not create digest of '{fspath}' ")
        checksums[str(fspath.relative_to(scan.parent))] = checksum
    return checksums


HASH_CHUNK_SIZE = 2**20
"""

UNPATCHED_UPLOAD = """\
import contextlib
import math
import shutil
import traceback
import typing as ty
from pathlib import Path


def upload(
    input_dir: str,
    always_include: ty.Sequence[str] = (),
    require_manifest: bool = True,
    methods: ty.Sequence[ty.Any] = (),
    num_files_per_batch: int = 0,
    check_checksums: bool = True,
    raise_errors: bool = False,
    xnat_repo: ty.Any = None,
) -> list[str]:
    errors = []
    connection_cm = contextlib.nullcontext()
    with connection_cm:
        sessions = [LocalSessionListing(Path(input_dir))]
        framesets = {}
        for session_listing in sessions:
            try:

                if session_listing.all_uploaded(xnat_repo.connection):
                    logger.info(
                        "Skipping upload of '%s' as all the resources already exist on XNAT",
                        session_listing.name,
                    )
                    continue  # skip as session already exists

                session = ImagingSession.load(
                    session_listing.cache_path,
                    require_manifest=require_manifest,
                    check_checksums=check_checksums,
                )
                xproject = xnat_repo.connection.projects[session.project_id]
                frameset = None
                xsession = get_xnat_session(session, xproject)

                for resource in sorted(
                    session.select_resources(
                        frameset, always_include=always_include
                    )
                ):
                    xresource = get_xnat_resource(resource, xsession)
                    if xresource is None:
                        logger.info(
                            "Skipping '%s' resource as it is already uploaded",
                            resource.path,
                        )
                        continue  # skipping as resource already exists
                    else:
                        logger.debug(
                            "Uploading '%s' resource to '%s'",
                            resource.path,
                            xresource,
                        )
                    if isinstance(resource.fileset, File):
                        for fspath in resource.fileset.fspaths:
                            logger.debug(
                                "Uploading '%s' to '%s' in %s",
                                fspath,
                                fspath.name,
                                xresource,
                            )
                            xresource.upload(str(fspath), fspath.name)
                    else:
                        # Upload the contents of the resource to XNAT
                        upload_method = UploadMethod.select_method(
                            methods, type(resource.fileset)
                        )
                        # Get the directory containing the files to upload
                        # and create a temporary upload directory alongside it
                        # to hardlink files to upload in each batch into
                        dir_to_upload = resource.fileset.parent
                        upload_dir = dir_to_upload.parent / (
                            "." + dir_to_upload.name + "-upload"
                        )
                        # Split the files to upload into batches and hardlink them into
                        # separate directories so we can use upload_dir
                        files_to_upload = list(resource.fileset.fspaths)
                        num_files = len(files_to_upload)
                        batch_size = (
                            num_files_per_batch
                            if num_files_per_batch > 0
                            else num_files
                        )
                        num_batches = math.ceil(num_files / batch_size)
                        logger.debug(
                            "Uploading %s files to '%s' in %s in %s batches of %s files using '%s' method",
                            num_files,
                            resource.path,
                            xresource,
                            num_batches,
                            batch_size,
                            upload_method,
                        )
                        for i in range(num_batches):
                            # Create a temporary directory to upload the batch from
                            if upload_dir.exists():
                                shutil.rmtree(upload_dir)
                            upload_dir.mkdir()
                            for fspath in files_to_upload[
                                i * batch_size : (i + 1) * batch_size
                            ]:
                                dest = upload_dir / fspath.relative_to(dir_to_upload)
                                dest.hardlink_to(fspath)
                            logger.debug(
                                "Uploading batch %s of %s of '%s' to %s with '%s' method",
                                i,
                                num_batches,
                                upload_dir,
                                xresource,
                                upload_method,
                            )
                            xresource.upload_dir(upload_dir, method=upload_method)
                            shutil.rmtree(upload_dir)
                    if check_checksums:
                        logger.debug("retrieving checksums for %s", xresource)
                        remote_checksums = get_xnat_checksums(xresource)
                        if any(remote_checksums.values()):
                            logger.debug("calculating checksums for %s", xresource)
                            calc_checksums = calculate_checksums(resource.fileset)
                            if remote_checksums != calc_checksums:
                                extra_keys = set(remote_checksums) - set(calc_checksums)
                                missing_keys = set(calc_checksums) - set(
                                    remote_checksums
                                )
                                intersect_keys = set(calc_checksums) & set(
                                    remote_checksums
                                )
                                mismatching = [
                                    k
                                    for k, v in intersect_keys
                                    if v != remote_checksums[k]
                                ]
                                raise RuntimeError(
                                    "Checksums do not match after upload of "
                                    f"'{resource.path}' resource.\\n"
                                    f"Extra keys were {extra_keys}\\n"
                                    f"Missing keys were {missing_keys}\\n"
                                    f"Mismatching files were {mismatching}\\n"
                                    f"Remote checksums were {remote_checksums}\\n"
                                    f"Calculated checksums were {calc_checksums}\\n"
                                )
                        else:
                            logger.debug(
                                "Remote checksums were not calculted for %s "
                                "(requires `enableChecksums` to be set site-wide), "
                                "assuming upload was successful",
                                xresource,
                            )
                    else:
                        logger.debug(
                            "Not checking checksums for '%s' resource as checksum "
                            "checking is disabled",
                            resource.path,
                        )

                    logger.info(f"Uploaded '{resource.path}' in '{session.name}'")
                logger.info(f"Successfully uploaded all files in '{session.name}'")
                # Extract DICOM metadata
                logger.info("Extracting metadata from DICOMs on XNAT..")
                try:
                    xnat_repo.connection.put(
                        f"/data/experiments/{xsession.id}?pullDataFromHeaders=true"
                    )
                except XNATResponseError as e:
                    logger.warning(
                        f"Failed to extract metadata from DICOMs in '{session.name}': {e}"
                    )
            except Exception as e:
                if not raise_errors:
                    msg = [
                        f"Skipping upload of '{session_listing.name}' due to error: \\"{e}\\""
                        f"\\n{traceback.format_exc()}\\n\\n"
                    ]
                    logger.error("".join(msg))
                    errors.extend(msg)
                    continue
                else:
                    raise
        return errors
"""


def startup_patch_script():
    text = TEMPLATE.read_text()
    block = text.split("python3 - <<'PY'\n", 1)[1].split("\n              PY\n", 1)[0]
    return textwrap.dedent(block)


class FakeXNATResponseError(Exception):
    pass


class FakeFileSet:
    def __init__(self, fspaths, parent):
        self.fspaths = list(fspaths)
        self.parent = parent


class FakeFile(FakeFileSet):
    pass


class FakeResource:
    def __init__(self, name, fileset, checksums, scan=None, metadata=None):
        self.name = name
        self.fileset = fileset
        self.checksums = checksums
        self.scan = scan
        self.metadata = metadata or {}

    @property
    def path(self):
        return self.name if self.scan is None else f"{self.scan.path}:{self.name}"

    def __lt__(self, other):
        return self.path < other.path


class FakeXnatResource:
    def __init__(self, xnat_session, uri, label, initial_files=None):
        self.xnat_session = xnat_session
        self.uri = uri
        self.id = uri
        self.label = label
        self.stored = dict(initial_files or {})
        self.uploads = []

    def upload(self, path, remotepath, overwrite=False):
        data = Path(path).read_bytes()
        if not overwrite and remotepath in self.stored:
            raise RuntimeError(f"refusing overwrite of {remotepath}")
        self.stored[remotepath] = data
        self.uploads.append(("upload", overwrite, {remotepath: data}))

    def upload_dir(self, directory, method=None, overwrite=False):
        batch = {}
        root = Path(directory)
        for p in sorted(root.rglob("*")):
            if p.is_file():
                rel = str(p.relative_to(root))
                data = p.read_bytes()
                if not overwrite and rel in self.stored:
                    raise RuntimeError(f"refusing overwrite of {rel}")
                self.stored[rel] = data
                batch[rel] = data
        self.uploads.append((method, overwrite, batch))


class FakeScan:
    def __init__(self, id, type, parent):
        self.id = id
        self.type = type
        self.parent = parent
        self.uri = f"{parent.uri}/scans/{id}"
        self.resources = {}
        parent.scans[id] = self

    @property
    def files(self):
        return [name for res in self.resources.values() for name in res.stored]

    def create_resource(self, name):
        res = FakeXnatResource(self.parent.xnat_session, f"{self.uri}/resources/{name}", name)
        self.resources[name] = res
        self.parent.xnat_session.register_resource(res)
        return res


class FakeExperiment:
    def __init__(self, xnat_session, exp_id, label):
        self.xnat_session = xnat_session
        self.id = exp_id
        self.label = label
        self.uri = f"/data/experiments/{exp_id}"
        self.scans = {}
        self.resources = {}

    def clearcache(self):
        pass


class FakeXnatConnection:
    def __init__(self, enable_checksums=False, list_failures=None):
        self.enable_checksums = enable_checksums
        self.list_failures = list(list_failures or [])
        self.resources_by_uri = {}
        self.requests = []
        self.classes = SimpleNamespace(
            MrSessionData=FakeExperiment,
            PetSessionData=type("PetSessionData", (), {}),
            CtSessionData=type("CtSessionData", (), {}),
            MrScanData=FakeScan,
            ScScanData=FakeScan,
            PetScanData=FakeScan,
            CtScanData=FakeScan,
            OtherDicomScanData=FakeScan,
        )
        self.projects = {}

    def register_resource(self, res):
        self.resources_by_uri[res.uri] = res

    def get(self, uri):
        self.requests.append(("GET", uri))
        if uri.endswith("/files"):
            if self.list_failures:
                failure = self.list_failures.pop(0)
                if isinstance(failure, Exception):
                    raise failure
                if isinstance(failure, int) and failure != 200:
                    return SimpleNamespace(status_code=failure, json=lambda: {})
            res = self.resources_by_uri[uri[: -len("/files")]]
            rows = []
            for rel, data in res.stored.items():
                digest = hashlib.md5(data).hexdigest() if self.enable_checksums else ""
                rows.append(
                    {
                        "Name": Path(rel).name,
                        "URI": f"{res.uri}/files/{urllib.parse.quote(rel)}",
                        "Size": str(len(data)),
                        "digest": digest,
                    }
                )
            return SimpleNamespace(
                status_code=200,
                json=lambda rows=rows: {"ResultSet": {"Result": rows}},
            )
        raise AssertionError(f"unexpected GET {uri}")

    def put(self, uri):
        self.requests.append(("PUT", uri))
        if "/resources/" in uri and "?" not in uri:
            exp_uri, name = uri.split("/resources/", 1)
            for proj in self.projects.values():
                for exp in proj.experiments.values():
                    if exp.uri == exp_uri:
                        res = FakeXnatResource(self, uri, name)
                        exp.resources[name] = res
                        self.register_resource(res)
                        return

    def post(self, uri):
        self.requests.append(("POST", uri))

    def create_object(self, uri):
        return self.resources_by_uri[uri]


class AppendToExistingResourceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.pkg_root = Path(cls._tmp.name) / "dist-packages"
        files = {
            "xnat_ingest/helpers/remotes.py": UNPATCHED_REMOTES,
            "xnat_ingest/api/upload_.py": UNPATCHED_UPLOAD,
            "xnat_ingest/model/resource.py": UNPATCHED_RESOURCE,
            "fileformats/core/fileset.py": UNPATCHED_FILESET,
            "xnat/mixin.py": UNPATCHED_MIXIN,
            "xnat/__init__.py": UNPATCHED_XNAT_INIT,
        }
        for rel, content in files.items():
            path = cls.pkg_root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)

        script = startup_patch_script().replace(
            "/usr/local/lib/python3.12/dist-packages/",
            f"{cls.pkg_root}/",
        )
        # First pass: apply all patches cleanly to pristine source.
        out1 = io.StringIO()
        with contextlib.redirect_stdout(out1):
            exec(compile(script, str(TEMPLATE), "exec"), {})
        cls.patch_output_first = out1.getvalue()
        snapshot1 = {rel: (cls.pkg_root / rel).read_text() for rel in files}

        # Second pass: verify idempotency.
        out2 = io.StringIO()
        with contextlib.redirect_stdout(out2):
            exec(compile(script, str(TEMPLATE), "exec"), {})
        cls.patch_output_second = out2.getvalue()
        snapshot2 = {rel: (cls.pkg_root / rel).read_text() for rel in files}
        if snapshot1 != snapshot2:
            raise AssertionError("Startup patch block is not idempotent")

        cls.remotes_source = snapshot1["xnat_ingest/helpers/remotes.py"]
        cls.upload_source = snapshot1["xnat_ingest/api/upload_.py"]

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def build_patched_env(self, resources, xsession, connection):
        logger = logging.getLogger("test-ingest-append")
        logger.handlers = [logging.NullHandler()]
        logger.propagate = False

        remotes_ns = {
            "FileSet": FakeFileSet,
            "ImagingResource": FakeResource,
            "logger": logger,
        }
        exec(compile(self.remotes_source, "remotes.py", "exec"), remotes_ns)

        fake_session = SimpleNamespace(
            name="P.S.V",
            project_id="P",
            select_resources=lambda _frameset, always_include=(): resources,
        )

        class FakeImagingSession:
            @staticmethod
            def load(_cache_path, require_manifest=True, check_checksums=True):
                return fake_session

        class FakeListing:
            def __init__(self, cache_path):
                self.cache_path = cache_path
                self.name = "P.S.V"

            def all_uploaded(self, _conn):
                return True  # Must be ignored by label-only session skip disable patch

        upload_ns = {
            "File": FakeFile,
            "ImagingSession": FakeImagingSession,
            "LocalSessionListing": FakeListing,
            "UploadMethod": SimpleNamespace(select_method=lambda _m, _t: "per_file"),
            "XNATResponseError": FakeXNATResponseError,
            "calculate_checksums": remotes_ns["calculate_checksums"],
            "get_xnat_checksums": remotes_ns["get_xnat_checksums"],
            "get_xnat_resource": remotes_ns["get_xnat_resource"],
            "get_xnat_session": lambda _s, _p: xsession,
            "logger": logger,
        }
        exec(compile(self.upload_source, "upload_.py", "exec"), upload_ns)
        return remotes_ns, upload_ns

    def make_staged_resource(
        self,
        tmp_dir,
        files,
        *,
        name="FILES",
        scan_id="1",
        scan_type="Raw",
        with_manifest=True,
        as_file=False,
    ):
        root = Path(tmp_dir) / ("session_res" if scan_id is None else f"{scan_id}.{scan_type}") / name
        root.mkdir(parents=True, exist_ok=True)
        fspaths = []
        checksums = {} if with_manifest else None
        for rel, data in files.items():
            path = root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            fspaths.append(path)
            if with_manifest:
                checksums[rel] = hashlib.md5(data).hexdigest()
        fileset = FakeFile(fspaths, root) if as_file else FakeFileSet(fspaths, root)
        scan = None
        if scan_id is not None:
            scan = SimpleNamespace(
                id=scan_id,
                type=scan_type,
                path=f"P.S.V:{scan_id}.{scan_type}",
                session=SimpleNamespace(path="P.S.V"),
            )
        return FakeResource(name=name, fileset=fileset, checksums=checksums, scan=scan)

    def make_xnat(self, existing_scan_files=None, existing_session_files=None, **conn_kwargs):
        conn = FakeXnatConnection(**conn_kwargs)
        exp = FakeExperiment(conn, "XNAT_E1", "S_V")
        conn.projects["P"] = SimpleNamespace(experiments={"S_V": exp})
        if existing_scan_files is not None:
            for (scan_id, res_name), files in existing_scan_files.items():
                scan = exp.scans.get(scan_id) or FakeScan(scan_id, "Raw", exp)
                res = FakeXnatResource(
                    conn, f"{scan.uri}/resources/{res_name}", res_name, files
                )
                scan.resources[res_name] = res
                conn.register_resource(res)
        if existing_session_files is not None:
            for res_name, files in existing_session_files.items():
                res = FakeXnatResource(
                    conn, f"{exp.uri}/resources/{res_name}", res_name, files
                )
                exp.resources[res_name] = res
                conn.register_resource(res)
        repo = SimpleNamespace(connection=conn)
        return conn, exp, repo

    def test_startup_patch_block_applies_cleanly_and_is_idempotent(self):
        self.assertIn("applied existing-resource checksum diff fix", self.patch_output_first)
        self.assertIn("applied existing-resource unchanged-file filter fix", self.patch_output_first)
        self.assertIn("applied extra-file checksum check fix", self.patch_output_first)
        self.assertIn("applied session-resource resume fix", self.patch_output_first)
        self.assertNotIn("applied ", self.patch_output_second)
        self.assertIn("already present", self.patch_output_second)

    def test_extra_files_in_xnat_are_ignored_and_missing_file_uploaded(self):
        with tempfile.TemporaryDirectory() as tmp:
            resource = self.make_staged_resource(tmp, {"c.dat": b"new-c"})
            conn, exp, repo = self.make_xnat(
                existing_scan_files={("1", "FILES"): {"a.dat": b"old-a", "b.dat": b"old-b"}}
            )
            _, upload_ns = self.build_patched_env([resource], exp, conn)
            errors = upload_ns["upload"](tmp, xnat_repo=repo, raise_errors=True)
            self.assertEqual(errors, [])
            xres = exp.scans["1"].resources["FILES"]
            self.assertEqual(xres.uploads, [("per_file", True, {"c.dat": b"new-c"})])
            self.assertEqual(
                xres.stored,
                {"a.dat": b"old-a", "b.dat": b"old-b", "c.dat": b"new-c"},
            )

    def test_no_manifest_does_not_raise_type_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            # Appending without a manifest
            resource = self.make_staged_resource(
                tmp, {"a.dat": b"SAME", "c.dat": b"added"}, with_manifest=False
            )
            conn, exp, repo = self.make_xnat(
                existing_scan_files={("1", "FILES"): {"a.dat": b"xnat", "extra.dat": b"keep"}}
            )
            _, upload_ns = self.build_patched_env([resource], exp, conn)
            upload_ns["upload"](tmp, xnat_repo=repo, require_manifest=False, raise_errors=True)
            xres = exp.scans["1"].resources["FILES"]
            self.assertEqual(xres.uploads, [("per_file", True, {"c.dat": b"added"})])
            # Same-size a.dat in XNAT was NOT overwritten; extra.dat untouched.
            self.assertEqual(xres.stored["a.dat"], b"xnat")
            self.assertEqual(xres.stored["extra.dat"], b"keep")
            self.assertEqual(xres.stored["c.dat"], b"added")

    def test_no_manifest_all_matching_skips_resource(self):
        with tempfile.TemporaryDirectory() as tmp:
            resource = self.make_staged_resource(tmp, {"a.dat": b"1234"}, with_manifest=False)
            conn, exp, repo = self.make_xnat(
                existing_scan_files={("1", "FILES"): {"a.dat": b"xxxx", "extra.dat": b"keep"}}
            )
            _, upload_ns = self.build_patched_env([resource], exp, conn)
            upload_ns["upload"](tmp, xnat_repo=repo, require_manifest=False, raise_errors=True)
            xres = exp.scans["1"].resources["FILES"]
            self.assertEqual(xres.uploads, [])
            self.assertEqual(xres.stored["a.dat"], b"xxxx")

    def test_truncated_file_overwritten_while_same_size_file_never_reuploaded(self):
        with tempfile.TemporaryDirectory() as tmp:
            resource = self.make_staged_resource(
                tmp,
                {
                    "same.dat": b"NEW-BYTES",  # 9 bytes, same size as XNAT's "OLD-BYTES"
                    "trunc.dat": b"complete-file-content",
                    "missing.dat": b"brand-new",
                },
            )
            conn, exp, repo = self.make_xnat(
                existing_scan_files={
                    ("1", "FILES"): {
                        "same.dat": b"OLD-BYTES",
                        "trunc.dat": b"comp",
                        "unrelated.dat": b"stay",
                    }
                }
            )
            _, upload_ns = self.build_patched_env([resource], exp, conn)
            upload_ns["upload"](tmp, xnat_repo=repo, raise_errors=True)
            xres = exp.scans["1"].resources["FILES"]
            self.assertEqual(
                xres.uploads,
                [
                    (
                        "per_file",
                        True,
                        {
                            "missing.dat": b"brand-new",
                            "trunc.dat": b"complete-file-content",
                        },
                    )
                ],
            )
            # Same-size file kept XNAT's original bytes so archive step can hold it for review.
            self.assertEqual(xres.stored["same.dat"], b"OLD-BYTES")
            self.assertEqual(xres.stored["trunc.dat"], b"complete-file-content")
            self.assertEqual(xres.stored["missing.dat"], b"brand-new")
            self.assertEqual(xres.stored["unrelated.dat"], b"stay")

    def test_names_with_spaces_percent_and_subfolders(self):
        with tempfile.TemporaryDirectory() as tmp:
            same = "sub dir/file with space%1.dat"
            trunc = "sub dir/nested/part 2%.dat"
            added = "other folder/new file.dat"
            extra = "sub dir/earlier batch%.dat"
            resource = self.make_staged_resource(
                tmp,
                {
                    same: b"ABCD",
                    trunc: b"full-payload",
                    added: b"fresh",
                },
            )
            conn, exp, repo = self.make_xnat(
                existing_scan_files={
                    ("1", "FILES"): {
                        same: b"WXYZ",
                        trunc: b"full",
                        extra: b"keep",
                    }
                }
            )
            _, upload_ns = self.build_patched_env([resource], exp, conn)
            upload_ns["upload"](tmp, xnat_repo=repo, raise_errors=True)
            xres = exp.scans["1"].resources["FILES"]
            self.assertEqual(
                xres.uploads,
                [("per_file", True, {added: b"fresh", trunc: b"full-payload"})],
            )
            self.assertEqual(xres.stored[same], b"WXYZ")
            self.assertEqual(xres.stored[extra], b"keep")

    def test_batching_uses_reduced_file_list(self):
        with tempfile.TemporaryDirectory() as tmp:
            resource = self.make_staged_resource(
                tmp,
                {
                    "keep1.dat": b"1111",
                    "keep2.dat": b"2222",
                    "new1.dat": b"a",
                    "new2.dat": b"bb",
                    "trunc.dat": b"ccc",
                },
            )
            conn, exp, repo = self.make_xnat(
                existing_scan_files={
                    ("1", "FILES"): {
                        "keep1.dat": b"xxxx",
                        "keep2.dat": b"yyyy",
                        "trunc.dat": b"c",
                    }
                }
            )
            _, upload_ns = self.build_patched_env([resource], exp, conn)
            upload_ns["upload"](tmp, xnat_repo=repo, num_files_per_batch=2, raise_errors=True)
            xres = exp.scans["1"].resources["FILES"]
            self.assertEqual(len(xres.uploads), 2)
            self.assertEqual([len(batch) for _, _, batch in xres.uploads], [2, 1])
            uploaded_keys = {k for _, _, batch in xres.uploads for k in batch}
            self.assertEqual(uploaded_keys, {"new1.dat", "new2.dat", "trunc.dat"})
            self.assertEqual(xres.stored["keep1.dat"], b"xxxx")
            self.assertEqual(xres.stored["keep2.dat"], b"yyyy")

    def test_listing_errors_raise_and_never_upload(self):
        for failure in (
            [500],
            [200, 500],  # get_xnat_checksums succeeds, get_xnat_file_sizes fails
            [ConnectionError("xnat unreachable")],
            [200, TimeoutError("timed out")],
        ):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as tmp:
                resource = self.make_staged_resource(tmp, {"a.dat": b"new"})
                conn, exp, repo = self.make_xnat(
                    existing_scan_files={("1", "FILES"): {"a.dat": b"old"}},
                    list_failures=failure,
                )
                _, upload_ns = self.build_patched_env([resource], exp, conn)
                with self.assertRaises((RuntimeError, ConnectionError, TimeoutError)):
                    upload_ns["upload"](tmp, xnat_repo=repo, raise_errors=True)
                xres = exp.scans["1"].resources["FILES"]
                self.assertEqual(xres.uploads, [])
                self.assertEqual(xres.stored["a.dat"], b"old")

    def test_new_resource_uploads_whole_without_listing_first(self):
        with tempfile.TemporaryDirectory() as tmp:
            resource = self.make_staged_resource(
                tmp, {"a.dat": b"alpha", "sub/b.dat": b"beta"}
            )
            conn, exp, repo = self.make_xnat(existing_scan_files={})
            _, upload_ns = self.build_patched_env([resource], exp, conn)
            upload_ns["upload"](tmp, xnat_repo=repo, check_checksums=False, raise_errors=True)
            xres = exp.scans["1"].resources["FILES"]
            self.assertEqual(
                xres.uploads,
                [("per_file", True, {"a.dat": b"alpha", "sub/b.dat": b"beta"})],
            )
            # No GET /files calls when creating a brand-new resource with check_checksums=False.
            self.assertEqual([r for r in conn.requests if r[0] == "GET"], [])

    def test_check_checksums_allows_extra_files_in_xnat_and_catches_real_mismatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            resource = self.make_staged_resource(
                tmp, {"same.dat": b"identical", "c.dat": b"new-c"}
            )
            conn, exp, repo = self.make_xnat(
                existing_scan_files={
                    ("1", "FILES"): {"same.dat": b"identical", "extra.dat": b"older"}
                },
                enable_checksums=True,
            )
            _, upload_ns = self.build_patched_env([resource], exp, conn)
            upload_ns["upload"](tmp, xnat_repo=repo, check_checksums=True, raise_errors=True)
            xres = exp.scans["1"].resources["FILES"]
            self.assertEqual(xres.uploads, [("per_file", True, {"c.dat": b"new-c"})])

        # Real digest mismatch on a staged file still fails check_checksums cleanly
        # (and does not crash with ValueError from unpacking intersect_keys).
        with tempfile.TemporaryDirectory() as tmp:
            resource = self.make_staged_resource(
                tmp, {"same.dat": b"NEW-BYTES", "c.dat": b"new-c"}
            )
            conn, exp, repo = self.make_xnat(
                existing_scan_files={
                    ("1", "FILES"): {"same.dat": b"OLD-BYTES", "extra.dat": b"older"}
                },
                enable_checksums=True,
            )
            _, upload_ns = self.build_patched_env([resource], exp, conn)
            with self.assertRaisesRegex(RuntimeError, "Mismatching files were \\['same.dat'\\]"):
                upload_ns["upload"](tmp, xnat_repo=repo, check_checksums=True, raise_errors=True)
            # Same-size file was still NOT overwritten before the error.
            self.assertEqual(exp.scans["1"].resources["FILES"].stored["same.dat"], b"OLD-BYTES")

    def test_session_level_resource_appends_without_overwriting_same_size(self):
        with tempfile.TemporaryDirectory() as tmp:
            resource = self.make_staged_resource(
                tmp,
                {"keep.dat": b"NEW4", "added.dat": b"hello"},
                name="SESSION_FILES",
                scan_id=None,
                with_manifest=False,
            )
            conn, exp, repo = self.make_xnat(
                existing_session_files={
                    "SESSION_FILES": {"keep.dat": b"OLD4", "extra.dat": b"stay"}
                }
            )
            _, upload_ns = self.build_patched_env([resource], exp, conn)
            upload_ns["upload"](tmp, xnat_repo=repo, require_manifest=False, raise_errors=True)
            xres = exp.resources["SESSION_FILES"]
            self.assertEqual(xres.uploads, [("per_file", True, {"added.dat": b"hello"})])
            self.assertEqual(xres.stored["keep.dat"], b"OLD4")
            self.assertEqual(xres.stored["extra.dat"], b"stay")
            self.assertEqual(xres.stored["added.dat"], b"hello")

        # Complete session-level resource with extra XNAT files is skipped.
        with tempfile.TemporaryDirectory() as tmp:
            resource = self.make_staged_resource(
                tmp, {"keep.dat": b"NEW4"}, name="SESSION_FILES", scan_id=None
            )
            conn, exp, repo = self.make_xnat(
                existing_session_files={
                    "SESSION_FILES": {"keep.dat": b"OLD4", "extra.dat": b"stay"}
                }
            )
            _, upload_ns = self.build_patched_env([resource], exp, conn)
            upload_ns["upload"](tmp, xnat_repo=repo, raise_errors=True)
            self.assertEqual(exp.resources["SESSION_FILES"].uploads, [])

        # Listing failure on a session-level resource raises and never uploads.
        with tempfile.TemporaryDirectory() as tmp:
            resource = self.make_staged_resource(
                tmp, {"added.dat": b"hello"}, name="SESSION_FILES", scan_id=None
            )
            conn, exp, repo = self.make_xnat(
                existing_session_files={"SESSION_FILES": {"keep.dat": b"OLD4"}},
                list_failures=[200, 500],
            )
            _, upload_ns = self.build_patched_env([resource], exp, conn)
            with self.assertRaises(RuntimeError):
                upload_ns["upload"](tmp, xnat_repo=repo, raise_errors=True)
            self.assertEqual(exp.resources["SESSION_FILES"].uploads, [])

        # New session-level resource uploads whole without listing first.
        with tempfile.TemporaryDirectory() as tmp:
            resource = self.make_staged_resource(
                tmp, {"a.dat": b"one", "sub/b.dat": b"two"}, name="SESSION_FILES", scan_id=None
            )
            conn, exp, repo = self.make_xnat(existing_session_files={})
            _, upload_ns = self.build_patched_env([resource], exp, conn)
            upload_ns["upload"](tmp, xnat_repo=repo, check_checksums=False, raise_errors=True)
            self.assertEqual(
                exp.resources["SESSION_FILES"].uploads,
                [("per_file", True, {"a.dat": b"one", "sub/b.dat": b"two"})],
            )
            self.assertEqual([r for r in conn.requests if r[0] == "GET"], [])

    def test_empty_existing_resource_uploads_all_staged_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            resource = self.make_staged_resource(tmp, {"a.dat": b"alpha"})
            conn, exp, repo = self.make_xnat(existing_scan_files={("1", "FILES"): {}})
            _, upload_ns = self.build_patched_env([resource], exp, conn)
            upload_ns["upload"](tmp, xnat_repo=repo, raise_errors=True)
            xres = exp.scans["1"].resources["FILES"]
            self.assertEqual(xres.uploads, [("per_file", True, {"a.dat": b"alpha"})])

    def test_single_file_resource_resumes_truncated_and_skips_same_size(self):
        with tempfile.TemporaryDirectory() as tmp:
            resource = self.make_staged_resource(
                tmp, {"a.nii": b"same", "b.json": b"full-json"}, as_file=True
            )
            conn, exp, repo = self.make_xnat(
                existing_scan_files={
                    ("1", "FILES"): {"a.nii": b"orig", "b.json": b"full"}
                }
            )
            _, upload_ns = self.build_patched_env([resource], exp, conn)
            upload_ns["upload"](tmp, xnat_repo=repo, raise_errors=True)
            xres = exp.scans["1"].resources["FILES"]
            self.assertEqual(xres.uploads, [("upload", True, {"b.json": b"full-json"})])
            self.assertEqual(xres.stored["a.nii"], b"orig")
            self.assertEqual(xres.stored["b.json"], b"full-json")


if __name__ == "__main__":
    unittest.main()
