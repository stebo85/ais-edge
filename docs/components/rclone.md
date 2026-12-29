# rclone (edge S3 uploader)

## Overview

[`rclone`](https://rclone.org/s3/) copies files to any S3-compatible storage.
It replaced the MinIO client (`mc`) in this role. MinIO archived `mc`, ended
security fixes, and withdrew its images and downloads during 2026, so a new
edge node could no longer obtain it.

## Role in this stack

The `s3-uploader` Deployment on every edge runs `rclone` in a shell loop,
defined inline in `manifests/02-edge/xnat-ingest.yaml.tpl`. Every 30 seconds it:

1. Moves each staged session into `/data/staging/__uploading__/` with one rename.
   Every staged session is one complete batch. If the sorter produces another
   batch for a session that is still staged, it waits in
   `/data/staging/__queued__/<session>/` and is staged next. Batches are never
   merged on the edge; the central side combines them in order.
2. Waits until `s3://ingest-bucket/incoming/<edge>/<session>/` has been empty for
   a minute, so a new batch never mixes with one the central side is still moving
   or deleting (`upload_waiting`).
3. Runs `rclone copy`, then `rclone check` to confirm every file arrived.
4. Publishes a `.upload_complete` marker (`rclone rcat`). The central
   `xnat-ingest-upload` wrapper promotes the session to `staged/<session>/` with a
   SeaweedFS filer metadata-only move.
5. Deletes the local batch.

A batch left in `__uploading__` by a restart is resumed. The Deployment uses the
`Recreate` strategy so that two uploaders never run at once.

It also publishes edge health files, and logs one JSON line per event.

## Configuration

- Image: `docker.io/rclone/rclone:1.76.1`, pinned by digest, `IfNotPresent`.
- The remote `edge` is defined by `RCLONE_CONFIG_EDGE_*` environment variables;
  there is no config file. Credentials come from Secret `s3-edge-credentials`.
- Secret `ca-bundle` is mounted at `/etc/ais-edge-ca` and listed in
  `SSL_CERT_DIR` alongside the public roots.
- `S3_UPLOAD_MAX_WORKERS` (files at once) and `S3_UPLOAD_LIMIT_UPLOAD`
  (bandwidth cap) come from `config/edge-nodes.env`.

Settings that must stay:

| Setting | Why |
|---|---|
| `RCLONE_S3_MAX_UPLOAD_PARTS=900` | SeaweedFS 4.00 rejects uploads above about 1,000 parts (`InvalidPart`). rclone enlarges the parts to fit, so there is no fixed file size limit. |
| `RCLONE_DISABLE_HTTP2=true` | HTTP/2 through the nginx ingress gave 15 MiB/s from rsl60; HTTP/1.1 gave about 70 MiB/s. |
| `--copy-links` | By default rclone skips symlinks and exits 0; the staged copy would then be deleted without being uploaded. A broken link now fails the upload and keeps the data. |
| `copy`, not `sync` | `sync` deletes remote files missing locally, which could remove an earlier batch not yet promoted. |
| `--checksum` | A retry compares content, not just size and time. |
| `--retries 1` | The loop's own backoff decides when to retry. |

The `alias_*` event names date from `mc` and are kept because alerts match them.

## Operations

```bash
KUBECONFIG=kubeconfig-edge-dev kubectl logs -n xnat-ingest -l component=s3-uploader -f
KUBECONFIG=kubeconfig-edge-dev kubectl exec -n xnat-ingest \
  deploy/s3-uploader -- rclone lsf edge:ingest-bucket/incoming/
```

## Upgrading and rolling back

Stop both `xnat-ingest-sort` and `s3-uploader` before changing either; script 07
does this. The sorter finishes its current pass first, which can take a while for a
large raw upload. Sorters deployed before this rule are killed after 30 seconds:
when replacing one, first check that `/data/staging/__samba_build__` is empty.

Going back to an older uploader is only safe once everything is drained. It
uploads and deletes `__uploading__` and `__queued__` as if they were sessions, and
its `rclone sync` deletes files of an earlier batch still waiting in `incoming/`.
To drain:

1. Pause new scans and Samba uploads. Keep the sorter and uploader running, because
   only the sorter releases queued batches.
2. When `__queued__` is empty, stop the sorter. Check `__queued__` again, since its
   last pass may have added a batch; if so, start the sorter and repeat.
3. Let the uploader empty the remaining sessions and `__uploading__`, then wait
   until `incoming/<edge>/` is empty.

When upgrading from an older uploader, `incoming/<edge>/` must hold no partial
upload (a prefix without `.upload_complete`). The new uploader waits for such a
prefix forever, keeping its data. After confirming that the session is still
complete on the edge, delete the partial prefix.

## Failed uploads

- After a failed session upload the uploader waits 5 min, 30 min, 2 h, then 6 h
  between attempts, and logs `upload_backoff`. Other sessions carry on. The
  waits are kept in the pod, so restarting `s3-uploader` retries immediately.
- A session holding a socket, pipe, device or broken link fails and is kept.
- `upload_waiting` that persists means an earlier batch is stuck in `incoming/`:
  look for `promotion blocked` in the `xnat-ingest-upload` logs. Nothing is lost
  while it waits.
- If the sorter cannot route its output, the output is kept in
  `/data/staging/__invalid__/routing-failed.<time>`.
- A retry skips files that already arrived; a partly uploaded file starts again.
- Parts left by failed uploads are removed centrally once idle for 3 hours
  (`ingest-uploaded-retention` CronJob in ais-devstack).

| Failure | Result |
|---|---|
| `ca-bundle` missing | TLS error; the startup probe fails and the pod restarts |
| Wrong S3 key | 403; the startup probe fails and the pod restarts |
| Image not cached | The edge needs access to Docker Hub for the first pull |

## Image-pull recovery on rsl60 (2026-12-08, while still using mc)

The uploader was stuck in `ImagePullBackOff` from 2026-12-03 while
`minio/mc:latest` used the implicit `Always` pull policy. The sorter and
local heartbeats stayed healthy, but both published heartbeats became stale
and nine sessions accumulated in staging. Pinning the already-cached `mc` image
digest with `IfNotPresent` restored the uploader. Keep the same pin
and policy in the deployment template so a later deployment retains the fix.
New nodes still need registry access to obtain the image initially.


## Appended batches and manifest validation

The central uploader merges checksum entries from both resource manifests when
an incoming batch targets a session that is still staged. It validates complete
path coverage before moving files, retains incoming manifests until the merged
manifests commit, and refuses a zero-byte replacement for a non-empty staged
file. An interrupted merge can reconstruct the union from the retained manifests.
A blocked batch remains in `incoming/` and is logged as `promotion blocked`.

Before retiring a staged copy, the central uploader verifies every resource file's
relative path and byte size in XNAT. A total session file count alone cannot prove
that an appended batch reached XNAT. Source checksum validation remains enabled.
The durable code is in `manifests/01-management/xnat-upload.yaml.tpl`.

The uploader stores non-image and Enhanced MR Color scan DICOMs under XNAT's
`secondary` resource although they are staged as `DICOM`. The archive check
accepts that copy only when every path and size matches. Without this, a fully
uploaded session stays in `staged/`, is downloaded again on every pass and
raises the `ingest-backlog` alert (seen 2026-12-22 to 2026-12-24).

On 2026-12-18, `phasestab.PS_agar_phantom.samba_upload` was recovered after a
seven-file staged resource was left with a two-file manifest. The existing
3,556,274,176-byte FID36322 XNAT file was retained with user approval instead of
its staged zero-byte replacement. Two missing files were imported and all seven
archive paths, sizes, and MD5 hashes were verified. The unchanged original staged
objects and audit are retained under
`s3://ingest-bucket/recovery/20261218-ingest-backlog/` outside uploaded retention.
The platform monitor reported zero active issues on its 04:00 UTC run.

The wrapper also raises xnatpy's alias-token landing-page login timeout from ten
to sixty seconds. During this recovery the ten-second login request repeatedly
timed out while direct authenticated REST calls remained responsive; the patch
changes only that client's startup timeout and keeps its authentication flow.
