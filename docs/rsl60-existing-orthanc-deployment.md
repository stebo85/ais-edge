# rsl60 Deployment With Existing Orthanc

This runbook is for the XNAT-host deployment shape:

- The XNAT server's existing `k3s` cluster is the AIS Edge management cluster.
- `rsl60` is the facility edge worker, but it is behind a firewall and cannot be reached by SSH from the XNAT host.
- Orthanc is already running on `rsl60`, so AIS Edge must not deploy its own Orthanc pod or bind port `4242`.

## Configuration

Use these settings in `config/management.env`:

```bash
export INSTALL_MODE="existing"
export INSTALL_TOPOLOGY="cloud"
export CLOUD_PROVIDER="none"
```

Use these settings in `config/edge-nodes.env`:

```bash
EDGE_NODES=(
  "edge-rsl60|rsl60|ubuntu||<XNAT_PROJECT>|<RSL60_S3_ACCESS_KEY>|<RSL60_S3_SECRET_KEY>"
)

export EDGE_JOIN_MODE="manual"
export AIS_EDGE_NO_SSH="1"
export EDGE_ORTHANC_MODE="external"
export EDGE_ORTHANC_URL="http://<rsl60-orthanc-api-host-or-ip>:8042"
export EDGE_DATA_HOST_PATH="/local/orthanc"
export EDGE_ORTHANC_STORAGE_HOST_PATH="/local/orthanc/db-v6"
export EDGE_ORTHANC_STORAGE_DIR="/data/db-v6"
export EDGE_K0S_DATA_DIR="/data/k0s"
export EDGE_SAMBA_UPLOAD_ENABLED="1"
export EDGE_SAMBA_UPLOAD_HOST_PATH="/local/samba/public/xnat-upload"
export EDGE_SAMBA_UPLOAD_ARCHIVE_HOST_PATH="/local/samba/public/xnat-upload-done"
export EDGE_SAMBA_UPLOAD_VISIT="samba_upload"
```

The existing Orthanc storage must be visible to the sort pod at
`EDGE_ORTHANC_STORAGE_DIR`.

Keep staging and Orthanc storage on the same filesystem. `xnat-ingest sort`
hardlinks from Orthanc storage into staging, and cross-filesystem hardlinks
fail with `EXDEV`.

On the current rsl60 host, Orthanc stores DICOM data under
`/local/orthanc/db-v6`, while `/data` is a separate filesystem. Use
`/local/orthanc` as `EDGE_DATA_HOST_PATH`; the sort pod will mount that host
directory as `/data`, see Orthanc storage at `/data/db-v6`, and create AIS
staging at `/data/staging` (`/local/orthanc/staging` on the host). Use
`/data/k0s` only for k0s/container runtime state.

With `EDGE_SAMBA_UPLOAD_ENABLED=1`, the sort pod also scans
`/local/samba/public/xnat-upload` on rsl60. The expected layout is:

```text
/local/samba/public/xnat-upload/<group>/<project>/<subject>/
```

For example, files dropped under
`/local/samba/public/xnat-upload/polimeni/openrecon/test/` are staged as the
XNAT session `openrecon.test.samba_upload`, so the management upload pod
imports them into the `openrecon` project for subject `test`. The files are
placed under scan `1.SambaUpload`, resource `FILES`. After pickup, the
original subject directory is moved out of the upload share and archived under
`/local/samba/public/xnat-upload-done/polimeni/openrecon/test/`; the now-empty
`<group>/<project>` directories are left in place in the upload share so the
drop-off folder structure stays put.

rsl60 sets `EDGE_SAMBA_UPLOAD_ALLOWED_PROJECTS=""`, admitting every new raw
project without a DICOM study or a manual allow-list change. After the normal
quiet period, `<group>/<project>/<subject>/` is staged, the central provisioner
creates the project, and the existing XNAT user matching `<group>` is requested
and verified as an Owner using `SourceGroup` metadata. Unknown users are logged
as deferred; this does not create user accounts. An empty folder alone does not
trigger an upload or project creation.

To restrict admission, configure a nonempty comma-separated raw project list.
Routed Orthanc projects extend that list and are cached on the edge. An explicitly
empty value must remain empty during deployment; only an unset variable inherits
`EDGE_AUTO_IMPORT_ALLOWED_PROJECTS`.

If the existing Orthanc REST API requires HTTP Basic Auth, include credentials
in `EDGE_ORTHANC_URL` using a secret-managed config file on the management
host, for example `http://<user>:<pass>@<rsl60-host>:8042`.

## Management-Side Steps

Run from the XNAT host with `kubectl` pointed at the existing k3s cluster.
On this host that may mean:

```bash
export KUBECONFIG=/etc/rancher/k3s/k3s.yaml
```

Then:

