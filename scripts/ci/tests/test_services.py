"""Exercise the real startup script without creating external resources."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / 'services.sh'
FAKES = r'''
fake_runtime() {
  printf '%s\n' "$*" >> "$CALLS"
  case "$1" in
    network) [[ $2 != inspect ]];;
    inspect)
      if [[ $* == *State.Running* ]]; then
        if [[ $FAIL_MODE == exited ]]; then printf 'false\n'; else printf 'true\n'; fi
      else return 1; fi;;
    logs) printf 'FATAL service startup diagnostic\n';;
    exec)
      if [[ $2 == *"-$FAIL_SERVICE" && $FAIL_SERVICE != minio && $FAIL_MODE != none ]]; then
        printf 'probe unavailable\n' >&2; return 1
      fi;;
  esac
}
fake_python() {
  if [[ $* == *urllib.request* ]]; then
    if [[ $FAIL_MODE == recovering ]]; then
      if [[ ! -e $PROBED ]]; then
        touch "$PROBED"; printf 'starting\n' >&2; return 1
      fi
      return 0
    fi
    if [[ $FAIL_SERVICE == minio && $FAIL_MODE != none ]]; then
      printf 'Connection refused\n' >&2; return 1
    fi
  elif [[ $* == *secrets.token_hex* ]]; then
    printf 'test-private-secret\n'
  fi
}
sleep() { printf 'retry\n' >> "$SLEEPS"; }
export -f fake_runtime fake_python sleep
'''


class ServiceStartup(unittest.TestCase):
    def run_startup(self, mode='none', service='minio'):
        with tempfile.TemporaryDirectory(prefix='cad-ci-services-') as directory:
            root = Path(directory)
            script = root / 'scripts/ci/services.sh'
            script.parent.mkdir(parents=True)
            (root / 'backend').mkdir()
            script.write_text(SCRIPT.read_text(), encoding='utf-8', newline='\n')
            bootstrap = root / 'bootstrap.sh'
            bootstrap.write_text(FAKES, encoding='utf-8', newline='\n')
            calls = root / 'calls'
            sleeps = root / 'sleeps'
            envfile = root / 'services.env'
            environment = dict(
                os.environ, BASH_ENV=bootstrap.as_posix(), SANDBOX_COMMAND='fake_runtime',
                CAD_CI_PYTHON='fake_python', CAD_CI_SCOPE='cad-ci-service-test',
                CAD_CI_ENV_FILE=envfile.as_posix(), CAD_CI_OBJECT_STORE_IMAGE='verified-minio',
                SANDBOX_IMAGE='verified-sandbox', CALLS=calls.as_posix(), SLEEPS=sleeps.as_posix(),
                PROBED=(root / 'probed').as_posix(),
                FAIL_MODE=mode, FAIL_SERVICE=service, GITHUB_ENV='', GITHUB_ACTIONS='false',
            )
            result = subprocess.run([shutil.which('bash'), script.as_posix(), 'up'], env=environment,
                                    text=True, capture_output=True, timeout=20)
            self.assertTrue(calls.exists(), result.stdout + result.stderr)
            return result, calls.read_text(), sleeps.read_text() if sleeps.exists() else '', envfile.exists()

    def test_minio_console_port_is_fixed_without_host_publication(self):
        result, calls, _, ready = self.run_startup()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        command = next(line for line in calls.splitlines() if 'run -d --name cad-ci-service-test-minio' in line)
        self.assertIn('server /data --console-address :9001', command)
        self.assertNotIn(':9001:9001', command)
        self.assertTrue(ready)

    def test_exited_service_reports_logs_and_stops_before_publishing_environment(self):
        for service in ('postgres', 'minio', 'temporal'):
            with self.subTest(service=service):
                result, calls, sleeps, ready = self.run_startup('exited', service)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('FATAL service startup diagnostic', result.stderr)
                self.assertIn('cad-ci-service-test-' + service, result.stderr)
                self.assertEqual(sleeps, '')
                self.assertFalse(ready)
                self.assertNotIn('test-private-secret', result.stderr)
                self.assertNotIn('createdb', calls)

    def test_running_but_unhealthy_service_times_out_with_last_probe_error(self):
        result, _, sleeps, ready = self.run_startup('unhealthy')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Connection refused', result.stderr)
        self.assertIn('FATAL service startup diagnostic', result.stderr)
        self.assertEqual(len(sleeps.splitlines()), 59)
        self.assertFalse(ready)

    def test_transient_startup_failure_can_recover(self):
        result, _, sleeps, ready = self.run_startup('recovering')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(len(sleeps.splitlines()), 1)
        self.assertTrue(ready)
        self.assertNotIn('FATAL', result.stderr)
