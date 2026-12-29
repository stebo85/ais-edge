apiVersion: v1
kind: Namespace
metadata:
  name: xnat-ingest
---
# S3 credentials for the edge node — scoped to write+list on the ingest bucket only.
# These are the credentials defined for this CLUSTER_NAME in edge-nodes.env.
# Loss of this key cannot read XNAT data, cannot read other sites' data, and
# cannot bypass the bucket-level scoping enforced by SeaweedFS.
apiVersion: v1
kind: Secret
metadata:
  name: s3-edge-credentials
  namespace: xnat-ingest
type: Opaque
stringData:
  access-key: "{{S3_EDGE_ACCESS_KEY}}"
  secret-key: "{{S3_EDGE_SECRET_KEY}}"
---
apiVersion: v1
kind: ConfigMap
metadata:
  name: xnat-ingest-sort-wrapper
  namespace: xnat-ingest
data:
  sort-wrapper.sh: |
    #!/bin/sh
    set -eu

    loop_seconds="${INGEST_LOOP_SECONDS:-60}"
    build_root="/data/staging/__build__"
    sort_output="${build_root}/sort-output"

    mkdir -p "${build_root}" /data/staging/__invalid__

    # Sessions that cannot be routed are kept for inspection, never deleted.
    route_or_preserve() {
      python3 /opt/ais-edge-sort-wrapper/route-staged-sessions.py \
        "${sort_output}" /data/staging && return 0
      kept="/data/staging/__invalid__/routing-failed.$(date -u +%Y%m%dT%H%M%SZ)"
      echo "routing failed; keeping its output in ${kept}" >&2
      mv "${sort_output}" "${kept}"
    }

    # Finish the current pass before stopping: an interrupted Samba pickup
    # would leave its files in __samba_build__, outside the share.
    stopping=0
    trap 'stopping=1' TERM INT

    while [ "${stopping}" = 0 ]; do
      start_ts=$(date +%s)
      if [ -d "${sort_output}" ]; then
        route_or_preserve
      fi
      rm -rf "${sort_output}"
      mkdir -p "${sort_output}"

      python3 /opt/ais-edge-sort-wrapper/stage-samba-uploads.py \
        /samba-xnat-upload /data/staging /samba-xnat-upload-done "$@" || \
        echo "samba upload staging failed; continuing with DICOM sort loop" >&2

      python3 /opt/ais-edge-sort-wrapper/auto-label-studies.py "$@" || \
        echo "auto-label pre-pass failed; continuing with already-ready studies only" >&2

      if ! xnat-ingest sort "${sort_output}" "$@"; then
        echo "xnat-ingest sort failed; routing complete sessions and quarantining incomplete output" >&2
      fi
      route_or_preserve

      elapsed=$(( $(date +%s) - start_ts ))
      sleep_for=$(( loop_seconds - elapsed ))
      [ "${sleep_for}" -gt 0 ] || sleep_for=0
      [ "${stopping}" = 0 ] || break
      echo "xnat-ingest sort loop took ${elapsed}s, sleeping ${sleep_for}s"
      # The trap can only interrupt a wait, not a foreground sleep
      sleep "${sleep_for}" &
      wait $! || true
    done
    echo "xnat-ingest sort stopped after a complete pass"
  auto-label-studies.py: |
    import datetime
    import json
    import os
    import re
    import sys
    import time
    import urllib.parse
    from pathlib import Path

    import requests

    enabled = os.environ.get("AIS_EDGE_AUTO_IMPORT_UNLABELED", "").lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    if not enabled:
        sys.exit(0)

    argv = sys.argv[1:]

    def option(name, default=None):
        for index, value in enumerate(argv):
            if value == name and index + 1 < len(argv):
                return argv[index + 1]
        return default

    orthanc_url = option("--orthanc-url")
    ready_label = option("--orthanc-label", "xnat-ingest-ready")
    skip_label = option("--orthanc-skip-label", "xnat-ingest-skip")

    if not orthanc_url or not ready_label:
        sys.exit(0)

    route_field = os.environ.get("AIS_EDGE_PATIENTID_ROUTING_FIELD", "PatientID")
    require_route_match = os.environ.get(
        "AIS_EDGE_AUTO_IMPORT_REQUIRE_ROUTING_MATCH", "0"
    ).lower() in {"1", "true", "yes", "on"}
    fallback_project = option("--project-id", "misc")
    batch_size = int(os.environ.get("AIS_EDGE_AUTO_IMPORT_BATCH_SIZE", "10"))
    wait_period = int(
        os.environ.get(
            "AIS_EDGE_AUTO_IMPORT_WAIT_PERIOD",
            os.environ.get("INGEST_WAIT_PERIOD", "60"),
        )
    )
    state_path = Path(
        os.environ.get(
            "AIS_EDGE_AUTO_IMPORT_STATE_PATH",
            "/data/staging/__metadata__/auto-label-state.json",
        )
    )
    health_path = state_path.parent / "edge-ingest-auto-label-health.json"
    route_re = re.compile(r"^(?P<subject>[^@/]+)@(?P<group>[^/]+)/(?P<project>[^/]+)$")
    allowed_projects = {
        value.strip()
        for value in os.environ.get("AIS_EDGE_AUTO_IMPORT_ALLOWED_PROJECTS", "").split(",")
        if value.strip()
    }

    session = requests.Session()
    parsed = urllib.parse.urlsplit(orthanc_url)
    if parsed.username or parsed.password:
        session.auth = (
            urllib.parse.unquote(parsed.username or ""),
            urllib.parse.unquote(parsed.password or ""),
        )
        netloc = parsed.hostname or ""
        if parsed.port:
            netloc = f"{netloc}:{parsed.port}"
        orthanc_url = urllib.parse.urlunsplit(
            (parsed.scheme, netloc, parsed.path.rstrip("/"), "", "")
        )
    else:
        orthanc_url = orthanc_url.rstrip("/")

    def log(event, **fields):
        payload = {
            "ts": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "component": "sort-auto-label",
            "event": event,
        }
        payload.update(fields)
        print(json.dumps(payload), flush=True)

    def get_json(path):
        response = session.get(f"{orthanc_url}{path}", timeout=30)
        response.raise_for_status()
        return response.json()

    state_reset_events = []

    def load_state():
        if not state_path.exists():
            return {}
        try:
            payload = json.loads(state_path.read_text())
            if not isinstance(payload, dict):
                raise ValueError("state root is not an object")
            return payload
        except Exception as exc:
            event = {
                "at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                "message": f"failed to read state: {exc}",
            }
            state_reset_events.append(event)
            log("auto_label_state_reset", **event)
            return {}

    def save_state(state):
        state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = state_path.with_suffix(".tmp")
        tmp_path.write_text(json.dumps(state, indent=2, sort_keys=True))
        tmp_path.replace(state_path)

    def health_state_entry(study_id, entry, timestamp_key):
        timestamp = float(entry.get(timestamp_key, 0))
        if timestamp <= 0:
            return {
                "study": study_id,
                "since": None,
                "age_s": None,
            }
        snapshot = entry.get("snapshot") or {}
        return {
            "study": study_id,
            "since": datetime.datetime.fromtimestamp(
                timestamp, tz=datetime.timezone.utc
            ).isoformat(),
            "age_s": max(0, int(time.time() - timestamp)),
            "series": snapshot.get("series_count"),
            "instances": snapshot.get("instance_count"),
        }

    def save_health(fallback_studies, blocked_studies, current_state):
        health_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = health_path.with_suffix(".tmp")
        previous_reset = None
        if health_path.exists():
            try:
                previous_payload = json.loads(health_path.read_text())
                previous_reset = previous_payload.get("last_state_reset")
            except Exception:
                pass
        pending_reimports = []
        ready_reimports = []
        for study_id, entry in sorted(current_state.items()):
            status = entry.get("status")
            if status == "changed":
                pending_reimports.append(
                    health_state_entry(study_id, entry, "first_seen")
                )
            elif status == "reimport-ready":
                ready_reimports.append(
                    health_state_entry(study_id, entry, "ready_since")
                )
        payload = {
            "updated": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "component": "sort-auto-label",
            "fallback_studies": fallback_studies,
            "blocked_studies": blocked_studies,
            "reimport_pending": pending_reimports,
            "reimport_ready": ready_reimports,
            "last_state_reset": (
                state_reset_events[-1] if state_reset_events else previous_reset
            ),
        }
        tmp_path.write_text(json.dumps(payload, indent=2, sort_keys=True))
        tmp_path.replace(health_path)

    def study_snapshot(study):
        series_rows = []
        total_instances = 0
        for series_id in study.get("Series", []):
            series = get_json(f"/series/{series_id}")
            tags = series.get("MainDicomTags", {})
            instances = series.get("Instances", [])
            total_instances += len(instances)
            series_rows.append(
                {
                    "id": series_id,
                    "number": str(tags.get("SeriesNumber", "")),
                    "description": str(tags.get("SeriesDescription", "")),
                    "modality": str(tags.get("Modality", "")),
                    "instances": len(instances),
                }
            )
        series_rows.sort(
            key=lambda row: (
                int(row["number"]) if row["number"].isdigit() else 999999,
                row["description"],
                row["id"],
            )
        )
        return {
            "series_count": len(series_rows),
            "instance_count": total_instances,
            "series": series_rows,
        }

    def same_snapshot(previous, snapshot):
        return previous and previous.get("snapshot") == snapshot

    def set_label(study_id, label):
        response = session.put(
            f"{orthanc_url}/studies/{study_id}/labels/{label}",
            timeout=30,
        )
        response.raise_for_status()

    def remove_label(study_id, label):
        response = session.delete(
            f"{orthanc_url}/studies/{study_id}/labels/{label}",
            timeout=30,
        )
        response.raise_for_status()

    state = load_state()
    next_state = {}
    now = time.time()
    labelled = 0
    inspected = 0
    deferred = 0
    reimport_baselined = 0
    reimport_confirmed = 0
    reimport_deferred = 0
    reimport_labelled = 0
    fallback_studies = []
    blocked_studies = []

    for study_id in get_json("/studies"):
        inspected += 1
        labels = set(get_json(f"/studies/{study_id}/labels"))
        previous = state.get(study_id)

        # xnat-ingest marks a successfully staged Orthanc study with the skip
        # label. Keep the exact series/instance-count snapshot that was staged
        # so a later scanner resend to the same StudyInstanceUID is visible.
        # Existing skip-labelled studies are only baselined on first sight;
        # deploying this code must never re-import every historical study.
        if skip_label in labels:
            study = get_json(f"/studies/{study_id}")
            snapshot = study_snapshot(study)
            status = previous.get("status") if previous else None

            if status == "reimport-ready":
                # Seeing skip again proves that the sorter consumed the ready
                # label. Commit the queued snapshot as the new uploaded
                # baseline. If more DICOMs arrived in the meantime, begin a
                # fresh quiet period for that newer snapshot.
                if same_snapshot(previous, snapshot):
                    next_state[study_id] = {
                        "status": "uploaded",
                        "snapshot": snapshot,
                    }
                    reimport_confirmed += 1
                    log(
                        "auto_reimport_confirmed",
                        study=study_id,
                        series=snapshot["series_count"],
                        instances=snapshot["instance_count"],
                    )
                else:
                    next_state[study_id] = {
                        "status": "changed",
                        "uploaded_snapshot": previous.get("snapshot"),
                        "first_seen": now,
                        "snapshot": snapshot,
                    }
                    reimport_deferred += 1
                    log(
                        "auto_reimport_deferred",
                        study=study_id,
                        stable_age_s=0,
                        wait_period_s=wait_period,
                        series=snapshot["series_count"],
                        instances=snapshot["instance_count"],
                        message="more DICOMs arrived after the previous re-import was queued",
                    )
                continue

            if status == "uploaded" and same_snapshot(previous, snapshot):
                next_state[study_id] = previous
                continue

            if status != "changed":
                if status == "uploaded":
                    previous = {
                        "status": "changed",
                        "uploaded_snapshot": previous.get("snapshot"),
                        "first_seen": now,
                        "snapshot": snapshot,
                    }
                    log(
                        "auto_reimport_deferred",
                        study=study_id,
                        stable_age_s=0,
                        wait_period_s=wait_period,
                        series=snapshot["series_count"],
                        instances=snapshot["instance_count"],
                        message="Orthanc content changed after upload",
                    )
                else:
                    next_state[study_id] = {
                        "status": "uploaded",
                        "snapshot": snapshot,
                    }
                    reimport_baselined += 1
                    continue

            first_seen = (
                previous.get("first_seen", now)
                if same_snapshot(previous, snapshot)
                else now
            )
            age = now - first_seen
            changed_state = {
                "status": "changed",
                "uploaded_snapshot": previous.get("uploaded_snapshot"),
                "first_seen": first_seen,
                "snapshot": snapshot,
            }
            if age < wait_period or labelled >= batch_size:
                next_state[study_id] = changed_state
                reimport_deferred += 1
                continue

            # A full quiet period has elapsed with a changed snapshot. Remove
            # skip first so xnat-ingest no longer excludes the study, then add
            # ready. The central upload path merges the batch into the existing
            # XNAT session and performs its path/checksum completeness checks.
            remove_label(study_id, skip_label)
            set_label(study_id, ready_label)
            labelled += 1
            reimport_labelled += 1
            next_state[study_id] = {
                "status": "reimport-ready",
                "uploaded_snapshot": previous.get("uploaded_snapshot"),
                "first_seen": first_seen,
                "ready_since": now,
                "snapshot": snapshot,
            }
            log(
                "auto_reimport_labelled_ready",
                study=study_id,
                stable_age_s=int(age),
                wait_period_s=wait_period,
                series=snapshot["series_count"],
                instances=snapshot["instance_count"],
            )
            continue

        if ready_label in labels:
            # Preserve the queued snapshot until xnat-ingest replaces ready
            # with skip after staging. Manually-ready studies establish their
            # baseline when that skip label is first observed.
            if previous and previous.get("status") == "reimport-ready":
                next_state[study_id] = previous
            continue

        study = get_json(f"/studies/{study_id}")
        tags = {
            **study.get("MainDicomTags", {}),
            **study.get("PatientMainDicomTags", {}),
        }
        route_value = str(tags.get(route_field) or "").strip()
        route_match = route_re.match(route_value)

        if not route_match:
            if require_route_match:
                blocked_studies.append(
                    {
                        "study": study_id,
                        "field": route_field,
                        "value": route_value,
                        "reason": "routing field does not match subject@group/project",
                    }
                )
                continue
            target_project = fallback_project
            target_kind = "fallback"
            fallback_studies.append(
                {
                    "study": study_id,
                    "field": route_field,
                    "value": route_value,
                    "target_project": target_project,
                }
            )
        else:
            target_project = route_match.group("project")
            target_kind = "routed"

        if route_match and allowed_projects:
            if target_project not in allowed_projects:
                blocked_studies.append(
                    {
                        "study": study_id,
                        "field": route_field,
                        "value": route_value,
                        "project": target_project,
                        "reason": "project is not in AIS_EDGE_AUTO_IMPORT_ALLOWED_PROJECTS",
                    }
                )
                log(
                    "auto_label_skipped_project",
                    study=study_id,
                    project=target_project,
                    message="project is not in AIS_EDGE_AUTO_IMPORT_ALLOWED_PROJECTS",
                )
                continue

        snapshot = study_snapshot(study)
        first_seen = previous.get("first_seen", now) if same_snapshot(previous, snapshot) else now
        age = now - first_seen
        if age < wait_period:
            deferred += 1
            next_state[study_id] = {"first_seen": first_seen, "snapshot": snapshot}
            log(
                "auto_label_deferred",
                study=study_id,
                field=route_field,
                value=route_value,
                target_project=target_project,
                target_kind=target_kind,
                stable_age_s=int(age),
                wait_period_s=wait_period,
                series=snapshot["series_count"],
                instances=snapshot["instance_count"],
            )
            continue

        if labelled >= batch_size:
            next_state[study_id] = {"first_seen": first_seen, "snapshot": snapshot}
            continue

        set_label(study_id, ready_label)
        labelled += 1
        log(
            "auto_labelled_ready",
            study=study_id,
            field=route_field,
            value=route_value,
            label=ready_label,
            target_project=target_project,
            target_kind=target_kind,
            stable_age_s=int(age),
            wait_period_s=wait_period,
            series=snapshot["series_count"],
            instances=snapshot["instance_count"],
        )

    save_state(next_state)
    save_health(fallback_studies, blocked_studies, next_state)
    log(
        "auto_label_summary",
        inspected=inspected,
        labelled=labelled,
        deferred=deferred,
        reimport_baselined=reimport_baselined,
        reimport_confirmed=reimport_confirmed,
        reimport_deferred=reimport_deferred,
        reimport_labelled=reimport_labelled,
        tracked=len(next_state),
        wait_period_s=wait_period,
    )
  route-staged-sessions.py: |
    import datetime
    import json
    import os
    import re
    import shutil
    import sys
    from pathlib import Path

    import yaml

    build_dir = Path(sys.argv[1])
    publish_dir = Path(sys.argv[2])
    route_enabled = os.environ.get("AIS_EDGE_PATIENTID_ROUTING", "").lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    route_field = os.environ.get("AIS_EDGE_PATIENTID_ROUTING_FIELD", "PatientID")
    route_re = re.compile(r"^(?P<subject>[^@/]+)@(?P<group>[^/]+)/(?P<project>[^/]+)$")
    xnat_id_re = re.compile(r"[^a-zA-Z0-9_]+")

    def xnat_id(value, fallback="UNKNOWN"):
        value = xnat_id_re.sub("_", str(value or "")).strip("_")
        return value or fallback

    def log(event, **fields):
        payload = {
            "ts": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "component": "sort-router",
            "event": event,
        }
        payload.update(fields)
        print(json.dumps(payload), flush=True)

    queue_dir = publish_dir / "__queued__"

    def publish(session_dir, target_name):
        """Hand a complete batch to the uploader with a single rename.

        Batches are never merged here: a merge can race with the uploader, and
        cannot combine two manifests. A batch whose session is still staged
        waits in the queue; the central side combines the batches in order.
        """
        target = publish_dir / target_name
        queue = queue_dir / target_name
        if not target.exists() and not queue.exists():
            os.rename(session_dir, target)
            return target
        queue.mkdir(parents=True, exist_ok=True)
        number = max((int(p.name) for p in queue.iterdir()), default=0) + 1
        queued = queue / f"{number:06d}"
        os.rename(session_dir, queued)
        log("session_queued", source=session_dir.name, target=target_name,
            message="an earlier batch of this session is still staged")
        return queued

    def release_queued():
        """Stage the oldest waiting batch of each session that has been taken."""
        if not queue_dir.is_dir():
            return
        for queue in sorted(queue_dir.iterdir()):
            batches = sorted(queue.iterdir())
            target = publish_dir / queue.name
            if batches and not target.exists():
                os.rename(batches.pop(0), target)
                log("queued_session_staged", target=queue.name)
            if not batches:
                queue.rmdir()

    def invalid_dest(session_name):
        stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        dest = publish_dir / "__invalid__" / f"{session_name}.{stamp}"
        counter = 1
        while dest.exists():
            dest = publish_dir / "__invalid__" / f"{session_name}.{stamp}.{counter}"
            counter += 1
        return dest

    def validate_session(session_dir):
        metadata_path = session_dir / "METADATA.yaml"
        if not metadata_path.exists():
            return False, "missing METADATA.yaml"

        manifests = list(session_dir.rglob("MANIFEST.json"))
        if not manifests:
            return False, "missing resource manifests"

        for manifest_path in manifests:
            try:
                manifest = json.loads(manifest_path.read_text())
            except Exception as exc:
                return False, f"invalid manifest {manifest_path}: {exc}"
            for name in manifest.get("checksums", {}):
                if not (manifest_path.parent / name).exists():
                    return False, f"manifest references missing file {manifest_path.parent / name}"

        return True, ""

    def visit_from_name(session_name):
        parts = session_name.split(".", 2)
        if len(parts) == 3 and parts[2]:
            return parts[2]
        return "UNKNOWN"

    release_queued()

    for session_dir in sorted(p for p in build_dir.iterdir() if p.is_dir()):
        if session_dir.name.startswith("__"):
            continue

        valid, reason = validate_session(session_dir)
        if not valid:
            dest = invalid_dest(session_dir.name)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(session_dir), str(dest))
            log(
                "session_quarantined",
                source=session_dir.name,
                target=str(dest),
                message=reason,
            )
            continue

        metadata_path = session_dir / "METADATA.yaml"
        metadata = {}
        if metadata_path.exists():
            with metadata_path.open() as f:
                metadata = yaml.safe_load(f) or {}

        target_name = session_dir.name
        routed = False
        raw_value = metadata.get(route_field)

        if route_enabled and raw_value:
            match = route_re.match(str(raw_value).strip())
            if match:
                project = xnat_id(match.group("project"))
                subject = xnat_id(match.group("subject"))
                group = xnat_id(match.group("group"))
                visit = visit_from_name(session_dir.name)
                target_name = f"{project}.{subject}.{visit}"
                routed = True
                log(
                    "session_routed",
                    source=session_dir.name,
                    target=target_name,
                    field=route_field,
                    group=group,
                    project=project,
                    subject=subject,
                )
            else:
                log(
                    "route_skipped",
                    source=session_dir.name,
                    field=route_field,
                    message="field does not match subject@group/project",
                )

        publish(session_dir, target_name)

        if not routed:
            log("session_published", source=session_dir.name, target=target_name)
  stage-samba-uploads.py: |
    import datetime
    import hashlib
    import json
    import os
    import re
    import shutil
    import sys
    import time
    import traceback
    import urllib.parse
    from pathlib import Path

    import requests

    enabled = os.environ.get("AIS_EDGE_SAMBA_UPLOAD_ENABLED", "").lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    if not enabled:
        sys.exit(0)

    source_root = Path(sys.argv[1])
    publish_dir = Path(sys.argv[2])
    archive_root = Path(sys.argv[3])
    argv = sys.argv[4:]
    wait_period = int(
        os.environ.get(
            "AIS_EDGE_SAMBA_UPLOAD_WAIT_PERIOD",
            os.environ.get("INGEST_WAIT_PERIOD", "60"),
        )
    )
    visit_id = os.environ.get("AIS_EDGE_SAMBA_UPLOAD_VISIT", "samba_upload")
    scan_dir_name = os.environ.get("AIS_EDGE_SAMBA_UPLOAD_SCAN", "1.SambaUpload")
    resource_name = os.environ.get("AIS_EDGE_SAMBA_UPLOAD_RESOURCE", "FILES")
    modality = os.environ.get("AIS_EDGE_SAMBA_UPLOAD_MODALITY", "MR")
    static_allowed_projects = {
        value.strip()
        for value in os.environ.get(
            "AIS_EDGE_SAMBA_UPLOAD_ALLOWED_PROJECTS",
            os.environ.get("AIS_EDGE_AUTO_IMPORT_ALLOWED_PROJECTS", ""),
        ).split(",")
        if value.strip()
    }

    state_dir = publish_dir / "__metadata__"
    state_path = state_dir / "samba-upload-state.json"
    dicom_projects_path = state_dir / "samba-dicom-projects.json"
    health_path = state_dir / "edge-ingest-samba-health.json"
    build_root = publish_dir / "__samba_build__"
    route_field = os.environ.get("AIS_EDGE_PATIENTID_ROUTING_FIELD", "PatientID")
    route_re = re.compile(r"^(?P<subject>[^@/]+)@(?P<group>[^/]+)/(?P<project>[^/]+)$")
    xnat_id_re = re.compile(r"[^a-zA-Z0-9_]+")

    def xnat_id(value, fallback="UNKNOWN"):
        value = xnat_id_re.sub("_", str(value or "")).strip("_")
        return value or fallback

    visit_id = xnat_id(visit_id, "samba_upload")

    def log(event, **fields):
        payload = {
            "ts": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "component": "samba-upload-stager",
            "event": event,
        }
        payload.update(fields)
        print(json.dumps(payload), flush=True)

    def option(name, default=None):
        for index, value in enumerate(argv):
            if value == name and index + 1 < len(argv):
                return argv[index + 1]
        return default

    def load_dicom_projects():
        if not dicom_projects_path.exists():
            return set()
        try:
            payload = json.loads(dicom_projects_path.read_text())
            values = payload.get("projects", []) if isinstance(payload, dict) else payload
            return {str(value) for value in values if str(value)}
        except Exception as exc:
            log("samba_dicom_projects_cache_reset", message=f"failed to read cache: {exc}")
            return set()

    def save_dicom_projects(projects):
        state_dir.mkdir(parents=True, exist_ok=True)
        tmp_path = dicom_projects_path.with_suffix(".tmp")
        payload = {
            "projects": sorted(projects),
            "updated": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        }
        tmp_path.write_text(json.dumps(payload, indent=2, sort_keys=True))
        tmp_path.replace(dicom_projects_path)

    def discover_dicom_projects():
        projects = load_dicom_projects()
        orthanc_url = option("--orthanc-url")
        if not orthanc_url:
            return projects

        session = requests.Session()
        parsed = urllib.parse.urlsplit(orthanc_url)
        if parsed.username or parsed.password:
            session.auth = (
                urllib.parse.unquote(parsed.username or ""),
                urllib.parse.unquote(parsed.password or ""),
            )
            netloc = parsed.hostname or ""
            if parsed.port:
                netloc = f"{netloc}:{parsed.port}"
            orthanc_url = urllib.parse.urlunsplit(
                (parsed.scheme, netloc, parsed.path.rstrip("/"), "", "")
            )
        else:
            orthanc_url = orthanc_url.rstrip("/")

        try:
            response = session.get(f"{orthanc_url}/studies?expand", timeout=30)
            response.raise_for_status()
            studies = response.json()
            discovered = set()
            for study in studies:
                if not study.get("Series"):
                    continue
                tags = {
                    **study.get("MainDicomTags", {}),
                    **study.get("PatientMainDicomTags", {}),
                }
                match = route_re.match(str(tags.get(route_field) or "").strip())
                if not match:
                    continue
                raw_project = match.group("project")
                discovered.update({raw_project, xnat_id(raw_project)})

            new_projects = sorted(discovered - projects)
            projects.update(discovered)
            save_dicom_projects(projects)
            if new_projects:
                log(
                    "samba_dicom_projects_admitted",
                    projects=new_projects,
                    admitted_project_count=len(projects),
                    orthanc_study_count=len(studies),
                )
        except Exception as exc:
            log(
                "samba_dicom_projects_refresh_failed",
                cached_project_count=len(projects),
                message=str(exc),
            )
        finally:
            session.close()

        return projects

    dicom_projects = discover_dicom_projects()
    allowed_projects = static_allowed_projects | dicom_projects

    def load_state():
        if not state_path.exists():
            return {}
        try:
            return json.loads(state_path.read_text())
        except Exception as exc:
            log("samba_state_reset", message=f"failed to read state: {exc}")
            return {}

    def save_state(state):
        state_dir.mkdir(parents=True, exist_ok=True)
        tmp_path = state_path.with_suffix(".tmp")
        tmp_path.write_text(json.dumps(state, indent=2, sort_keys=True))
        tmp_path.replace(state_path)

    def save_health(blocked_uploads, failed_uploads):
        state_dir.mkdir(parents=True, exist_ok=True)
        tmp_path = health_path.with_suffix(".tmp")
        payload = {
            "updated": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "component": "samba-upload-stager",
            "blocked_uploads": blocked_uploads,
            "failed_uploads": failed_uploads,
        }
        tmp_path.write_text(json.dumps(payload, indent=2, sort_keys=True))
        tmp_path.replace(health_path)

    def file_snapshot(subject_dir):
        total_bytes = 0
        files = 0
        latest_mtime_ns = subject_dir.stat().st_mtime_ns
        for root, dirnames, filenames in os.walk(subject_dir):
            dirnames[:] = [name for name in dirnames if not name.startswith(".")]
            for filename in filenames:
                if filename.startswith("."):
                    continue
                path = Path(root) / filename
                if not path.is_file():
                    continue
                stat = path.stat()
                files += 1
                total_bytes += stat.st_size
                latest_mtime_ns = max(latest_mtime_ns, stat.st_mtime_ns)
        if files == 0:
            return None
        return {
            "files": files,
            "bytes": total_bytes,
            "latest_mtime_ns": latest_mtime_ns,
        }

    def same_snapshot(prev, snap):
        return (
            prev
            and prev.get("files") == snap["files"]
            and prev.get("bytes") == snap["bytes"]
            and prev.get("latest_mtime_ns") == snap["latest_mtime_ns"]
        )

    def iter_subject_dirs():
        if not source_root.exists():
            log("samba_source_missing", source=str(source_root))
            return
        for group_dir in sorted(p for p in source_root.iterdir() if p.is_dir()):
            if group_dir.name.startswith("."):
                continue
            for project_dir in sorted(p for p in group_dir.iterdir() if p.is_dir()):
                if project_dir.name.startswith("."):
                    continue
                for subject_dir in sorted(p for p in project_dir.iterdir() if p.is_dir()):
                    if subject_dir.name.startswith("."):
                        continue
                    yield group_dir, project_dir, subject_dir

    def md5sum(path):
        digest = hashlib.md5()
        with path.open("rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()

    def write_manifest(resource_dir):
        checksums = {}
        for path in sorted(p for p in resource_dir.rglob("*") if p.is_file()):
            if path.name == "MANIFEST.json":
                continue
            checksums[path.relative_to(resource_dir).as_posix()] = md5sum(path)
        manifest = {"datatype": "generic/file-set", "checksums": checksums}
        (resource_dir / "MANIFEST.json").write_text(json.dumps(manifest, indent=2))

    def write_metadata(session_tmp, group, project, subject, archive_dest):
        metadata = {
            "Modality": modality,
            "Source": "samba-upload",
            "SourceGroup": group,
            "SourceProject": project,
            "SourceSubject": subject,
            "SourceArchive": str(archive_dest),
        }
        (session_tmp / "METADATA.yaml").write_text(json.dumps(metadata, indent=2))

    def unique_build_path(prefix):
        stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        path = build_root / f"{prefix}.{stamp}"
        counter = 1
        while path.exists():
            path = build_root / f"{prefix}.{stamp}.{counter}"
            counter += 1
        return path

    def unique_archive_path(group, project, subject):
        base_dir = archive_root / group / project
        path = base_dir / subject
        if not path.exists():
            return path
        stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        path = base_dir / f"{subject}.{stamp}"
        counter = 1
        while path.exists():
            path = base_dir / f"{subject}.{stamp}.{counter}"
            counter += 1
        return path

    def copy_child(src, dest):
        if src.is_dir():
            shutil.copytree(str(src), str(dest), copy_function=shutil.copy2)
        else:
            shutil.copy2(str(src), str(dest))

    def copy_subject_to_resource(source_tmp, resource_dir):
        for child in source_tmp.iterdir():
            copy_child(child, resource_dir / child.name)

    def restore_source(source_tmp, subject_dir):
        if source_tmp.exists() and not subject_dir.exists():
            subject_dir.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(source_tmp), str(subject_dir))

    def stage_subject(group_dir, project_dir, subject_dir, snap):
        group = group_dir.name
        raw_project = project_dir.name
        raw_subject = subject_dir.name
        project = xnat_id(raw_project)
        subject = xnat_id(raw_subject)

        if (
            static_allowed_projects
            and raw_project not in allowed_projects
            and project not in allowed_projects
        ):
            log(
                "samba_project_skipped",
                group=group,
                project=raw_project,
                subject=raw_subject,
                message=(
                    "project is neither in AIS_EDGE_SAMBA_UPLOAD_ALLOWED_PROJECTS "
                    "nor associated with routed DICOMs in Orthanc"
                ),
            )
            return False, "skipped"

        session_name = f"{project}.{subject}.{visit_id}"
        target_dir = publish_dir / session_name
        # Batches already queued for this session go first
        if target_dir.exists() or (publish_dir / "__queued__" / session_name).exists():
            log(
                "samba_stage_deferred",
                group=group,
                project=project,
                subject=subject,
                session=session_name,
                message="target session is still staged; waiting for s3-uploader",
            )
            return False, "pending"

        build_root.mkdir(parents=True, exist_ok=True)
        archive_dest = unique_archive_path(group, raw_project, raw_subject)
        source_tmp = unique_build_path(f"source.{project}.{subject}")
        session_tmp = unique_build_path(f"session.{session_name}")

        shutil.move(str(subject_dir), str(source_tmp))
        try:
            archive_dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(str(source_tmp), str(archive_dest), copy_function=shutil.copy2)

            resource_dir = session_tmp / scan_dir_name / resource_name
            resource_dir.mkdir(parents=True, exist_ok=True)
            copy_subject_to_resource(source_tmp, resource_dir)
            write_manifest(resource_dir)
            write_metadata(session_tmp, group, raw_project, raw_subject, archive_dest)
            session_tmp.replace(target_dir)
        except Exception:
            shutil.rmtree(session_tmp, ignore_errors=True)
            if archive_dest.exists():
                shutil.rmtree(archive_dest, ignore_errors=True)
            restore_source(source_tmp, subject_dir)
            raise
        else:
            shutil.rmtree(source_tmp)
            # Leave the (now empty) group/project directories in place so
            # uploaders keep a stable folder structure to drop data into.

        log(
            "samba_session_staged",
            group=group,
            project=project,
            subject=subject,
            session=session_name,
            files=snap["files"],
            bytes=snap["bytes"],
            source=str(source_root / group / raw_project / raw_subject),
            archive=str(archive_dest),
            target=str(target_dir),
        )
        return True, "staged"

    def main():
        publish_dir.mkdir(parents=True, exist_ok=True)
        state = load_state()
        next_state = {}
        now = time.time()
        scanned = 0
        staged = 0
        pending = 0
        skipped = 0
        blocked_uploads = []
        failed_uploads = []

        # Nothing is being staged yet, so a source found here was left by an
        # interrupted pass. It may be the only copy: report it, never touch it.
        for source_tmp in sorted(build_root.glob("source.*")):
            message = f"interrupted pickup needs manual recovery: {source_tmp}"
            log("samba_stage_interrupted", source=str(source_tmp), message=message)
            failed_uploads.append(
                {
                    "group": build_root.name,
                    "project": "interrupted",
                    "subject": source_tmp.name,
                    "message": message,
                }
            )

        for group_dir, project_dir, subject_dir in iter_subject_dirs() or []:
            snap = file_snapshot(subject_dir)
            if snap is None:
                continue
            scanned += 1
            key = "/".join(
                [
                    group_dir.name,
                    project_dir.name,
                    subject_dir.name,
                ]
            )
            previous = state.get(key)
            first_seen = previous.get("first_seen", now) if same_snapshot(previous, snap) else now
            age = now - first_seen
            if age < wait_period:
                pending += 1
                next_state[key] = {**snap, "first_seen": first_seen}
                continue

            try:
                was_staged, status = stage_subject(group_dir, project_dir, subject_dir, snap)
            except Exception as exc:
                skipped += 1
                next_state[key] = {**snap, "first_seen": first_seen}
                failed_uploads.append(
                    {
                        "group": group_dir.name,
                        "project": project_dir.name,
                        "subject": subject_dir.name,
                        "files": snap["files"],
                        "bytes": snap["bytes"],
                        "age_s": int(age),
                        "message": str(exc),
                    }
                )
                log(
                    "samba_stage_failed",
                    source=str(subject_dir),
                    message=str(exc),
                    traceback=traceback.format_exc(),
                )
                continue

            if was_staged:
                staged += 1
            elif status == "pending":
                pending += 1
                next_state[key] = {**snap, "first_seen": first_seen}
            else:
                skipped += 1
                next_state[key] = {**snap, "first_seen": first_seen}
                blocked_uploads.append(
                    {
                        "group": group_dir.name,
                        "project": project_dir.name,
                        "subject": subject_dir.name,
                        "files": snap["files"],
                        "bytes": snap["bytes"],
                        "age_s": int(age),
                        "reason": (
                            "project is neither statically allowed nor associated "
                            "with routed DICOMs in Orthanc"
                        ),
                    }
                )

        save_state(next_state)
        save_health(blocked_uploads, failed_uploads)
        if scanned or staged or pending or skipped:
            log(
                "samba_stage_summary",
                scanned=scanned,
                staged=staged,
                pending=pending,
                skipped=skipped,
            )

    main()