```bash
bash scripts/01-install-k0s.sh
bash scripts/02-install-k0smotron.sh
bash scripts/02b-bootstrap-ca.sh
# Review ingress-nginx carefully before this step on the XNAT host.
bash scripts/02c-install-nginx-ingress.sh
bash scripts/03-deploy-seaweedfs.sh
bash scripts/04-deploy-xnat-upload.sh

entry='edge-rsl60|rsl60|ubuntu||<XNAT_PROJECT>|<RSL60_S3_ACCESS_KEY>|<RSL60_S3_SECRET_KEY>'
bash scripts/05-setup-edge-cluster.sh "$entry"
bash scripts/06a-create-edge-bootstrap-bundle.sh "$entry"
```

Transfer `secrets/edge-bootstrap-edge-rsl60.tar.gz` to `rsl60` using a
facility-approved path.

## rsl60 Local Step

Run locally on `rsl60`:

```bash
tar xzf edge-bootstrap-edge-rsl60.tar.gz
cd edge-bootstrap-edge-rsl60
./bootstrap-rsl60.sh
```

This installs the k0s worker, joins it to the hosted control plane, prepares
staging directories, and leaves the existing Orthanc service untouched.

## Finish From XNAT Host

After the local bootstrap:

```bash
KUBECONFIG=kubeconfig-edge-rsl60 kubectl get nodes -o wide
AIS_EDGE_NO_SSH=1 bash scripts/07-deploy-edge-ingest.sh "$entry"
AIS_EDGE_NO_SSH=1 bash scripts/07b-deploy-edge-observability.sh "$entry"  # optional
bash scripts/07c-deploy-edge-orthanc.sh "$entry"  # should print SKIPPED
```

Check:

```bash
KUBECONFIG=kubeconfig-edge-rsl60 kubectl get pods -n xnat-ingest -o wide
KUBECONFIG=kubeconfig-edge-rsl60 kubectl logs -n xnat-ingest -l component=sort -f
KUBECONFIG=kubeconfig-edge-rsl60 kubectl logs -n xnat-ingest -l component=s3-uploader -f
kubectl logs -n xnat-upload -l component=upload -f
```

## Orthanc Requirements

The existing Orthanc must provide:

- An HTTP API reachable from the sort pod at `EDGE_ORTHANC_URL`.
- Storage readable from the k0s worker host path configured by `EDGE_ORTHANC_STORAGE_HOST_PATH`.
- The expected labels `xnat-ingest-ready` and `xnat-ingest-skip`, unless the
  sort command is deliberately reconfigured after confirming unlabeled polling
  is safe for that Orthanc instance.
- `OverwriteInstances: true` in `orthanc.json`. Scanner operators can abort a
  send, correct the routed PatientID, and resend the same acquisition with the
  same SOP Instance UIDs. Orthanc otherwise keeps the first copy and silently
  discards the corrected resend, leaving the study routed under the original
  scanner-generated ID. Back up the configuration, change this setting, restart
  Orthanc, and verify the service/API before relying on corrected resends.

The sorter writes heartbeat/status JSON under staging metadata and the S3
uploader publishes it to `health/<edge>/` in the ingest bucket. The central
platform monitor alerts when a raw Samba folder is blocked by the project
allow-list, a DICOM study is headed to the fallback project because its routing
field does not match `subject@group/project`, or the edge heartbeat is stale.

Raw resources may contain nested directories. The management-side upload
deployment applies a guarded startup patch to xnat-ingest v5 so it creates the
matching parent directories in its temporary `.RESOURCE-upload` tree before
hard-linking each file. Without this, the complete session is downloaded from
S3 and then fails with `FileNotFoundError` on the first nested file. The staged
S3 session is retained on failure and is safe to retry after the patch. Generic
file-set resources use xnatpy's `per_file` upload method: the scanner `.dat`
files are effectively incompressible, so the default `tgz_file` method wastes a
long single-CPU pass and temporary disk building a roughly 60 GB archive. There
are only tens of files in these resources, and `per_file` preserves their
relative subdirectory paths.

The patch also pins a loaded file-set's path and checksum root to its resource
directory. The underlying `FileSet.parent` otherwise collapses a single common
top-level directory, so a resource whose files all live under one folder fails
before upload with `Checksum keys do not match`: manifest keys retain that
folder but calculated keys omit it. The pinned root preserves the manifest and
XNAT path layout for both one-folder and multi-folder resources.

The same guarded startup patch also works around two retry bugs in the deployed
xnat-ingest/XNATPy versions: `per_file` now ignores directory entries returned
by `rglob`, and a staged session resumes an existing resource when its checksums
are incomplete. The label-only `SessionListing.all_uploaded` fast path is
disabled because it treats any existing resource label as complete without
checking a single file. Resumed files are uploaded with overwrite enabled, then
the normal post-upload checksum comparison verifies the complete resource. If
site-wide XNAT checksums are disabled, the importer compares the full set of
URI-relative paths and exact sizes instead. It also skips `pullDataFromHeaders`
for sessions without a `DICOM` resource so XNAT never tries to parse large raw
scanner files as DICOM.
Without these fixes, a nested directory raises `The path points to a non-file
object`, and the next loop skips the partially uploaded resource forever.
