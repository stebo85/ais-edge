"""Run the edge s3-uploader loop against stub commands and a fake clock."""

import os
import re
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

TEMPLATE = Path(__file__).parents[1] / "manifests/02-edge/xnat-ingest.yaml.tpl"


def uploader_script():
    text = TEMPLATE.read_text()
    text = text[text.index("name: s3-uploader\n"):]
    match = re.search(r"          args:\n            - \|\n(.*?)\n          volumeMounts:", text, re.S)
    return textwrap.dedent(match.group(1))


class UploaderBackoffTest(unittest.TestCase):
    def run_loop(self, failing_mirrors, seconds, prepare=None, hook="", listing="exit 3", check="exit 0"):
        """Return (copy attempts as (time, session), remaining sessions, stdout).

        hook runs inside every rclone copy; listing answers rclone lsf on a session.
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("bad", "good"):
                (root / "staging" / name).mkdir(parents=True)
                (root / "staging" / name / "file").write_text("x")
            if prepare:
                prepare(root / "staging")
            for path in (root / "staging").rglob("*"):
                if path.is_dir() and not path.name.startswith("fresh"):
                    os.utime(path, (1, 1))
            (root / "clock").write_text("0")
            (root / "left").write_text(str(failing_mirrors))
            bin_dir = root / "bin"
            bin_dir.mkdir()
            stubs = {
                "date": 'case "$1" in +%s) cat "$ROOT/clock";; *) echo now;; esac',
                "sleep": 'now=$(( $(cat "$ROOT/clock") + $1 )); echo $now > "$ROOT/clock"\n'
                         '[ $now -lt "$LIMIT" ] || kill $PPID',
                "rclone": f"""case "$*" in
copy*__uploading__/bad/*) echo "$(cat "$ROOT/clock") bad" >> "$ROOT/calls"
  {hook}
  left=$(cat "$ROOT/left"); [ "$left" -eq 0 ] && exit 0
  echo $((left - 1)) > "$ROOT/left"; exit 1;;
copy*) name=${{*%/ edge:*}}; echo "$(cat "$ROOT/clock") ${{name##*/}}" >> "$ROOT/calls"
  {hook};;
check*) {check};;
"lsf edge:b/ "*) ;;
lsf*) {listing};;
rcat*) cat >/dev/null; echo "$2" >> "$ROOT/markers";;
esac""",
            }
            for name, body in stubs.items():
                path = bin_dir / name
                path.write_text(f"#!/bin/sh\n{body}\n")
                path.chmod(0o755)
            script = uploader_script()
            for old, new in (
                ("/data/staging", f"{root}/staging"),
                ("/tmp/upload-backoff", f"{root}/backoff"),
                ("publish_health_loop &\n", "\n"),
            ):
                self.assertIn(old, script)
                script = script.replace(old, new)
            env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}", ROOT=tmp,
                       LIMIT=str(seconds), S3_ENDPOINT="x", S3_BUCKET="b", EDGE_NAME="e",
                       S3_ACCESS_KEY="k", S3_SECRET_KEY="s")
            result = subprocess.run(["sh", "-c", script], env=env, text=True,
                                    capture_output=True, timeout=60)
            self.stderr = result.stderr
            log = root / "calls"
            calls = [line.split() for line in log.read_text().splitlines()] if log.exists() else []
            staging = root / "staging"
            remaining = [p.name for p in staging.iterdir() if p.name != "__uploading__"]
            remaining += [p.name for p in (staging / "__uploading__").iterdir()]
            return [(int(t), s) for t, s in calls], sorted(remaining), result.stdout

    def test_waits_grow_and_other_sessions_continue(self):
        calls, remaining, out = self.run_loop(failing_mirrors=99, seconds=10000)
        self.assertEqual(self.stderr, "")
        self.assertEqual([t for t, s in calls if s == "bad"], [0, 300, 2100, 9300])
        self.assertEqual([t for t, s in calls if s == "good"], [0])
        self.assertEqual(remaining, ["bad"])
        self.assertIn('"failures":4,"retry_in_s":21600', out)

    def test_recovers_after_failure(self):
        calls, remaining, _ = self.run_loop(failing_mirrors=1, seconds=1000)
        self.assertEqual([t for t, s in calls if s == "bad"], [0, 300])
        self.assertEqual(remaining, [])

    def test_files_arriving_during_upload_are_kept(self):
        late = 'mkdir -p "$ROOT/staging/good"; [ -e "$ROOT/once" ] || echo new > "$ROOT/staging/good/late"; touch "$ROOT/once"'
        calls, remaining, _ = self.run_loop(failing_mirrors=0, seconds=60, hook=late)
        # The late file forms a new batch, which is still settling.
        self.assertIn("good", remaining)

    def test_unsettled_session_is_not_claimed(self):
        calls, remaining, _ = self.run_loop(
            0, 100, prepare=lambda s: (s / "merging" / "fresh").mkdir(parents=True))
        self.assertNotIn("merging", [s for _, s in calls])
        self.assertIn("merging", remaining)

    def test_waits_for_unpromoted_batch(self):
        calls, remaining, out = self.run_loop(0, 100, listing="echo a; echo .upload_complete")
        self.assertEqual((calls, remaining), ([], ["bad", "good"]))
        self.assertIn("upload_waiting", out)

    def test_unknown_remote_state_uploads_nothing(self):
        calls, remaining, _ = self.run_loop(0, 100, listing="exit 1")
        self.assertEqual((calls, remaining), ([], ["bad", "good"]))

    def test_failed_check_keeps_data(self):
        _, remaining, out = self.run_loop(0, 100, check="exit 1")
        self.assertEqual(remaining, ["bad", "good"])
        self.assertNotIn("upload_completed", out)

    def test_unsupported_entries_are_not_deleted(self):
        def prepare(staging):
            os.mkfifo(staging / "good" / "pipe")
            (staging / "bad" / "broken").symlink_to("/nonexistent")
        calls, remaining, _ = self.run_loop(0, 100, prepare=prepare)
        self.assertEqual((calls, remaining), ([], ["bad", "good"]))
        self.assertIn("unsupported entry", self.stderr)

    def test_restart_resumes_batch_and_clears_finished_one(self):
        def prepare(staging):
            (staging / "__uploading__").mkdir()
            (staging / "good").rename(staging / "__uploading__" / "good")
            (staging / "__uploading__" / ".done-old").mkdir()
        calls, remaining, _ = self.run_loop(0, 100, prepare=prepare)
        self.assertEqual(sorted(s for _, s in calls), ["bad", "good"])
        self.assertEqual(remaining, [])


if __name__ == "__main__":
    unittest.main()
