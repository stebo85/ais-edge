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
    def run_loop(self, failing_mirrors, seconds):
        """Return (mirror attempts as (time, session), remaining sessions, stdout)."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("bad", "good"):
                (root / "staging" / name).mkdir(parents=True)
                (root / "staging" / name / "file").write_text("x")
            (root / "clock").write_text("0")
            (root / "left").write_text(str(failing_mirrors))
            bin_dir = root / "bin"
            bin_dir.mkdir()
            stubs = {
                "date": 'case "$1" in +%s) cat "$ROOT/clock";; *) echo now;; esac',
                "sleep": 'now=$(( $(cat "$ROOT/clock") + $1 )); echo $now > "$ROOT/clock"\n'
                         '[ $now -lt "$LIMIT" ] || kill $PPID',
                "mc": 'case "$*" in\n'
                      '*mirror*staging/bad/*) echo "$(cat "$ROOT/clock") bad" >> "$ROOT/calls"\n'
                      '  left=$(cat "$ROOT/left"); [ "$left" -eq 0 ] && exit 0\n'
                      '  echo $((left - 1)) > "$ROOT/left"; exit 1;;\n'
                      '*mirror*) echo "$(cat "$ROOT/clock") good" >> "$ROOT/calls";;\n'
                      'pipe*) cat >/dev/null;;\nesac',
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
            self.assertEqual(result.stderr, "")
            calls = [line.split() for line in (root / "calls").read_text().splitlines()]
            return ([(int(t), s) for t, s in calls],
                    sorted(p.name for p in (root / "staging").iterdir()), result.stdout)

    def test_waits_grow_and_other_sessions_continue(self):
        calls, remaining, out = self.run_loop(failing_mirrors=99, seconds=10000)
        self.assertEqual([t for t, s in calls if s == "bad"], [0, 300, 2100, 9300])
        self.assertEqual([t for t, s in calls if s == "good"], [0])
        self.assertEqual(remaining, ["bad"])
        self.assertIn('"failures":4,"retry_in_s":21600', out)

    def test_recovers_after_failure(self):
        calls, remaining, _ = self.run_loop(failing_mirrors=1, seconds=1000)
        self.assertEqual([t for t, s in calls if s == "bad"], [0, 300])
        self.assertEqual(remaining, [])


if __name__ == "__main__":
    unittest.main()
