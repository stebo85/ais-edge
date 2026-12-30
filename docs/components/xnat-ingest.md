# xnat-ingest

## Overview

[xnat-ingest](https://github.com/Australian-Imaging-Service/xnat-ingest)
is the AIS-maintained Python tool that:
1. **Sorts** raw DICOM files dropped on a watch directory into XNAT
   project/subject/session/scan hierarchy and stages them as a
   structured directory
2. **Uploads** staged sessions to an XNAT server via REST

We run it as two separate pods:
- **`xnat-ingest sort`** on each edge VM
- **`accessionflow store xnat`** on the management node

accessionflow is the new name of xnat-ingest (from 0.18.0). The uploader runs the
unmodified upstream image. The edge sorter stays on xnat-ingest v5, see
[Why the edge sorter is still v5](#why-the-edge-sorter-is-still-v5).

## Role in this stack

The DICOM ingest engine. Edge sites have a `/data/xnat-ingest/incoming/`
drop directory; the sort pod parses metadata and produces a
`/data/staging/<project>.<subject>.<visit>/` hierarchy. The s3-uploader
mirrors the staged dirs to SeaweedFS, and the management upload pod
pulls from SeaweedFS and pushes to XNAT.

## What xnat-ingest has access to

### sort pod (edge)
- **hostPath `/data/xnat-ingest/`** — read incoming, write staging
- **No outbound network** — purely local filesystem work
- **No XNAT credentials** — sort doesn't talk to XNAT

### upload pod (mgmt)
- **In-cluster S3** — `http://seaweedfs.seaweedfs.svc.cluster.local:8333`
  via `boto3` honouring the `AWS_ENDPOINT_URL` env var
- **Outbound HTTPS** to the configured XNAT server
- **Two Secrets:**
  - `xnat-credentials` — server URL, username, password
  - `s3-credentials` — admin S3 access key/secret
- **Read-only hostPaths** — the XNAT archive and its object store, at the paths
  XNAT uses, to compare stored files with staged ones

### Same-size corrections

XNAT stores no checksums here, so the uploader treats a resource as uploaded
when its paths and sizes match. Before a staged session leaves `staged/`, the
upload pod therefore compares every staged file byte by byte with the file in the
XNAT archive.

- **Identical:** the session is archived as usual.
- **Different:** XNAT is left unchanged. The session moves to
  `conflicts/<stamp>/<session>/`, with the differing files listed in
  `conflicts/<stamp>/<session>.differences.json`. Nothing deletes these copies;
  `platform-monitor` in ais-devstack reports them.
- **Cannot be compared:** the session stays in `staged/` and is tried again.

XNAT is never overwritten automatically because its copy may have been changed on
purpose, for example by refacing. To resolve a conflict:

- **Keep XNAT's version:** delete the held session folder, then its
  `.differences.json`.
- **Use the correction:**
  1. Scale `xnat-ingest-upload` to 0 and wait until its pod is gone. Otherwise a
     newer correction could arrive while you work and be overwritten.
  2. Check that no newer version exists: look at the file now in XNAT, at other
     `conflicts/` folders, and in `incoming/` and `staged/` for the same session.
  3. Each entry names one `staged` file. If it lists more than one `xnat` path, the
     scan has both a `DICOM` and a `secondary` resource with that file, which can
     be different images. Open both. Decide per scan folder, not per file: all files
     of one staged folder belong to the same resource.
     Then check every file of the held folder against that resource: one that is
     missing there, or matches only the other resource, may not be listed.
  4. Look in the held session for another scan folder with the same scan ID (the
     number before the first dot) and the same file. If both files belong to the
     same `xnat` path, decide which is right and remove the other. If they belong to
     different resources, keep both.
  5. Upload each remaining listed file over the `xnat` path it belongs to. Take it
     from the held folder: the report's `staged/` paths no longer exist.
  6. If `staged/<session>/` does not exist, move the held folder there. Scale the
     deployment back to 1.
  7. Once the log shows the session archived, delete the `.differences.json`.

  If the files of one folder really are split between `DICOM` and `secondary`, the
  importer cannot confirm them and would hold the session again. Correct XNAT by
  hand, check it, and delete the held session instead of moving it back.

A `.differences.json` without a session folder is left over from an interrupted
attempt and can be deleted.

Limits:

- The uploader never uploads a file named `MANIFEST.json`. If raw data contains
  one below the top level, the session stays in `staged/` until that file is
  uploaded to XNAT by hand.
- XNAT 1.10.3 refuses files with a `%` in the name (HTTP 405). Such a session stays
  in `staged/` and the uploader logs the error every round. Rename the file at the
  source.
- While a session waits in `staged/`, a newer batch replaces its files of the same
  name. The newest correction wins.

### The upload adapter

`store_staged_sessions` in `xnat-upload.yaml.tpl` starts the upstream command and
changes six things, each with its reason in the script:

1. XNAT session labels are `<subject>_<visit>`, not the visit alone.
2. Raw uploads take their modality from the edge's `METADATA.yaml`.
3. A later batch adds its new files to an existing resource, and a file whose size
   differs is sent again. Same-size files are never overwritten.
4. Files that all sit in one subfolder keep that folder in their names.
5. The XNAT login may take up to 60 seconds.
6. File names are encoded for the URL, so `+`, `#` and `?` survive.

It accepts one accessionflow version and stops the pod for any other. To upgrade:
read the upstream changes, update the version in the adapter and in
`scripts/04-deploy-xnat-upload.sh`, run `tests/test_store_adapter.py` inside the
new image, then `tests/upstream-uploader/uploader-canary.py` in a test pod with its
own object store. The live SeaweedFS has no free volumes for a new bucket.

### Why the edge sorter is still v5

`accessionflow collate orthanc` 0.21.1 is not safe for this Orthanc yet
(measured 2026-12-30, 26 studies):

- It refuses a whole study when two series share a SeriesNumber and description.
  3 of the 26 studies do: Siemens sends two `PhoenixZIPReport` series numbered 99.
- It stages every study again that has both the ready and the skip label. v5
  leaves both labels on, so all 26 studies would be sent again.
- It names XNAT sessions and routes projects from single DICOM tags. The
  `subject@group/project` routing would still need our own step.

Check these again when upstream changes the collator.

## Where it runs

| Pod | Cluster | Namespace | Image |
|---|---|---|---|
| `xnat-ingest-sort` | edge | `xnat-ingest` | `ghcr.io/akshitbeniwal/xnat-ingest:v5` |
| `s3-uploader` | edge | `xnat-ingest` | `rclone/rclone` (NOT xnat-ingest) |
| `xnat-ingest-upload` | mgmt | `xnat-upload` | `ghcr.io/australian-imaging-service/accessionflow:0.21.1` |

## Configuration

| File | Purpose |
|---|---|
| `manifests/01-management/xnat-upload.yaml.tpl` | upload Deployment, env vars, AIS_LOG_FORMAT=json |
| `manifests/02-edge/xnat-ingest.yaml.tpl` | sort + s3-uploader Deployments, hostAliases |
| `scripts/04-deploy-xnat-upload.sh` | apply mgmt-side Deployment |
| `scripts/07-deploy-edge-ingest.sh` | apply edge-side Deployments + push CA bundle |
| `config/management.env` | `XNAT_URL`, `XNAT_USER`, `XNAT_PASS` |
| `config/edge-nodes.env` | per-edge `PROJECT_ID`, `INGEST_LOOP_SECONDS`, `INGEST_WAIT_PERIOD` |

Important env vars on each pod:
- `AIS_LOG_FORMAT=json` — JSON log output
- `AWS_ENDPOINT_URL` (upload pod only) — points boto3 at SeaweedFS
- `ACFLOW_HOST/USER/PASS` — XNAT REST credentials (accessionflow ignores the old
  `XINGEST_*` names without an error)

### s3-uploader event schema

Every state change in the upload loop emits one JSON line via the
`jlog()` shell helper in `manifests/02-edge/xnat-ingest.yaml.tpl`. The
shape is fixed and is what every Grafana panel + Loki ruler alert reads:

```jsonc
{
  "ts":         "2026-05-14T07:16:50+00:00",
  "component":  "s3-uploader",
  "edge":       "edge-dev",            // CLUSTER_NAME — used as Vector's `cluster` label
  "event":      "upload_completed",    // upload_started | upload_completed | upload_failed | startup | alias_configured
  "session":    "test-project.subject01.visit01",  // PROJECT.SUBJECT.VISIT
  "message":    "",                    // free-form; empty for the routine events
  "bytes":       538740,               // total session size on disk (du -sb)
  "files":       2,                    // count of staged files: DICOMs + manifest + any other per-session metadata
  "dicoms":      1,                    // subset of `files` matching *.dcm / *.DCM
  "duration_s":  0                     // rclone copy wall time, present on upload_completed and upload_failed
}
```

The `dicoms` vs `files` split exists because xnat-ingest sort
auto-generates a `MANIFEST.json` per session and the s3-uploader writes
it to S3 alongside the DICOMs. Dashboards / alerts that want a true
DICOM count must read `dicoms`; ones that want "S3 PUT count" or
"objects written" use `files`.

## Operations

```bash
# Sort logs (will be JSON if AIS_LOG_FORMAT=json is set)
KUBECONFIG=kubeconfig-edge-dev kubectl logs -n xnat-ingest \
  -l component=sort -f | jq

# Upload logs
kubectl logs -n xnat-upload -l component=upload -f | jq

# Drop a test DICOM on edge
ssh ubuntu@<edge-ip> "cp /home/ubuntu/MRBRAIN.DCM /data/xnat-ingest/incoming/"

# Manually rename an invalid session to test promotion
ssh ubuntu@<edge-ip> "sudo mv /data/xnat-ingest/staging/__invalid__/<dir> \
                              /data/xnat-ingest/staging/<project>.<subject>.<visit>"
```

## Benefits

- **Battle-tested DICOM parsing** — handles edge cases (missing
  AccessionNumber, multi-frame, multi-series) that we don't want to
  re-implement
- **Idempotent** — re-running upload skips sessions already in XNAT
- **Loop mode with `--delete`** — once staged, source files are
  removed from incoming → no double-upload
- **Connection-resilience patch** (already merged in our fork) — handles
  transient network errors that previously killed the upload loop

## Risks and failure modes

| Risk | Impact | Mitigation |
|---|---|---|
| DICOM missing AccessionNumber | Routes to `__invalid__/` | Manual rename + move; alert (`DICOMValidationFailureSpike`) fires when this happens >10x/h |
| XNAT login fails | upload pod crashes immediately | check `xnat-credentials` Secret; XNAT user must be a local account, not AAF/OIDC |
| XNAT down | uploads queue in SeaweedFS; backlog grows | `XNATBacklogGrowing` alert fires after 30 min |
| S3 endpoint unreachable from upload pod | uploads fail | `AWS_ENDPOINT_URL` is in-cluster Service DNS — fails only if SeaweedFS pod down |
| Sort pod restarts | in-flight stage interrupted; resumes on next loop | `--wait-period 60` ensures we don't stage half-written files |
| Image not present in containerd (after teardown) | `imagePullPolicy: Never` causes `ErrImageNeverPull` | `ctr image import` step in install |

## Replacements / future

- **Orthanc** as a C-STORE listener instead of file-watch (would
  replace the manual scp/cp into incoming); xnat-ingest can sit
  downstream of Orthanc
- **DICOMweb (STOW-RS)** receiver — modern alternative to C-STORE;
  HTTPS-native, plays well with our TLS architecture
- **Custom Python service** — only worth doing if we outgrow xnat-ingest;
  AIS keeps adding features upstream so generally a bad bet

## Future enhancements (NOT YET implemented, candidate upstream PRs)

These are the "nice-to-haves" we considered for the fork but
deliberately scoped out of the current change set:

- **Native `prometheus_client` metrics** at `:9090/metrics`:
  counters like `xnat_ingest_files_received_total`,
  `xnat_ingest_sessions_staged_total`, histograms for upload duration.
  Today we derive these from log-line counts via Vector's `log_to_metric`,
  which is good enough but loses precision (no histogram buckets).
- **Custom pipeline-event names** in log lines — e.g. an `event` field
  with values `session_staged`, `xnat_upload_completed`, etc.
  Today the upload pod emits free-form messages that Vector can grep
  for keywords; an `event` field would make Loki queries cleaner.
- **Structured DICOM SHA256** in the staging-event log — for
  end-to-end integrity verification against XNAT.

These would be small, additive PRs upstream — none of them require
touching `sort.py` or `upload.py` core logic.