---
# Sort pod: REST-pulls instances from Orthanc, hardlinks the DICOM files
# from Orthanc's storage tree into staging. By default Orthanc is the
# repo-managed Service in this namespace, but deployments with an existing
# facility Orthanc can point ORTHANC_URL at that API and bind-mount the
# existing Orthanc storage into the DATA_HOST_PATH tree before bootstrap.
#
# Hardlink requires same filesystem, which is why the default managed
# Orthanc pod and this pod share the same /data hostPath. For an existing
# Orthanc, bind-mount or otherwise expose its storage under the same
# hostPath used for staging to avoid EXDEV hardlink failures.
#
# Label contract with Orthanc:
#   --orthanc-label xnat-ingest-ready   only consider instances with this label
#                                   (added by the Orthanc Lua label hook)
#   --orthanc-skip-label xnat-ingest-skip   skip instances already staged
#                                   (sort adds this label after hardlink)
apiVersion: apps/v1
kind: Deployment
metadata:
  name: xnat-ingest-sort
  namespace: xnat-ingest
  labels:
    app: xnat-ingest
    component: sort
spec:
  replicas: 1
  # A sorter rollout must never overlap old/new pods: both share the Orthanc
  # staging hostPath, labels, and re-import state file.
  strategy:
    type: Recreate
  selector:
    matchLabels:
      app: xnat-ingest
      component: sort
  template:
    metadata:
      annotations:
        ais-edge/auto-label-stability: "study-snapshot-reimport-monitor-v3"
      labels:
        app: xnat-ingest
        component: sort
    spec:
      # Time to finish the current pass, which may copy a large raw upload
      terminationGracePeriodSeconds: 3600
      {{#ONPREM_ONLY}}
      # Pod-level /etc/hosts so any in-pod tool can resolve the
      # management hostnames without external DNS. On cloud topology the
      # whole block is stripped — edges resolve via real public DNS.
      hostAliases:
        - ip: "{{MGMT_NODE_IP}}"
          hostnames:
            - "{{SEAWEEDFS_HOSTNAME}}"
            - "{{K0S_API_HOSTNAME}}"
            - "{{KONNECTIVITY_HOSTNAME}}"
            - "{{LOKI_HOSTNAME}}"
            - "{{GRAFANA_HOSTNAME}}"
      {{/ONPREM_ONLY}}
      containers:
        - name: sort
          # Default points at our fork on ghcr.io with the JSON-logging
          # patch. Override XNAT_INGEST_IMAGE in config/management.env to
          # switch (e.g. to upstream once merged).
          image: {{XNAT_INGEST_IMAGE}}
          command: ["/bin/sh", "/opt/ais-edge-sort-wrapper/sort-wrapper.sh"]
          args:
            - "--orthanc-url"
            - "{{ORTHANC_URL}}"
            - "--orthanc-storage-dir"
            - "{{ORTHANC_STORAGE_DIR}}"
{{ORTHANC_LABEL_ARGS}}
            - "--project-id"
            - "{{PROJECT_ID}}"
            - "--visit-field"
            - "AccessionNumber"
            - "generic/file-set"
            - "--visit-field"
            - "StudyID"
            - "generic/file-set"
            - "--wait-period"
            - "{{INGEST_WAIT_PERIOD}}"
          env:
            - name: AIS_LOG_FORMAT
              value: "json"
            - name: INGEST_LOOP_SECONDS
              value: "{{INGEST_LOOP_SECONDS}}"
            - name: AIS_EDGE_PATIENTID_ROUTING
              value: "{{EDGE_PATIENTID_PROJECT_ROUTING}}"
            - name: AIS_EDGE_PATIENTID_ROUTING_FIELD
              value: "{{EDGE_PATIENTID_PROJECT_ROUTING_FIELD}}"
            - name: AIS_EDGE_AUTO_IMPORT_UNLABELED
              value: "{{EDGE_AUTO_IMPORT_UNLABELED}}"
            - name: AIS_EDGE_AUTO_IMPORT_REQUIRE_ROUTING_MATCH
              value: "{{EDGE_AUTO_IMPORT_REQUIRE_ROUTING_MATCH}}"
            - name: AIS_EDGE_AUTO_IMPORT_BATCH_SIZE
              value: "{{EDGE_AUTO_IMPORT_BATCH_SIZE}}"
            - name: AIS_EDGE_AUTO_IMPORT_WAIT_PERIOD
              value: "{{EDGE_AUTO_IMPORT_WAIT_PERIOD}}"
            - name: AIS_EDGE_AUTO_IMPORT_ALLOWED_PROJECTS
              value: "{{EDGE_AUTO_IMPORT_ALLOWED_PROJECTS}}"
            - name: AIS_EDGE_SAMBA_UPLOAD_ENABLED
              value: "{{EDGE_SAMBA_UPLOAD_ENABLED}}"
            - name: AIS_EDGE_SAMBA_UPLOAD_WAIT_PERIOD
              value: "{{EDGE_SAMBA_UPLOAD_WAIT_PERIOD}}"
            - name: AIS_EDGE_SAMBA_UPLOAD_VISIT
              value: "{{EDGE_SAMBA_UPLOAD_VISIT}}"
            - name: AIS_EDGE_SAMBA_UPLOAD_SCAN
              value: "{{EDGE_SAMBA_UPLOAD_SCAN}}"
            - name: AIS_EDGE_SAMBA_UPLOAD_RESOURCE
              value: "{{EDGE_SAMBA_UPLOAD_RESOURCE}}"
            - name: AIS_EDGE_SAMBA_UPLOAD_MODALITY
              value: "{{EDGE_SAMBA_UPLOAD_MODALITY}}"
            - name: AIS_EDGE_SAMBA_UPLOAD_ALLOWED_PROJECTS
              value: "{{EDGE_SAMBA_UPLOAD_ALLOWED_PROJECTS}}"
          volumeMounts:
            - name: data
              mountPath: /data
            - name: samba-upload
              mountPath: /samba-xnat-upload
            - name: samba-upload-done
              mountPath: /samba-xnat-upload-done
            - name: sort-wrapper
              mountPath: /opt/ais-edge-sort-wrapper
              readOnly: true
      volumes:
        - name: data
          hostPath:
            path: {{EDGE_DATA_HOST_PATH}}
            type: DirectoryOrCreate
        - name: samba-upload
          hostPath:
            path: {{EDGE_SAMBA_UPLOAD_HOST_PATH}}
            type: DirectoryOrCreate
        - name: samba-upload-done
          hostPath:
            path: {{EDGE_SAMBA_UPLOAD_ARCHIVE_HOST_PATH}}
            type: DirectoryOrCreate
        - name: sort-wrapper
          configMap:
            name: xnat-ingest-sort-wrapper
---
# S3 uploader: watches /data/staging for completed sessions, mirrors them
# to SeaweedFS via the S3 API using `rclone copy`. rclone handles multipart
# upload, parallel chunks and checksums. It replaced the MinIO client (mc),
# whose project was archived and whose images were withdrawn in 2026.
#
# Phase 2:
#   - S3_ENDPOINT switched to https://{{SEAWEEDFS_HOSTNAME}} (port 443)
#   - The CA bundle Secret "ca-bundle" is mounted at /etc/ais-edge-ca and
#     added to SSL_CERT_DIR, so rclone trusts the seaweedfs-tls cert (issued
#     by ais-edge-ca-issuer) as well as the public roots
#   - hostAliases resolves the SNI hostname to MGMT_NODE_IP
apiVersion: apps/v1
kind: Deployment
metadata:
  name: s3-uploader
  namespace: xnat-ingest
  labels:
    app: xnat-ingest
    component: s3-uploader
spec:
  replicas: 1
  # Two uploaders must never work on the same batch
  strategy:
    type: Recreate
    rollingUpdate: null
  selector:
    matchLabels:
      app: xnat-ingest
      component: s3-uploader
  template:
    metadata:
      labels:
        app: xnat-ingest
        component: s3-uploader
    spec:
      {{#ONPREM_ONLY}}
      # Onprem-only: in onprem topology, edges have no DNS for the public
      # hostnames so we pin them to MGMT_NODE_IP via hostAliases. In cloud
      # topology this whole block is stripped — edges resolve via real
      # public DNS (e.g. nip.io or your own zone) to the LB VIP. Leaving
      # it in for a cloud install would pin the LB hostname to the mgmt
      # VM IP and silently break uploads.
      hostAliases:
        - ip: "{{MGMT_NODE_IP}}"
          hostnames:
            - "{{SEAWEEDFS_HOSTNAME}}"
            - "{{K0S_API_HOSTNAME}}"
            - "{{KONNECTIVITY_HOSTNAME}}"
            - "{{LOKI_HOSTNAME}}"
            - "{{GRAFANA_HOSTNAME}}"
      {{/ONPREM_ONLY}}
      containers:
        - name: uploader
          # Keep restarts independent of registry availability when cached.
          image: docker.io/rclone/rclone:1.76.1@sha256:62dae32d3bf7a5d665b6bdb184ae8a154f94a4ef3481de0172d9f25768166134
          imagePullPolicy: IfNotPresent
          env:
            - name: S3_ENDPOINT
              value: "https://{{SEAWEEDFS_HOSTNAME}}"
            - name: S3_BUCKET
              value: "{{S3_BUCKET}}"
            - name: EDGE_NAME
              value: "{{CLUSTER_NAME}}"
            - name: S3_UPLOAD_MAX_WORKERS
              value: "{{S3_UPLOAD_MAX_WORKERS}}"
            - name: S3_UPLOAD_LIMIT_UPLOAD
              value: "{{S3_UPLOAD_LIMIT_UPLOAD}}"
            # The rclone remote "edge" is defined entirely by environment.
            - name: RCLONE_CONFIG
              value: "/dev/null"
            - name: RCLONE_CONFIG_EDGE_TYPE
              value: "s3"
            - name: RCLONE_CONFIG_EDGE_PROVIDER
              value: "SeaweedFS"
            - name: RCLONE_CONFIG_EDGE_ENDPOINT
              value: "https://{{SEAWEEDFS_HOSTNAME}}"
            - name: RCLONE_CONFIG_EDGE_ACCESS_KEY_ID
              valueFrom:
                secretKeyRef:
                  name: s3-edge-credentials
                  key: access-key
            - name: RCLONE_CONFIG_EDGE_SECRET_ACCESS_KEY
              valueFrom:
                secretKeyRef:
                  name: s3-edge-credentials
                  key: secret-key
            # The edge key may not create buckets.
            - name: RCLONE_S3_NO_CHECK_BUCKET
              value: "true"
            # SeaweedFS 4.00 rejects CompleteMultipartUpload (InvalidPart) above
            # ~1000 parts. rclone enlarges the parts of big files to stay under
            # this count, so there is no fixed file size limit.
            - name: RCLONE_S3_MAX_UPLOAD_PARTS
              value: "900"
            - name: RCLONE_S3_CHUNK_SIZE
              value: "16Mi"
            # The nginx ingress throttles HTTP/2 uploads over a real network:
            # 15 MiB/s from rsl60, against about 70 MiB/s with HTTP/1.1.
            - name: RCLONE_DISABLE_HTTP2
              value: "true"
            - name: SSL_CERT_DIR
              value: "/etc/ssl/certs:/etc/ais-edge-ca"
          command: ["/bin/sh", "-c"]
          args:
            - |
              # Each meaningful pipeline event is emitted as one line of JSON
              # so the central log collector (Vector) can parse it without
              # regexes. Schema: {ts, component, edge, event, session?, ...}
              jlog() {
                # $1=event, $2=session (optional), $3=msg (optional), $4=extra-json (optional)
                printf '{"ts":"%s","component":"s3-uploader","edge":"%s","event":"%s","session":"%s","message":"%s"%s}\n' \
                  "$(date -Iseconds)" "${EDGE_NAME}" "$1" "${2:-}" "${3:-}" "${4:-}"
              }

              jlog startup "" "s3-uploader starting endpoint=${S3_ENDPOINT} bucket=${S3_BUCKET}"

              # The endpoint must answer before the loop starts. If it never does,
              # exit non-zero so Kubernetes restarts the pod. Retry a few times
              # first: DNS and pod startup races are not misconfiguration. Errors
              # go to stderr so a real failure shows up in the logs.
              # (The alias_* event names predate rclone; alerts match on them.)
              probe_remote() {
                rclone lsf "edge:${S3_BUCKET}/" --retries 1 --low-level-retries 1 >/dev/null
              }

              attempt=0
              until probe_remote; do
                attempt=$((attempt+1))
                if [ "$attempt" -ge 12 ]; then
                  jlog alias_failed "" "S3 endpoint probe failed after 12 attempts (60s) — refusing to start upload loop"
                  sleep 15
                  exit 1
                fi
                jlog alias_retrying "" "attempt $attempt/12 — DNS/endpoint not ready, retrying in 5s"
                sleep 5
              done
              jlog alias_configured "" "S3 endpoint and bucket probe OK"

              : "${S3_UPLOAD_MAX_WORKERS:=2}"
              : "${S3_UPLOAD_LIMIT_UPLOAD:=80MiB}"

              # Every failed attempt at a large file can leave its uploaded
              # parts on the central disk. Retrying each 30s cycle filled that
              # disk on 2026-12-24, so wait 5m, 30m, 2h, then 6h between
              # attempts. State is per pod: restart the pod to retry now.
              BACKOFF_DIR=/tmp/upload-backoff
              mkdir -p "$BACKOFF_DIR"

              backoff_read() {
                fails=0
                next_try=0
                if [ -f "${BACKOFF_DIR}/$1" ]; then
                  read -r fails next_try < "${BACKOFF_DIR}/$1" || true
                fi
              }

              backoff_after_failure() {
                backoff_read "$1"
                fails=$((fails + 1))
                case "$fails" in
                  1) delay=300 ;;
                  2) delay=1800 ;;
                  3) delay=7200 ;;
                  *) delay=21600 ;;
                esac
                echo "$fails $(( $(date +%s) + delay ))" > "${BACKOFF_DIR}/$1"
                jlog upload_backoff "$1" "attempt ${fails} failed; next attempt in ${delay}s" \
                  ",\"failures\":${fails},\"retry_in_s\":${delay}"
              }

              # Publish edge-side health in its own loop. A single raw upload
              # can keep rclone busy for many minutes, but health must keep
              # flowing while that transfer is active.
              publish_health_loop() {
                while true; do
                  for health_file in /data/staging/__metadata__/edge-ingest-*-health.json; do
                    [ -f "$health_file" ] || continue
                    health_name=${health_file##*/}
                    if ! rclone copyto --ignore-times "$health_file" \
                        "edge:${S3_BUCKET}/health/${EDGE_NAME}/${health_name}"; then
                      jlog health_publish_failed "" "failed to publish ${health_name}"
                    fi
                  done
                  sleep 30
                done
              }
              publish_health_loop &

              # Each staged session is one complete batch, placed by a single
              # rename. Moving it aside, also by rename, lets the sorter stage
              # the next batch of the same session without touching this one.
              # A batch left here by a restart is simply resumed.
              UPLOADING=/data/staging/__uploading__
              mkdir -p "$UPLOADING"
              # Uploaded batches whose deletion a restart interrupted
              rm -rf "$UPLOADING"/.done-*

              claim_sessions() {
                for staged_dir in /data/staging/*/; do
                  session_name=$(basename "$staged_dir")
                  # Skip internal directories
                  case "$session_name" in __*__|"*") continue ;; esac
                  # One batch per session at a time
                  [ -e "${UPLOADING}/${session_name}" ] && continue
                  rm -f "${UPLOADING}/.started-${session_name}"
                  mv "${staged_dir%/}" "${UPLOADING}/${session_name}" \
                    || jlog claim_failed "$session_name" "could not move the session aside; will retry"
                done
              }

              # Succeeds when it is safe to write to the session's incoming prefix.
              # The central side moves or deletes a finished batch file by file,
              # so a new batch may start only once the prefix has been empty for
              # a minute. After that the prefix belongs to this batch, and what
              # a failed attempt left there may be completed.
              # Returns 1 to wait, 2 if the remote state is unknown.
              prefix_ready() {
                started="${UPLOADING}/.started-$1"
                seen_empty="${BACKOFF_DIR}/.empty-$1"
                listing=$(rclone lsf -R --files-only "$2" --retries 1 --low-level-retries 1) || return 2
                if [ -e "$started" ]; then
                  # Published, but the reply was lost
                  printf '%s\n' "$listing" | grep -qxF .upload_complete && return 1
                  return 0
                fi
                if [ -n "$listing" ]; then rm -f "$seen_empty"; return 1; fi
                now=$(date +%s)
                [ -e "$seen_empty" ] || echo "$now" > "$seen_empty"
                [ $((now - $(cat "$seen_empty"))) -ge 60 ] || return 3
                : > "$started" || return 2
                rm -f "$seen_empty"
              }

              while true; do
                claim_sessions
                for session_dir in "$UPLOADING"/*/; do
                  session_name=$(basename "$session_dir")
                  [ "$session_name" = "*" ] && continue

                  backoff_read "$session_name"
                  [ "$(date +%s)" -lt "$next_try" ] && continue

                  incoming_target="edge:${S3_BUCKET}/incoming/${EDGE_NAME}/${session_name}/"

                  prefix_ready "$session_name" "$incoming_target"
                  case $? in
                    0) ;;
                    1) jlog upload_waiting "$session_name" "an earlier batch is still in incoming/"
                       echo "$fails $(( $(date +%s) + 120 ))" > "${BACKOFF_DIR}/${session_name}"
                       continue ;;
                    3) continue ;;
                    *) jlog upload_skipped "$session_name" "S3 endpoint probe failed — preserving staged data for next retry"
                       continue ;;
                  esac

                  # rclone skips sockets, pipes and devices without an error, and
                  # they would then be deleted. Broken links are caught here too.
                  # If the tree cannot be read completely, keep it as well.
                  unsupported=$(find -L "$session_dir" ! -type f ! -type d) \
                    || unsupported="unreadable entry ${unsupported}"
                  if [ -n "$unsupported" ]; then
                    jlog upload_failed "$session_name" "session contains an unsupported or unreadable file or a broken link; preserving staged data"
                    echo "unsupported entry: $unsupported" >&2
                    backoff_after_failure "$session_name"
                    continue
                  fi

                  # du -sb prints "<bytes><tab><path>"; keep just the number.
                  bytes_raw=$(du -sb "$session_dir" 2>/dev/null)
                  bytes=${bytes_raw%%[[:space:]]*}
                  bytes=${bytes:-0}
                  # `files` is the total count of S3 objects uploaded for this
                  # session (DICOMs + the auto-generated MANIFEST.json + any
                  # other per-session metadata). `dicoms` is the subset that
                  # are DICOM image files (.dcm / .DCM). Both fields are
                  # exposed in the event so dashboard / alert authors can
                  # pick the right one — "DICOMs received" should query
                  # dicoms; "S3 objects written" should query files.
                  #
                  files=$(find "$session_dir" ! -type d | wc -l)
                  dicoms=$(find "$session_dir" ! -type d \( -name '*.dcm' -o -name '*.DCM' \) | wc -l)
                  jlog upload_started "$session_name" "" ",\"bytes\":${bytes},\"files\":${files},\"dicoms\":${dicoms}"

                  start_ts=$(date +%s)

                  # rclone copy never deletes at the destination. Files already
                  # uploaded are skipped on a retry if their checksum matches; a
                  # partly uploaded file starts again. rclone check then confirms
                  # that every file is there before anything is deleted here.
                  # --use-json-log emits one JSON line per object transferred,
                  # indexed by Vector alongside our own events.
                  # --copy-links: by default rclone skips symlinks and still
                  # exits 0, and the staged copy would then be deleted.
                  # --retries 1: the backoff above decides when to try again.
                  #
                  # Upload to an incoming prefix first. The management-side
                  # xnat-ingest-upload pod watches only staged/, so it cannot
                  # import a half-uploaded session. Once the copy succeeds,
                  # publish a .upload_complete marker object; the central
                  # wrapper promotes incoming/ -> staged/ with a SeaweedFS
                  # filer metadata-only move (no second byte copy through the
                  # central disk) and sweeps the marker out of staged/.
                  if rclone copy --checksum --copy-links --retries 1 \
                      --use-json-log --log-level INFO --stats 5m \
                      --transfers "${S3_UPLOAD_MAX_WORKERS}" \
                      --bwlimit "${S3_UPLOAD_LIMIT_UPLOAD}" \
                      "$session_dir" "$incoming_target" \
                    && rclone check --one-way --size-only --copy-links --retries 1 \
                      "$session_dir" "$incoming_target"; then
                    if printf 'complete' | rclone rcat "${incoming_target}.upload_complete"; then
                      duration=$(( $(date +%s) - start_ts ))
                      jlog upload_completed "$session_name" "" \
                        ",\"bytes\":${bytes:-0},\"files\":${files:-0},\"dicoms\":${dicoms:-0},\"duration_s\":${duration}"
                      # Rename first: a half-deleted batch must never be resumed
                      mv "${session_dir%/}" "${UPLOADING}/.done-${session_name}" \
                        && rm -f "${UPLOADING}/.started-${session_name}" \
                        && rm -rf "${UPLOADING}/.done-${session_name}"
                      rm -f "${BACKOFF_DIR}/${session_name}"
                    else
                      duration=$(( $(date +%s) - start_ts ))
                      jlog upload_failed "$session_name" "completion marker publish failed; preserving staged data for next retry" \
                        ",\"bytes\":${bytes:-0},\"files\":${files:-0},\"dicoms\":${dicoms:-0},\"duration_s\":${duration}"
                      backoff_after_failure "$session_name"
                    fi
                  else
                    duration=$(( $(date +%s) - start_ts ))
                    jlog upload_failed "$session_name" "rclone copy or check failed; will retry after backoff" \
                      ",\"bytes\":${bytes:-0},\"files\":${files:-0},\"dicoms\":${dicoms:-0},\"duration_s\":${duration}"
                    backoff_after_failure "$session_name"
                  fi
                done

                sleep 30
              done
          volumeMounts:
            - name: data
              mountPath: /data
            # Listed in SSL_CERT_DIR as additional trust roots
            - name: ca-bundle
              mountPath: /etc/ais-edge-ca
              readOnly: true
      volumes:
        - name: data
          hostPath:
            path: {{EDGE_DATA_HOST_PATH}}
            type: DirectoryOrCreate
        - name: ca-bundle
          secret:
            secretName: ca-bundle
            optional: true
