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
    def run_loop(self, failing_mirrors, seconds, prepare=None, hook="", listing="exit 0", check="exit 0", find=None):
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
"lsf -R"*) {listing};;
rcat*) cat >/dev/null; echo "$2" >> "$ROOT/markers";;
esac""",
            }
            if find:
                stubs["find"] = find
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
            remaining += [p.name for p in (staging / "__uploading__").iterdir()
                          if not p.name.startswith(".started-")]
            return [(int(t), s) for t, s in calls], sorted(remaining), result.stdout

    def test_waits_grow_and_other_sessions_continue(self):
        calls, remaining, out = self.run_loop(failing_mirrors=99, seconds=10000)
        self.assertEqual(self.stderr, "")
        self.assertEqual([t for t, s in calls if s == "bad"], [60, 360, 2160, 9360])
        self.assertEqual([t for t, s in calls if s == "good"], [60])
        self.assertEqual(remaining, ["bad"])
        self.assertIn('"failures":4,"retry_in_s":21600', out)

    def test_recovers_after_failure(self):
        calls, remaining, _ = self.run_loop(failing_mirrors=1, seconds=1000)
        self.assertEqual([t for t, s in calls if s == "bad"], [60, 360])
        self.assertEqual(remaining, [])

    def test_batch_staged_during_upload_is_kept_and_uploaded(self):
        late = ('[ -e "$ROOT/once" ] || { mkdir "$ROOT/staging/good"; '
                'echo new > "$ROOT/staging/good/late"; }; touch "$ROOT/once"')
        calls, remaining, out = self.run_loop(failing_mirrors=0, seconds=400, hook=late)
        self.assertEqual([s for _, s in calls].count("good"), 2)
        self.assertEqual(remaining, [])

    def test_prefix_must_stay_empty_for_a_minute(self):
        calls, _, _ = self.run_loop(0, 100)
        self.assertEqual([t for t, _ in calls], [60, 60])

    def test_waits_for_unpromoted_batch(self):
        calls, remaining, out = self.run_loop(0, 100, listing="echo a; echo .upload_complete")
        self.assertEqual((calls, remaining), ([], ["bad", "good"]))
        self.assertIn("upload_waiting", out)

    def test_unknown_remote_state_uploads_nothing(self):
        calls, remaining, _ = self.run_loop(0, 100, listing="exit 1")
        self.assertEqual((calls, remaining), ([], ["bad", "good"]))

    def test_leftover_objects_block_a_new_batch(self):
        # The central side may still be moving or deleting the earlier batch.
        calls, remaining, _ = self.run_loop(0, 300, listing="echo scans/1.dcm")
        self.assertEqual((calls, remaining), ([], ["bad", "good"]))

    def test_unreadable_tree_is_not_deleted(self):
        calls, remaining, _ = self.run_loop(0, 100, find="exit 1")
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
