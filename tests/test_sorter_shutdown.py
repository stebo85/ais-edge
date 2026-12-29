"""The sorter finishes its pass before stopping and reports interrupted Samba pickups."""

import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest

TEMPLATE = Path(__file__).resolve().parents[1] / 'manifests/02-edge/xnat-ingest.yaml.tpl'


def script(name):
    lines = TEMPLATE.read_text().split(f'  {name}: |\n', 1)[1].splitlines(True)
    body = []
    for line in lines:
        if line.strip() and not line.startswith('    '):
            break
        body.append(line)
    return textwrap.dedent(''.join(body))


class SorterShutdownTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / 'staging').mkdir()

    def stop_during(self, step_seconds):
        """Send TERM while the Samba step runs (or, with 0, while sleeping)."""
        log = self.root / 'steps'
        fake = self.root / 'bin'
        fake.mkdir()
        (fake / 'python3').write_text(
            f'#!/bin/sh\ncase "$1" in *samba*) echo start >> {log}; sleep {step_seconds}; '
            f'echo end >> {log};; esac\n')
        (fake / 'xnat-ingest').write_text(f'#!/bin/sh\necho sort >> {log}\n')
        for path in fake.iterdir():
            path.chmod(0o755)
        text = script('sort-wrapper.sh').replace('/data/staging', str(self.root / 'staging'))
        # A file, not a pipe: the interrupted sleep would keep a pipe open.
        # In the pod it dies with the shell, which is process 1.
        output = open(self.root / 'output', 'w+')
        self.addCleanup(output.close)
        process = subprocess.Popen(['sh', '-c', text], stdout=output,
                                   env={**os.environ, 'PATH': f'{fake}:{os.environ["PATH"]}'})
        self.addCleanup(process.kill)
        wanted = 'start' if step_seconds else 'sort'
        deadline = time.time() + 10
        while not (log.exists() and wanted in log.read_text()):
            self.assertLess(time.time(), deadline)
            time.sleep(0.05)
        time.sleep(0.3)
        process.send_signal(signal.SIGTERM)
        self.assertEqual(process.wait(timeout=10), 0)
        output.seek(0)
        self.assertIn('stopped after a complete pass', output.read())
        return log.read_text().split()

    def test_running_pickup_is_finished(self):
        self.assertEqual(self.stop_during(1), ['start', 'end', 'sort'])

    def test_idle_sorter_stops_at_once(self):
        self.assertEqual(self.stop_during(0), ['start', 'end', 'sort'])

    def test_interrupted_pickup_is_reported_and_kept(self):
        staging, share = self.root / 'staging', self.root / 'share'
        share.mkdir()
        left = staging / '__samba_build__/source.p.s.20261229T000000Z'
        left.mkdir(parents=True)
        (left / 'raw.dat').write_text('only copy')
        stubs = self.root / 'stubs'
        stubs.mkdir()
        (stubs / 'requests.py').touch()
        run = subprocess.run(
            [sys.executable, '-c', script('stage-samba-uploads.py'), str(share), str(staging),
             str(self.root / 'done')], capture_output=True, text=True,
            env={**os.environ, 'PYTHONPATH': str(stubs), 'AIS_EDGE_SAMBA_UPLOAD_ENABLED': '1'})
        self.assertEqual(run.returncode, 0, run.stderr)
        health = [json.loads(p.read_text()) for p in staging.rglob('*health.json')]
        self.assertIn(str(left), health[0]['failed_uploads'][0]['message'], run.stdout)
        self.assertEqual((left / 'raw.dat').read_text(), 'only copy')


if __name__ == '__main__':
    unittest.main()
