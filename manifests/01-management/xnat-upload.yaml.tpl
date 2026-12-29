apiVersion: v1
kind: Namespace
metadata:
  name: xnat-upload
---
apiVersion: v1
kind: Secret
metadata:
  name: xnat-credentials
  namespace: xnat-upload
type: Opaque
stringData:
  server: "{{XNAT_URL}}"
  username: "{{XNAT_USER}}"
  password: "{{XNAT_PASS}}"
---
apiVersion: v1
kind: Secret
metadata:
  name: s3-credentials
  namespace: xnat-upload
type: Opaque
stringData:
  access-key: "{{S3_ADMIN_ACCESS_KEY}}"
  secret-key: "{{S3_ADMIN_SECRET_KEY}}"
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: xnat-ingest-upload
  namespace: xnat-upload
  annotations:
    ais-devstack/ingest-fsmv: "2026-08-06"
    ais-devstack/resource-root-hotfix: "xnat-ingest-manifest-root-v1"
    ais-devstack/non-image-dicom-scan-modality: "xnat-ingest-non-image-other-dicom-v4"
  labels:
    app: xnat-ingest
    component: upload
spec:
  replicas: 1
  # Two pods must never promote and archive the same sessions at once. The
  # token refresh restarts this deployment every 12 hours.
  strategy:
    type: Recreate
    rollingUpdate: null
  selector:
    matchLabels:
      app: xnat-ingest
      component: upload
  template:
    metadata:
      labels:
        app: xnat-ingest
        component: upload
      annotations:
        ais-devstack/ingest-fsmv: "2026-08-06"
        ais-devstack/resource-root-hotfix: "xnat-ingest-manifest-root-v1"
        ais-devstack/non-image-dicom-scan-modality: "xnat-ingest-non-image-other-dicom-v4"
    spec:
      containers:
        - name: upload
          # Default points at our fork on ghcr.io with the AIS_LOG_FORMAT=json
          # patch. Override XNAT_INGEST_IMAGE
          # in config/management.env when upstream merges to switch back to
          # ghcr.io/australian-imaging-service/xnat-ingest:latest.
          image: {{XNAT_INGEST_IMAGE}}
          command: ["/bin/sh", "-c"]
          args:
            - |
              set -eu
              loop_seconds=60
              wait_period="${XNAT_UPLOAD_WAIT_PERIOD:-300}"

              # xnat-ingest v5 creates the top-level temporary upload
              # directory but not parents for nested resource files before
              # hard-linking them. Raw scanner resources commonly contain
              # subdirectories (for example S033-1_physio/*), which otherwise
              # fail after a full S3 download with FileNotFoundError. Apply a
              # guarded, idempotent startup patch until the fix is in the
              # deployed upstream image.
              python3 - <<'PY'
              from pathlib import Path

              def exact_patch(path, old, new, label):
                  source = path.read_text()
                  if new in source:
                      print(f"{label} already present")
                  elif source.count(old) == 1:
                      path.write_text(source.replace(old, new))
                      print(f"applied {label}")
                  else:
                      raise RuntimeError(
                          f"{path} changed; cannot safely apply {label}"
                      )

              upload_path = Path(
                  "/usr/local/lib/python3.12/dist-packages/xnat_ingest/api/upload_.py"
              )
              resource_path = Path(
                  "/usr/local/lib/python3.12/dist-packages/xnat_ingest/model/resource.py"
              )
              fileset_path = Path(
                  "/usr/local/lib/python3.12/dist-packages/fileformats/core/fileset.py"
              )
              exact_patch(
                  resource_path,
                  """        fileset = datatype(fspaths)\n        resource = cls(name=resource_dir.name, fileset=fileset, checksums=checksums)""",
                  """        fileset = datatype(fspaths)\n        # FileSet.parent normally collapses a sole common top-level directory.\n        # Keep the manifest's resource directory as the path/checksum root so\n        # manifest keys and uploaded XNAT paths remain identical.\n        fileset._xnat_ingest_resource_root = resource_dir\n        resource = cls(name=resource_dir.name, fileset=fileset, checksums=checksums)""",
                  "manifest resource-root marker",
              )
              exact_patch(
                  fileset_path,
                  """        return Path(os.path.commonpath([p.parent for p in self.fspaths]))""",
                  """        return getattr(\n            self,\n            \"_xnat_ingest_resource_root\",\n            Path(os.path.commonpath([p.parent for p in self.fspaths])),\n        )""",
                  "manifest resource-root parent fix",
              )
              exact_patch(
                  upload_path,
                  """                                dest = upload_dir / fspath.relative_to(dir_to_upload)\n                                dest.hardlink_to(fspath)""",
                  """                                dest = upload_dir / fspath.relative_to(dir_to_upload)\n                                dest.parent.mkdir(parents=True, exist_ok=True)\n                                dest.hardlink_to(fspath)""",
                  "nested-resource upload parent fix",
              )
              exact_patch(
                  upload_path,
                  """                            xresource.upload_dir(upload_dir, method=upload_method)""",
                  """                            xresource.upload_dir(\n                                upload_dir, method=upload_method, overwrite=True\n                            )""",
                  "partial-resource overwrite fix",
              )
              exact_patch(
                  upload_path,
                  """                    if isinstance(resource.fileset, File):\n                        for fspath in resource.fileset.fspaths:\n                            logger.debug(\n                                "Uploading '%s' to '%s' in %s",\n                                fspath,\n                                fspath.name,\n                                xresource,\n                            )\n                            xresource.upload(str(fspath), fspath.name)\n                    else:\n                        # Upload the contents of the resource to XNAT\n                        upload_method = UploadMethod.select_method(\n                            methods, type(resource.fileset)\n                        )\n                        # Get the directory containing the files to upload\n                        # and create a temporary upload directory alongside it\n                        # to hardlink files to upload in each batch into\n                        dir_to_upload = resource.fileset.parent\n                        upload_dir = dir_to_upload.parent / (\n                            "." + dir_to_upload.name + "-upload"\n                        )\n                        # Split the files to upload into batches and hardlink them into\n                        # separate directories so we can use upload_dir\n                        files_to_upload = list(resource.fileset.fspaths)""",
                  """                    existing_sizes = getattr(\n                        xresource, "_xnat_ingest_remote_sizes", None\n                    )\n                    files_to_upload = list(resource.fileset.fspaths)\n                    if existing_sizes is not None:\n                        files_to_upload = [\n                            fspath\n                            for fspath in files_to_upload\n                            if existing_sizes.get(\n                                str(fspath.relative_to(resource.fileset.parent))\n                            )\n                            != fspath.stat().st_size\n                        ]\n                    if not files_to_upload:\n                        logger.info(\n                            "Skipping '%s' resource as no staged files need uploading",\n                            resource.path,\n                        )\n                        continue\n                    if isinstance(resource.fileset, File):\n                        for fspath in files_to_upload:\n                            logger.debug(\n                                "Uploading '%s' to '%s' in %s",\n                                fspath,\n                                fspath.name,\n                                xresource,\n                            )\n                            xresource.upload(\n                                str(fspath), fspath.name, overwrite=True\n                            )\n                    else:\n                        # Upload the contents of the resource to XNAT\n                        upload_method = UploadMethod.select_method(\n                            methods, type(resource.fileset)\n                        )\n                        # Get the directory containing the files to upload\n                        # and create a temporary upload directory alongside it\n                        # to hardlink files to upload in each batch into\n                        dir_to_upload = resource.fileset.parent\n                        upload_dir = dir_to_upload.parent / (\n                            "." + dir_to_upload.name + "-upload"\n                        )\n                        # Split the files to upload into batches and hardlink them into\n                        # separate directories so we can use upload_dir""",
                  "existing-resource unchanged-file filter fix",
              )
              exact_patch(
                  upload_path,
                  """                            if remote_checksums != calc_checksums:\n                                extra_keys = set(remote_checksums) - set(calc_checksums)\n                                missing_keys = set(calc_checksums) - set(\n                                    remote_checksums\n                                )\n                                intersect_keys = set(calc_checksums) & set(\n                                    remote_checksums\n                                )\n                                mismatching = [\n                                    k\n                                    for k, v in intersect_keys\n                                    if v != remote_checksums[k]\n                                ]\n                                raise RuntimeError(""",
                  """                            missing_keys = set(calc_checksums) - set(\n                                remote_checksums\n                            )\n                            mismatching = [\n                                k\n                                for k, v in calc_checksums.items()\n                                if k in remote_checksums and remote_checksums[k] != v\n                            ]\n                            if missing_keys or mismatching:\n                                extra_keys = set(remote_checksums) - set(calc_checksums)\n                                raise RuntimeError(""",
                  "extra-file checksum check fix",
              )
              exact_patch(
                  upload_path,
                  """                if session_listing.all_uploaded(xnat_repo.connection):""",
                  """                # Resource-label presence alone does not prove a complete upload.\n                if False and session_listing.all_uploaded(xnat_repo.connection):""",
                  "label-only session skip disable",
              )

              mixin_path = Path(
                  "/usr/local/lib/python3.12/dist-packages/xnat/mixin.py"
              )
              exact_patch(
                  mixin_path,
                  """            for file_path in directory.rglob("*"):\n                if os.path.getsize(file_path) == 0:""",
                  """            for file_path in directory.rglob("*"):\n                if not file_path.is_file() or os.path.getsize(file_path) == 0:""",
                  "per-file directory filter fix",
              )

              remotes_path = Path(
                  "/usr/local/lib/python3.12/dist-packages/xnat_ingest/helpers/remotes.py"
              )
              RESOURCE_OLD = '''    resource_name = resource.name

                  if resource.scan is None:'''
              RESOURCE_NEW = '''    resource_name = resource.name
                  metadata = (
                      resource.metadata or {}
                      if resource.scan is not None and resource.name.casefold() == "dicom"
                      else {}
                  )
                  non_image_dicom = (
                      metadata.get("Modality") == "PR"
                      or str(metadata.get("SOPClassUID", "")) in {
                          "1.2.840.10008.5.1.4.1.1.4.2",  # MR Spectroscopy Storage
                          "1.2.840.10008.5.1.4.1.1.66",  # Raw Data Storage
                          "1.2.840.10008.5.1.4.1.1.7.3",  # Multi-frame Grayscale Word SC
                      }
                  )
                  secondary_dicom = non_image_dicom or (
                      str(metadata.get("SOPClassUID", "")) == "1.2.840.10008.5.1.4.1.1.4.3"
                  )
                  if secondary_dicom:
                      resource_name = "secondary"

                  if resource.scan is None:'''
              CLASS_OLD = '''        if modality == "SC":
                          ScanClass = xclasses.ScScanData'''
              CLASS_NEW = '''        if non_image_dicom:
                          ScanClass = xclasses.OtherDicomScanData
                      elif modality == "SC":
                          ScanClass = xclasses.ScScanData'''
              LEGACY_PR = '''        elif modality == "PR":
                          ScanClass = xclasses.OtherDicomScanData
              '''
              LEGACY_NON_IMAGE = '''        elif modality == "PR" or (
                          resource.metadata
                          and str(resource.metadata.get("SOPClassUID", ""))
                          == "1.2.840.10008.5.1.4.1.1.7.3"
                      ):
                          # Presentation States and Multi-frame Grayscale Word Secondary
                          # Capture objects are DICOM, but not MR image scans in XNAT.
                          ScanClass = xclasses.OtherDicomScanData
              '''


              def patch_source(source):
                  """Accept pristine v5, the prior guarded patches, or our complete patch."""
                  previous = RESOURCE_NEW.replace('            "1.2.840.10008.5.1.4.1.1.66",  # Raw Data Storage\n', "").replace(
                      '    secondary_dicom = non_image_dicom or (\n        str(metadata.get("SOPClassUID", "")) == "1.2.840.10008.5.1.4.1.1.4.3"\n    )\n    if secondary_dicom:\n        resource_name = "secondary"\n', '    if non_image_dicom:\n        resource_name = "secondary"\n'
                  )
                  if previous != RESOURCE_NEW and source.count(previous) == 1:
                      source = source.replace(previous, RESOURCE_NEW, 1)
                  if RESOURCE_NEW in source and CLASS_NEW in source:
                      return source
                  if source.count(RESOURCE_OLD) != 1 or source.count(CLASS_OLD) != 1:
                      raise RuntimeError("xnat-ingest classification changed; refusing an unsafe patch")
                  for old in (LEGACY_NON_IMAGE, LEGACY_PR):
                      if old in source:
                          if source.count(old) != 1:
                              raise RuntimeError("ambiguous legacy DICOM scan classifier")
                          source = source.replace(old, "", 1)
                  result = source.replace(RESOURCE_OLD, RESOURCE_NEW, 1).replace(CLASS_OLD, CLASS_NEW, 1)
                  compile(result, "remotes.py", "exec")
                  return result


              remotes_path.write_text(patch_source(remotes_path.read_text()))
              print("non-image DICOM classification and secondary resource patch verified")
              exact_patch(
                  remotes_path,
                  """import tempfile\nimport typing as ty""",
                  """import tempfile\nimport typing as ty\nimport urllib.parse""",
                  "nested-resource URI decode import",
              )
              exact_patch(
                  remotes_path,
                  """        if checksums != resource.checksums:\n            difference = {\n                k: (v, resource.checksums[k])\n                for k, v in checksums.items()\n                if v != resource.checksums[k]\n            }\n            logger.error(\n                "'%s' resource in '%s' already exists on XNAT with "\n                "different checksums. Please delete on XNAT to overwrite:\\n%s",\n                resource_name,\n                resource.scan.path,\n                pprint.pformat(difference),\n            )""",
                  """        local_checksums = resource.checksums or {}\n        if any(checksums.values()) and local_checksums:\n            difference = {\n                k: (checksums.get(k), v)\n                for k, v in local_checksums.items()\n                if checksums.get(k) != v\n            }\n            if difference:\n                logger.error(\n                    "'%s' resource in '%s' already exists on XNAT with "\n                    "different checksums. Please delete on XNAT to overwrite:\\n%s",\n                    resource_name,\n                    resource.scan.path,\n                    pprint.pformat(difference),\n                )""",
                  "existing-resource checksum diff fix",
              )
              exact_patch(
                  remotes_path,
                  """        return None\n    logger.debug(\n        "Creating resource %s in %s",\n        resource_name,\n        resource.scan.path,\n    )""",
                  """        remote_sizes = get_xnat_file_sizes(xresource)\n        local_sizes = calculate_file_sizes(resource.fileset)\n        complete_without_checksums = (\n            bool(checksums)\n            and not any(checksums.values())\n            and bool(local_sizes)\n            and local_sizes.items() <= remote_sizes.items()\n        )\n        if checksums and any(checksums.values()) and local_checksums and local_checksums.items() <= checksums.items() or complete_without_checksums:\n            if complete_without_checksums:\n                logger.info(\n                    "Treating %s in %s as complete from matching paths and sizes "\n                    "because XNAT checksums are disabled",\n                    resource_name,\n                    resource.scan.path,\n                )\n            return None\n        xresource._xnat_ingest_remote_sizes = remote_sizes\n        logger.warning(\n            "Resuming incomplete resource %s in %s",\n            resource_name,\n            resource.scan.path,\n        )\n        return xresource\n    logger.debug(\n        "Creating resource %s in %s",\n        resource_name,\n        resource.scan.path,\n    )""",
                  "partial-resource resume fix",
              )
              exact_patch(
                  remotes_path,
                  """            if checksums != resource.checksums:\n                difference = {\n                    k: (v, resource.checksums[k])\n                    for k, v in checksums.items()\n                    if v != resource.checksums[k]\n                }\n                logger.error(\n                    "'%s' session resource already exists on XNAT. Please delete on XNAT to overwrite:\\n%s",\n                    resource_name,\n                    pprint.pformat(difference),\n                )\n            return None""",
                  """            local_checksums = resource.checksums or {}\n            if any(checksums.values()) and local_checksums:\n                difference = {\n                    k: (checksums.get(k), v)\n                    for k, v in local_checksums.items()\n                    if checksums.get(k) != v\n                }\n                if difference:\n                    logger.error(\n                        "'%s' session resource already exists on XNAT. Please delete on XNAT to overwrite:\\n%s",\n                        resource_name,\n                        pprint.pformat(difference),\n                    )\n            remote_sizes = get_xnat_file_sizes(xresource)\n            local_sizes = calculate_file_sizes(resource.fileset)\n            complete_without_checksums = (\n                bool(checksums)\n                and not any(checksums.values())\n                and bool(local_sizes)\n                and local_sizes.items() <= remote_sizes.items()\n            )\n            if checksums and any(checksums.values()) and local_checksums and local_checksums.items() <= checksums.items() or complete_without_checksums:\n                if complete_without_checksums:\n                    logger.info(\n                        "Treating session resource %s in %s as complete from matching paths and sizes "\n                        "because XNAT checksums are disabled",\n                        resource_name,\n                        xsession.label,\n                    )\n                return None\n            xresource._xnat_ingest_remote_sizes = remote_sizes\n            logger.warning(\n                "Resuming incomplete session resource %s in %s",\n                resource_name,\n                xsession.label,\n            )\n            return xresource""",
                  "session-resource resume fix",
              )
              exact_patch(
                  remotes_path,
                  """    return dict((r["Name"], r["digest"]) for r in result.json()["ResultSet"]["Result"])\n\n\ndef calculate_checksums(scan: FileSet)""",
                  """    return {\n        urllib.parse.unquote(r["URI"].split("/files/", 1)[-1]): r["digest"]\n        for r in result.json()["ResultSet"]["Result"]\n    }\n\n\ndef get_xnat_file_sizes(xresource: ty.Any) -> dict[str, int]:\n    result = xresource.xnat_session.get(xresource.uri + "/files")\n    if result.status_code != 200:\n        raise RuntimeError(\n            f"Could not download file sizes for resource {xresource.id}"\n        )\n    return {\n        urllib.parse.unquote(r["URI"].split("/files/", 1)[-1]): int(r["Size"])\n        for r in result.json()["ResultSet"]["Result"]\n    }\n\n\ndef calculate_file_sizes(scan: FileSet) -> dict[str, int]:\n    return {\n        str(path.relative_to(scan.parent)): path.stat().st_size\n        for path in scan.fspaths\n    }\n\n\ndef calculate_checksums(scan: FileSet)""",
                  "nested-resource completion metadata fix",
              )

              exact_patch(
                  upload_path,
                  """                # Extract DICOM metadata\n                logger.info("Extracting metadata from DICOMs on XNAT..")\n                try:\n                    xnat_repo.connection.put(\n                        f"/data/experiments/{xsession.id}?pullDataFromHeaders=true"\n                    )\n                except XNATResponseError as e:\n                    logger.warning(\n                        f"Failed to extract metadata from DICOMs in '{session.name}': {e}"\n                    )""",
                  """                # Extract DICOM metadata only when this session actually\n                # contains a DICOM resource. Generic scanner raw files can be tens\n                # of GB and must never be handed to XNAT's DICOM header parser.\n                has_dicom_resource = any(\n                    resource.name.casefold() == "dicom"\n                    for resource in session.select_resources(\n                        frameset, always_include=always_include\n                    )\n                )\n                if has_dicom_resource:\n                    logger.info("Extracting metadata from DICOMs on XNAT..")\n                    try:\n                        xnat_repo.connection.put(\n                            f"/data/experiments/{xsession.id}?pullDataFromHeaders=true"\n                        )\n                    except XNATResponseError as e:\n                        logger.warning(\n                            f"Failed to extract metadata from DICOMs in '{session.name}': {e}"\n                        )\n                else:\n                    logger.info(\n                        "Skipping DICOM header extraction for non-DICOM session '%s'",\n                        session.name,\n                    )""",
                  "non-DICOM header extraction guard",
              )

              # Alias-token login renders the XNAT landing page before returning
              # its cookie. Busy sites can exceed xnatpy's fixed ten-second limit
              # even while authenticated REST requests remain responsive.
              exact_patch(
                  Path("/usr/local/lib/python3.12/dist-packages/xnat/__init__.py"),
                  'response = requests_session.get(server.rstrip("/"), timeout=10, auth=(user, password))',
                  'response = requests_session.get(server.rstrip("/"), timeout=60, auth=(user, password))',
                  "alias-token login timeout fix",
              )

              if not all(
                  path.exists()
                  for path in (
                      upload_path,
                      resource_path,
                      fileset_path,
                      mixin_path,
                      remotes_path,
                  )
              ):
                  raise RuntimeError(
                      "required xnat-ingest/xnatpy source path is missing"
                  )
              PY

              promote_incoming_sessions() {
                python3 - <<'PY'
              import json
              import os
              import urllib.error
              import urllib.parse
              import urllib.request

              import boto3

              bucket = os.environ["S3_BUCKET"]
              filer = os.environ.get(
                  "FILER_URL",
                  "http://seaweedfs.seaweedfs.svc.cluster.local:8888",
              ).rstrip("/")
              bucket_path = f"/buckets/{bucket}"

              def s3_client():
                  return boto3.client(
                      "s3",
                      endpoint_url=os.environ["AWS_ENDPOINT_URL"],
                      aws_access_key_id=os.environ["S3_ACCESS_KEY"],
                      aws_secret_access_key=os.environ["S3_SECRET_KEY"],
                      region_name=os.environ.get("AWS_DEFAULT_REGION", "us-east-1"),
                  )

              def list_objects(s3, prefix):
                  objects = []
                  paginator = s3.get_paginator("list_objects_v2")
                  for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
                      objects.extend(
                          obj for obj in page.get("Contents", [])
                          if not obj["Key"].endswith("/")
                      )
                  return objects

              def filer_url(path, query=None):
                  url = filer + urllib.parse.quote(path, safe="/")
                  if query:
                      url += "?" + urllib.parse.urlencode(query)
                  return url

              def filer_move(source, destination):
                  request = urllib.request.Request(
                      filer_url(destination, {"mv.from": source}),
                      data=b"",
                      method="POST",
                  )
                  with urllib.request.urlopen(request, timeout=60) as response:
                      response.read()
                      if response.status != 204:
                          raise RuntimeError(
                              f"filer move returned HTTP {response.status}: "
                              f"{source} -> {destination}"
                          )

              def filer_delete(path):
                  request = urllib.request.Request(
                      filer_url(path, {"recursive": "true"}),
                      method="DELETE",
                  )
                  try:
                      with urllib.request.urlopen(request, timeout=60) as response:
                          response.read()
                  except urllib.error.HTTPError as exc:
                      if exc.code != 404:
                          raise

              def incoming_sessions(s3):
                  sessions = {}
                  for obj in list_objects(s3, "incoming/"):
                      parts = obj["Key"].split("/", 3)
                      if len(parts) != 4:
                          continue
                      _incoming, edge, session, relative = parts
                      sessions.setdefault((edge, session), []).append((obj, relative))
                  return sessions

              def sweep_staged_markers(s3):
                  markers = [
                      {"Key": obj["Key"]}
                      for obj in list_objects(s3, "staged/")
                      if obj["Key"].endswith("/.upload_complete")
                  ]
                  for offset in range(0, len(markers), 1000):
                      s3.delete_objects(
                          Bucket=bucket,
                          Delete={"Objects": markers[offset:offset + 1000]},
                      )
                  if markers:
                      print(f"swept {len(markers)} staged upload-complete markers")

              def merged_resource_manifests(s3, source_prefix, destination_prefix, entries, destination_objects):
                  """Plan complete manifests before moving any bytes from an appended batch.

                  Incoming manifests remain in place until the merge commits, so the same
                  plan can be reconstructed after an interrupted file-by-file rename.
                  """
                  source = {relative: obj for obj, relative in entries if relative != '.upload_complete'}
                  destination = {obj['Key'][len(destination_prefix):]: obj for obj in destination_objects}
                  for relative in source.keys() & destination.keys():
                      if source[relative]['Size'] == 0 and destination[relative]['Size'] > 0:
                          raise ValueError(f'refusing empty replacement of non-empty staged file: {relative}')

                  plans = {}
                  manifest_paths = {path for path in source if path.endswith('/MANIFEST.json')}
                  # An incoming resource without a manifest must not invalidate an existing one.
                  for path in destination:
                      if path.endswith('/MANIFEST.json'):
                          root = path.rsplit('/', 1)[0] + '/'
                          if any(name.startswith(root) for name in source):
                              manifest_paths.add(path)

                  for path in sorted(manifest_paths):
                      root = path.rsplit('/', 1)[0] + '/'
                      manifests = []
                      for objects in (destination, source):
                          if path in objects:
                              response = s3.get_object(Bucket=bucket, Key=objects[path]['Key'])
                              body = response['Body']
                              try:
                                  manifests.append(json.loads(body.read()))
                              finally:
                                  body.close()
                      datatype = manifests[0]['datatype']
                      checksums = {}
                      for manifest in manifests:
                          if manifest['datatype'] != datatype:
                              raise ValueError(f'conflicting manifest datatypes: {path}')
                          checksums.update(manifest['checksums'])
                      actual = {name[len(root):] for name in destination.keys() | source.keys()
                                if name.startswith(root) and name != path}
                      if set(checksums) != actual:
                          raise ValueError(
                              f'manifest coverage mismatch for {path}: '
                              f'unlisted={sorted(actual - set(checksums))}, '
                              f'missing={sorted(set(checksums) - actual)}'
                          )
                      plans[path] = {'datatype': datatype, 'checksums': checksums}
                  return plans

              def main():
                  s3 = s3_client()
                  promoted = merged = 0
                  for (edge, session), entries in sorted(incoming_sessions(s3).items()):
                      markers = [obj for obj, relative in entries if relative == ".upload_complete"]
                      if len(markers) != 1:
                          print(
                              f"promotion wait incoming/{edge}/{session}/: "
                              f"expected one .upload_complete marker, found {len(markers)}"
                          )
                          continue

                      source_prefix = f"incoming/{edge}/{session}/"
                      destination_prefix = f"staged/{session}/"
                      source_path = f"{bucket_path}/{source_prefix.rstrip('/')}"
                      destination_path = f"{bucket_path}/{destination_prefix.rstrip('/')}"
                      destination_objects = list_objects(s3, destination_prefix)

                      if not destination_objects:
                          # Remove any empty historical skeleton before the atomic
                          # directory rename. No object bytes are copied.
                          filer_delete(destination_path)
                          filer_move(source_path, destination_path)
                          promoted += 1
                          print(
                              f"promoted {source_prefix} to {destination_prefix} "
                              f"by filer metadata rename ({len(entries) - 1} objects)"
                          )
                      else:
                          try:
                              manifests = merged_resource_manifests(
                                  s3, source_prefix, destination_prefix, entries,
                                  destination_objects,
                              )
                          except (ValueError, KeyError) as exc:
                              print(f"promotion blocked {source_prefix}: {exc}")
                              continue
                          moved = 0
                          for _obj, relative in entries:
                              if relative == ".upload_complete" or relative in manifests:
                                  continue
                              filer_move(
                                  f"{source_path}/{relative}",
                                  f"{destination_path}/{relative}",
                              )
                              moved += 1
                          # Commit the union only after all resource files land.
                          # Keep incoming manifests until every commit succeeds so
                          # an interrupted merge can rebuild the same union.
                          for relative, manifest in manifests.items():
                              s3.put_object(
                                  Bucket=bucket, Key=destination_prefix + relative,
                                  Body=json.dumps(manifest, indent=2).encode(),
                                  ContentType="application/json",
                              )
                          # The marker is intentionally not merged. Remove the now
                          # marker-only source directory after all data moves succeed.
                          filer_delete(source_path)
                          merged += 1
                          print(
                              f"merged {source_prefix} into {destination_prefix} "
                              f"by filer metadata renames ({moved} objects)"
                          )

                  sweep_staged_markers(s3)
                  print(f"incoming promotion complete: promoted={promoted} merged={merged}")

              main()
              PY
              }

              purge_excluded_staged_resources() {
                python3 - <<'PY'
              import os
              import traceback

              import boto3

              bucket = os.environ["S3_BUCKET"]

              def s3_client():
                  return boto3.client(
                      "s3",
                      endpoint_url=os.environ["AWS_ENDPOINT_URL"],
                      aws_access_key_id=os.environ["S3_ACCESS_KEY"],
                      aws_secret_access_key=os.environ["S3_SECRET_KEY"],
                      region_name=os.environ.get("AWS_DEFAULT_REGION", "us-east-1"),
                  )

              def excluded_staged_key(key):
                  if not key.startswith("staged/") or key.endswith("/"):
                      return False

                  parts = key.split("/")
                  if len(parts) < 5:
                      return False

                  scan_dir = parts[2]
                  resource = parts[3]
                  scan_type = scan_dir.split(".", 1)[1] if "." in scan_dir else scan_dir
                  return resource == "DICOM" and scan_type.lower() == "phoenixzipreport"

              def main():
                  s3 = s3_client()
                  paginator = s3.get_paginator("list_objects_v2")
                  deleted = 0

                  for page in paginator.paginate(Bucket=bucket, Prefix="staged/"):
                      keys = [
                          {"Key": obj["Key"]}
                          for obj in page.get("Contents", [])
                          if excluded_staged_key(obj["Key"])
                      ]
                      for i in range(0, len(keys), 1000):
                          batch = keys[i:i + 1000]
                          if batch:
                              s3.delete_objects(Bucket=bucket, Delete={"Objects": batch})
                              deleted += len(batch)

                  if deleted:
                      print(f"purged {deleted} staged PhoenixZIPReport DICOM objects")
                  else:
                      print("purge skip staged/: no PhoenixZIPReport DICOM objects found")

              try:
                  main()
              except Exception as exc:
                  print(f"purge excluded staged resources failed: {exc}")
                  traceback.print_exc()
                  raise
              PY
              }

              sync_xnat_project_admins() {
                python3 - <<'PY'
              import base64
              import json
              import os
              import ssl
              import sys
              import traceback
              import urllib.error
              import urllib.parse
              import urllib.request

              server = os.environ["XINGEST_HOST"].rstrip("/")
              xnat_user = os.environ["XINGEST_USER"]
              xnat_pass = os.environ["XINGEST_PASS"]
              admin_users = [
                  user.strip()
                  for user in os.environ.get("XNAT_PROJECT_ADMIN_USERS", "").split(",")
                  if user.strip()
              ]
              admin_group = os.environ.get("XNAT_PROJECT_ADMIN_GROUP", "Owners").strip() or "Owners"
              auth = base64.b64encode(f"{xnat_user}:{xnat_pass}".encode()).decode()
              context = ssl._create_unverified_context()
              jsession = None

              def xnat_login():
                  request = urllib.request.Request(
                      f"{server}/data/JSESSION",
                      data=b"",
                      method="POST",
                  )
                  request.add_header("Authorization", f"Basic {auth}")
                  with urllib.request.urlopen(
                      request, timeout=30, context=context
                  ) as response:
                      return response.read().decode().strip()

              def xnat_logout():
                  if not jsession:
                      return
                  request = urllib.request.Request(
                      f"{server}/data/JSESSION",
                      method="DELETE",
                  )
                  request.add_header("Cookie", f"JSESSIONID={jsession}")
                  try:
                      with urllib.request.urlopen(
                          request, timeout=30, context=context
                      ) as response:
                          response.read()
                  except Exception as exc:
                      print(f"project-admin logout failed: {exc}", file=sys.stderr)

              def xnat_request(path, method="GET"):
                  if not jsession:
                      raise RuntimeError("project-admin sync has no XNAT session")
                  data = b"" if method in {"PUT", "POST"} else None
                  request = urllib.request.Request(f"{server}{path}", data=data, method=method)
                  request.add_header("Cookie", f"JSESSIONID={jsession}")
                  request.add_header("Accept", "application/json")
                  if data is not None:
                      request.add_header("Content-Length", "0")
                  with urllib.request.urlopen(request, timeout=30, context=context) as response:
                      body = response.read()
                  if not body:
                      return {}
                  try:
                      return json.loads(body.decode())
                  except json.JSONDecodeError:
                      return {}

              def result_rows(payload):
                  result_set = payload.get("ResultSet", {}) if isinstance(payload, dict) else {}
                  rows = result_set.get("Result", [])
                  return rows if isinstance(rows, list) else []

              def get_projects():
                  payload = xnat_request("/data/projects?format=json")
                  projects = set()
                  for row in result_rows(payload):
                      project_id = row.get("ID") or row.get("id") or row.get("project")
                      if project_id:
                          projects.add(project_id)
                  return sorted(projects)

              def get_project_users(project_id):
                  project = urllib.parse.quote(project_id, safe="")
                  payload = xnat_request(f"/data/projects/{project}/users?format=json")
                  return result_rows(payload)

              def has_admin_access(rows, username):
                  expected_user = username.casefold()
                  expected_group = admin_group.casefold()
                  for row in rows:
                      login = str(row.get("login", "")).casefold()
                      group = str(row.get("displayname", "")).casefold()
                      if login == expected_user and group == expected_group:
                          return True
                  return False

              def add_project_admin(project_id, username):
                  project = urllib.parse.quote(project_id, safe="")
                  group = urllib.parse.quote(admin_group, safe="")
                  user = urllib.parse.quote(username, safe="")
                  xnat_request(
                      f"/data/projects/{project}/users/{group}/{user}?format=json",
                      method="PUT",
                  )

              def main():
                  global jsession
                  if not admin_users:
                      print("project-admin sync skipped: XNAT_PROJECT_ADMIN_USERS is empty")
                      return

                  jsession = xnat_login()
                  try:
                      projects = get_projects()
                      added = 0
                      skipped = 0
                      failures = 0

                      for project_id in projects:
                          try:
                              existing_users = get_project_users(project_id)
                          except Exception as exc:
                              failures += 1
                              print(f"project-admin sync failed to list users for {project_id}: {exc}", file=sys.stderr)
                              continue

                          for username in admin_users:
                              if has_admin_access(existing_users, username):
                                  skipped += 1
                                  continue
                              try:
                                  add_project_admin(project_id, username)
                                  added += 1
                                  print(f"project-admin added {username} to {admin_group} for {project_id}")
                              except urllib.error.HTTPError as exc:
                                  failures += 1
                                  detail = exc.read().decode(errors="replace")[:300]
                                  print(
                                      f"project-admin failed for {project_id}/{username}: HTTP {exc.code} {detail}",
                                      file=sys.stderr,
                                  )
                              except Exception as exc:
                                  failures += 1
                                  print(f"project-admin failed for {project_id}/{username}: {exc}", file=sys.stderr)

                      print(
                          "project-admin sync complete: "
                          f"projects={len(projects)} users={len(admin_users)} added={added} "
                          f"skipped={skipped} failures={failures}"
                      )
                  finally:
                      xnat_logout()
                      jsession = None

              try:
                  main()
              except Exception as exc:
                  print(f"project-admin sync failed: {exc}", file=sys.stderr)
                  traceback.print_exc()
                  sys.exit(1)
              PY
              }

              archive_uploaded_sessions() {
                python3 - "$wait_period" <<'PY'
              import datetime
              import json
              import os
              import sys
              import traceback
              import urllib.error
              import urllib.parse
              import urllib.request

              import boto3
              import xnat

              wait_period = int(sys.argv[1])
              bucket = os.environ["S3_BUCKET"]
              filer = os.environ.get(
                  "FILER_URL",
                  "http://seaweedfs.seaweedfs.svc.cluster.local:8888",
              ).rstrip("/")
              bucket_path = f"/buckets/{bucket}"
              object_store = os.environ.get(
                  "OBJECT_STORE_SESSIONS", "/object-store/sessions"
              )
              # Where XNAT itself sees its archive; mounted here at the same path.
              xnat_archive = "/data/xnat/archive"

              def s3_client():
                  return boto3.client(
                      "s3",
                      endpoint_url=os.environ["AWS_ENDPOINT_URL"],
                      aws_access_key_id=os.environ["S3_ACCESS_KEY"],
                      aws_secret_access_key=os.environ["S3_SECRET_KEY"],
                      region_name=os.environ.get("AWS_DEFAULT_REGION", "us-east-1"),
                  )

              def list_objects(s3, prefix):
                  objects = []
                  paginator = s3.get_paginator("list_objects_v2")
                  for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
                      objects.extend(
                          obj for obj in page.get("Contents", [])
                          if not obj["Key"].endswith("/")
                      )
                  return objects

              def filer_url(path, query=None):
                  url = filer + urllib.parse.quote(path, safe="/")
                  if query:
                      url += "?" + urllib.parse.urlencode(query)
                  return url

              def filer_move(source, destination):
                  request = urllib.request.Request(
                      filer_url(destination, {"mv.from": source}),
                      data=b"",
                      method="POST",
                  )
                  with urllib.request.urlopen(request, timeout=60) as response:
                      response.read()
                      if response.status != 204:
                          raise RuntimeError(
                              f"filer move returned HTTP {response.status}: "
                              f"{source} -> {destination}"
                          )

              def filer_delete(path):
                  request = urllib.request.Request(
                      filer_url(path, {"recursive": "true"}),
                      method="DELETE",
                  )
                  try:
                      with urllib.request.urlopen(request, timeout=60) as response:
                          response.read()
                  except urllib.error.HTTPError as exc:
                      if exc.code != 404:
                          raise

              def session_backup_marker(session_name):
                  parts = session_name.split(".", 2)
                  if len(parts) < 3:
                      return None
                  project, subject, visit = parts
                  label = "_".join((subject, visit.replace(".", "_")))
                  return f"{object_store}/{project}/{label}/.backup_complete"

              def session_ids(session_name):
                  if "." in session_name:
                      parts = session_name.split(".", 2)
                  else:
                      parts = session_name.split("-")[:3]
                  if len(parts) < 3:
                      raise ValueError(f"invalid staged session name {session_name!r}")
                  project, subject, visit = parts[:3]
                  return project, subject, visit, "_".join((subject, visit))

              def expected_staged_file_count(objects, prefix):
                  count = 0
                  for obj in objects:
                      rel_parts = obj["Key"][len(prefix):].split("/")
                      if rel_parts[-1] in {"", "MANIFEST.json"} or rel_parts == ["METADATA.yaml"]:
                          continue
                      count += 1
                  return count

              def xnat_session_matches_staged_files(xsession, objects, prefix):
                  """Match staged files to XNAT files by path and size.

                  Returns (named XNAT resource URI, path in the resource, staged key) for
                  every file, or an empty list if any file is missing or differs.
                  """
                  expected_resources = {}
                  staged_files = []
                  for obj in objects:
                      parts = obj['Key'][len(prefix):].split('/')
                      if parts[-1] == '' or parts == ['METADATA.yaml']:
                          continue
                      # xnat-ingest never uploads a deeper MANIFEST.json, which is data.
                      # Expecting it keeps such a session staged instead of losing it.
                      if parts[-1] == 'MANIFEST.json' and len(parts) == (3 if '.' in parts[0] else 2):
                          continue
                      if len(parts) >= 3 and '.' in parts[0]:
                          scan_id = parts[0].split('.', 1)[0]
                          resource_uri = (
                              f'/data/experiments/{xsession.id}/scans/'
                              f'{urllib.parse.quote(scan_id, safe="")}/resources/'
                              f'{urllib.parse.quote(parts[1], safe="")}'
                          )
                          relative = '/'.join(parts[2:])
                      elif len(parts) >= 2 and '.' not in parts[0]:
                          resource_uri = (
                              f'/data/experiments/{xsession.id}/resources/'
                              f'{urllib.parse.quote(parts[0], safe="")}'
                          )
                          relative = '/'.join(parts[1:])
                      else:
                          return []
                      # Scan folders can share a scan ID but be stored in different
                      # resources, so each folder is matched on its own.
                      target = (resource_uri, obj['Key'][:-len(relative)])
                      expected_resources.setdefault(target, {})[relative] = obj['Size']
                      staged_files.append((target, relative, obj['Key']))

                  def resource_mismatches(resource_uri, expected):
                      response = xsession.xnat_session.get(
                          resource_uri + '/files?format=json', accepted_status=(200, 404),
                      )
                      if response.status_code == 404:
                          return list(expected)
                      rows = response.json().get('ResultSet', {}).get('Result', [])
                      actual = {
                          urllib.parse.unquote(row['URI'].split('/files/', 1)[-1]): int(row['Size'])
                          for row in rows
                      }
                      return [path for path, size in expected.items() if actual.get(path) != size]

                  for target, expected in expected_resources.items():
                      resource_uri = target[0]
                      mismatched = resource_mismatches(resource_uri, expected)
                      # The uploader's classification patch stores non-image and
                      # Enhanced MR Color scan DICOMs in XNAT's "secondary" resource.
                      # Accept that copy only if every path and size matches.
                      parent, _, name = resource_uri.rpartition('/')
                      if mismatched and '/scans/' in parent and name.casefold() == 'dicom':
                          if not resource_mismatches(parent + '/secondary', expected):
                              continue
                      if mismatched:
                          print(f'archive skip {prefix}: missing or size-mismatched XNAT files '
                                f'in {resource_uri}: {mismatched[:3]}')
                          return []
                  return [
                      (target[0], relative, key) for target, relative, key in staged_files
                  ]

              def stored_file_paths(xnat_session, resource_uri):
                  """Map each path in an XNAT resource to its file in the archive.

                  A resource that is absent or empty holds no files.
                  """
                  def rows(query):
                      response = xnat_session.get(
                          f'{resource_uri}/files?format=json{query}', accepted_status=(200, 404)
                      )
                      if response.status_code == 404:
                          return []
                      return response.json()['ResultSet']['Result']

                  names = {
                      urllib.parse.unquote(row['URI'].split('/files/', 1)[-1]) for row in rows('')
                  }
                  if not names:
                      return {}
                  paths = {row['absolutePath'] for row in rows('&locator=absolutePath')}
                  # XNAT does not say which path belongs to which name. Accept a resource
                  # directory only if it explains both listings completely.
                  name = min(names)
                  for path in paths:
                      root = path[:-len(name)]
                      if path.endswith('/' + name) and paths == {root + other for other in names}:
                          break
                  else:
                      raise RuntimeError(f'archive paths of {resource_uri} do not match its files')
                  if not root.startswith(xnat_archive + '/') or '..' in root.split('/'):
                      raise RuntimeError(f'{resource_uri} is outside {xnat_archive}: {root}')
                  return {name: root + name for name in names}

              def same_content(s3, key, path):
                  body = s3.get_object(Bucket=bucket, Key=key)['Body']
                  try:
                      with open(path, 'rb') as stored:
                          while chunk := body.read(1 << 20):
                              if stored.read(len(chunk)) != chunk:
                                  return False
                          return not stored.read(1)
                  finally:
                      body.close()

              def content_differences(xnat_session, s3, staged_files):
                  """List the staged files whose bytes differ from XNAT.

                  Each entry names one staged file and every XNAT path it may belong
                  to. Scan folders sharing a scan ID are compared independently.
                  """
                  folders = {}
                  for resource_uri, relative, key in staged_files:
                      folder = key[:-len(relative)]
                      folders.setdefault((resource_uri, folder), {})[relative] = key

                  differences = []
                  for (resource_uri, _folder), files in folders.items():
                      # The uploader stores some scan DICOMs as "secondary". One resource
                      # must hold the complete folder; it does not matter which.
                      candidates = [resource_uri]
                      parent, _, name = resource_uri.rpartition('/')
                      if '/scans/' in parent and name.casefold() == 'dicom':
                          candidates.append(parent + '/secondary')
                      stored = {}
                      different = set()
                      compared = False
                      for candidate in candidates:
                          paths = stored[candidate] = stored_file_paths(xnat_session, candidate)
                          if not files.keys() <= paths.keys():
                              continue
                          compared = True
                          changed = {
                              relative for relative, key in files.items()
                              if not same_content(s3, key, paths[relative])
                          }
                          if not changed:
                              break
                          different |= changed
                      else:
                          if not compared:
                              raise RuntimeError(f'files of {resource_uri} are no longer in XNAT')
                          for relative in sorted(different):
                              differences.append({
                                  'xnat': [
                                      f'{uri}/files/{urllib.parse.quote(relative)}'
                                      for uri in candidates if relative in stored[uri]
                                  ],
                                  'staged': files[relative],
                              })
                  return differences

              def staged_session_uploaded_with_files(connection, session_name, objects, prefix):
                  project, _subject, _visit, xnat_session_id = session_ids(session_name)
                  try:
                      xproject = connection.projects[project]
                  except KeyError:
                      print(f"archive skip staged/{session_name}/: project {project!r} does not exist on XNAT")
                      return []
                  try:
                      xsession = xproject.experiments[xnat_session_id]
                  except KeyError:
                      print(f"archive skip staged/{session_name}/: session {xnat_session_id!r} does not exist on XNAT")
                      return []

                  return xnat_session_matches_staged_files(xsession, objects, prefix)

              def main():
                  now = datetime.datetime.now(datetime.timezone.utc)
                  stamp = now.strftime("%Y%m%dT%H%M%SZ")
                  s3 = s3_client()

                  paginator = s3.get_paginator("list_objects_v2")
                  session_prefixes = []
                  for page in paginator.paginate(Bucket=bucket, Prefix="staged/", Delimiter="/"):
                      session_prefixes.extend(p["Prefix"] for p in page.get("CommonPrefixes", []))

                  if not session_prefixes:
                      print("archive skip staged/: no staged session prefixes found")
                      return

                  with xnat.connect(
                      os.environ["XINGEST_HOST"],
                      user=os.environ["XINGEST_USER"],
                      password=os.environ["XINGEST_PASS"],
                      verify=False,
                  ) as connection:
                      for prefix in session_prefixes:
                          objects = list_objects(s3, prefix)
                          if not objects:
                              continue
                          latest = max(obj["LastModified"] for obj in objects)
                          age = (now - latest).total_seconds()
                          if age < wait_period:
                              print(f"archive skip {prefix}: newest object age {age:.0f}s < {wait_period}s")
                              continue

                          session_name = prefix.removeprefix("staged/").rstrip("/")
                          if not expected_staged_file_count(objects, prefix):
                              print(f"archive skip {prefix}: no staged resource files found")
                              continue

                          try:
                              staged_files = staged_session_uploaded_with_files(
                                  connection,
                                  session_name,
                                  objects,
                                  prefix,
                              )
                              # XNAT stores no checksums, so xnat-ingest skips a
                              # resource whose paths and sizes match. Compare the
                              # bytes before the staged copy becomes disposable.
                              differences = content_differences(
                                  connection, s3, staged_files
                              )
                          except Exception as exc:
                              print(f"archive skip {prefix}: XNAT uploaded check failed: {exc}")
                              continue

                          if not staged_files:
                              continue

                          source_path = f"{bucket_path}/{prefix.rstrip('/')}"
                          if differences:
                              # Never overwrite XNAT here: its copy may have been
                              # changed on purpose. Nothing expires conflicts/. Write
                              # the report first, so that a held session always has
                              # one. A report without a session is harmless.
                              held = f"conflicts/{stamp}/{session_name}"
                              try:
                                  s3.put_object(
                                      Bucket=bucket,
                                      Key=f"{held}.differences.json",
                                      Body=json.dumps(differences, indent=2).encode(),
                                      ContentType="application/json",
                                  )
                                  filer_move(source_path, f"{bucket_path}/{held}")
                                  print(
                                      f"content conflict {prefix}: {len(differences)} files "
                                      f"differ from XNAT at the same size; XNAT unchanged, "
                                      f"session held in {held}/: {differences[:3]}"
                                  )
                              except Exception as exc:
                                  print(f"content conflict {prefix}: could not hold it, will retry: {exc}")
                              continue

                          marker = session_backup_marker(session_name)
                          if (
                              marker
                              and os.path.exists(marker)
                              and os.path.getmtime(marker) >= latest.timestamp()
                          ):
                              filer_delete(source_path)
                              print(
                                  f"discarded redundant {prefix}: GCS backup marker "
                                  "is newer than the staged data"
                              )
                              continue

                          dest_prefix = f"uploaded/{stamp}/{session_name}/"
                          destination_path = f"{bucket_path}/{dest_prefix.rstrip('/')}"
                          filer_move(source_path, destination_path)
                          print(
                              f"archived {prefix} to {dest_prefix} by filer metadata "
                              f"rename ({len(objects)} objects)"
                          )

              try:
                  main()
              except Exception as exc:
                  print(f"archive check failed: {exc}", file=sys.stderr)
                  traceback.print_exc()
              PY
              }

              while true; do
                start_ts=$(date +%s)
                promote_incoming_sessions
                purge_excluded_staged_resources
                sync_xnat_project_admins || true
                archive_uploaded_sessions
                if xnat-ingest upload "s3://${S3_BUCKET}/staged" "${XINGEST_HOST}" \
                    --always-include all \
                    --method per_file generic/file-set \
                    --wait-period "${wait_period}" \
                    --dont-require-manifest \
                    --dont-verify-ssl \
                    --store-credentials "${S3_ACCESS_KEY}" "${S3_SECRET_KEY}"; then
                  purge_excluded_staged_resources
                  sync_xnat_project_admins || true
                  archive_uploaded_sessions
                else
                  echo "xnat-ingest upload failed before completing the staged scan; archiving only sessions already complete in XNAT" >&2
                  purge_excluded_staged_resources
                  sync_xnat_project_admins || true
                  archive_uploaded_sessions
                fi

                elapsed=$(( $(date +%s) - start_ts ))
                sleep_for=$(( loop_seconds - elapsed ))
                [ "$sleep_for" -gt 0 ] || sleep_for=0
                echo "xnat-upload loop took ${elapsed}s, sleeping ${sleep_for}s"
                sleep "$sleep_for"
              done
          env:
            - name: XINGEST_HOST
              valueFrom:
                secretKeyRef:
                  name: xnat-credentials
                  key: server
            - name: XINGEST_USER
              valueFrom:
                secretKeyRef:
                  name: xnat-credentials
                  key: username
            - name: XINGEST_PASS
              valueFrom:
                secretKeyRef:
                  name: xnat-credentials
                  key: password
            - name: S3_ACCESS_KEY
              valueFrom:
                secretKeyRef:
                  name: s3-credentials
                  key: access-key
            - name: S3_SECRET_KEY
              valueFrom:
                secretKeyRef:
                  name: s3-credentials
                  key: secret-key
            - name: S3_BUCKET
              value: "{{S3_BUCKET}}"
            - name: XNAT_UPLOAD_WAIT_PERIOD
              value: "{{XNAT_UPLOAD_WAIT_PERIOD}}"
            - name: XNAT_PROJECT_ADMIN_USERS
              value: "{{XNAT_PROJECT_ADMIN_USERS}}"
            - name: XNAT_PROJECT_ADMIN_GROUP
              value: "Owners"
            # Point boto3 at the in-cluster SeaweedFS service
            - name: AWS_ENDPOINT_URL
              value: "http://seaweedfs.seaweedfs.svc.cluster.local:8333"
            - name: AWS_DEFAULT_REGION
              value: "us-east-1"
            - name: FILER_URL
              value: "http://seaweedfs.seaweedfs.svc.cluster.local:8888"
            - name: OBJECT_STORE_SESSIONS
              value: "/object-store/sessions"
            # Emit one JSON object per log line so Vector indexes
            # ts/level/logger/message without regex parsing.
            - name: AIS_LOG_FORMAT
              value: "json"
          volumeMounts:
            - name: object-store
              mountPath: /object-store
              readOnly: true
              mountPropagation: HostToContainer
            # Stored files are compared with staged ones before archiving.
            # Backed-up files are links into /data/xnat/object-store.
            - name: xnat-archive
              mountPath: /data/xnat/archive
              readOnly: true
            - name: object-store
              mountPath: /data/xnat/object-store
              readOnly: true
              mountPropagation: HostToContainer
      volumes:
        - name: xnat-archive
          hostPath:
            path: /srv/xnat-local-storage/gpfs/archive
            type: Directory
        - name: object-store
          hostPath:
            path: /srv/xnat-local-storage/gpfs/object-store
            type: Directory
---
apiVersion: v1
kind: ServiceAccount
metadata:
  name: xnat-token-refresh
  namespace: xnat-upload
---
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata:
  name: xnat-token-refresh
  namespace: xnat-upload
rules:
  - apiGroups: [""]
    resources: ["secrets"]
    resourceNames: ["xnat-credentials"]
    verbs: ["get", "patch", "update"]
  - apiGroups: ["apps"]
    resources: ["deployments"]
    resourceNames: ["xnat-ingest-upload"]
    verbs: ["get", "patch"]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata:
  name: xnat-token-refresh
  namespace: xnat-upload
subjects:
  - kind: ServiceAccount
    name: xnat-token-refresh
    namespace: xnat-upload
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: Role
  name: xnat-token-refresh
---
apiVersion: batch/v1
kind: CronJob
metadata:
  name: xnat-token-refresh
  namespace: xnat-upload
spec:
  schedule: "0 */12 * * *"
  concurrencyPolicy: Forbid
  successfulJobsHistoryLimit: 3
  failedJobsHistoryLimit: 3
  jobTemplate:
    spec:
      backoffLimit: 2
      template:
        spec:
          serviceAccountName: xnat-token-refresh
          restartPolicy: Never
          containers:
            - name: refresh
              image: {{XNAT_INGEST_IMAGE}}
              imagePullPolicy: IfNotPresent
              env:
                - name: POD_NAMESPACE
                  valueFrom:
                    fieldRef:
                      fieldPath: metadata.namespace
                - name: XNAT_SOURCE_SERVER
                  valueFrom:
                    secretKeyRef:
                      name: xnat-token-source
                      key: server
                - name: XNAT_SOURCE_USER
                  valueFrom:
                    secretKeyRef:
                      name: xnat-token-source
                      key: username
                - name: XNAT_SOURCE_PASS
                  valueFrom:
                    secretKeyRef:
                      name: xnat-token-source
                      key: password
                - name: XNAT_UPLOAD_SERVER
                  value: "{{XNAT_URL}}"
              command: ["python3", "-c"]
              args:
                - |
                  import base64
                  import datetime
                  import json
                  import os
                  import ssl
                  import urllib.request

                  ns = os.environ.get("POD_NAMESPACE", "xnat-upload")
                  source_server = os.environ["XNAT_SOURCE_SERVER"].rstrip("/")
                  upload_server = os.environ.get("XNAT_UPLOAD_SERVER", source_server).rstrip("/")
                  source_user = os.environ["XNAT_SOURCE_USER"]
                  source_pass = os.environ["XNAT_SOURCE_PASS"]

                  basic = base64.b64encode(f"{source_user}:{source_pass}".encode()).decode()
                  req = urllib.request.Request(f"{source_server}/data/services/tokens/issue?format=json")
                  req.add_header("Authorization", f"Basic {basic}")
                  with urllib.request.urlopen(req, timeout=30) as resp:
                      issued = json.load(resp)

                  refreshed_at = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
                  secret_patch = {
                      "metadata": {
                          "annotations": {
                              "ais-edge/xnat-token-expires": str(issued.get("estimatedExpirationTime", "unknown")),
                              "ais-edge/xnat-token-refreshed-at": refreshed_at,
                          }
                      },
                      "data": {
                          "server": base64.b64encode(upload_server.encode()).decode(),
                          "username": base64.b64encode(issued["alias"].encode()).decode(),
                          "password": base64.b64encode(issued["secret"].encode()).decode(),
                      },
                  }
                  deploy_patch = {
                      "spec": {
                          "template": {
                              "metadata": {
                                  "annotations": {
                                      "ais-edge/xnat-token-refreshed-at": refreshed_at,
                                  }
                              }
                          }
                      }
                  }

                  with open("/var/run/secrets/kubernetes.io/serviceaccount/token", "r", encoding="utf-8") as f:
                      bearer = f.read().strip()
                  context = ssl.create_default_context(
                      cafile="/var/run/secrets/kubernetes.io/serviceaccount/ca.crt"
                  )

                  def patch(path, body):
                      request = urllib.request.Request(
                          f"https://kubernetes.default.svc{path}",
                          data=json.dumps(body).encode(),
                          method="PATCH",
                      )
                      request.add_header("Authorization", f"Bearer {bearer}")
                      request.add_header("Content-Type", "application/merge-patch+json")
                      with urllib.request.urlopen(request, timeout=30, context=context) as resp:
                          resp.read()

                  patch(f"/api/v1/namespaces/{ns}/secrets/xnat-credentials", secret_patch)
                  patch(f"/apis/apps/v1/namespaces/{ns}/deployments/xnat-ingest-upload", deploy_patch)
                  print(f"refreshed xnat alias token, expires={secret_patch['metadata']['annotations']['ais-edge/xnat-token-expires']}")
