"""Start the real tunnel binary with the Dockerfile CMD, without external access."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.request import urlopen

import pytest

TUNNEL_CLIENT = shutil.which('tunnel-client')
pytestmark = pytest.mark.skipif(os.name == 'nt' or not TUNNEL_CLIENT, reason='Linux tunnel image required')


@pytest.mark.parametrize('events', [False, True])
def test_dockerfile_command_starts_tunnel_health_listener(tmp_path, events):
    dockerfile = Path(__file__).resolve().parents[1] / 'Dockerfile'
    # Read the production command, so the test catches incompatible flag pairs.
    command = next(json.loads(line[4:]) for line in dockerfile.read_text().splitlines() if line.startswith('CMD '))
    health_url = tmp_path / 'health.url'
    command.extend(['--health.listen-addr', '127.0.0.1:0', '--health.url-file', str(health_url)])
    env = {
        'PATH': os.environ['PATH'], 'HOME': str(tmp_path), 'PYTHONDONTWRITEBYTECODE': '1',
        'CONTROL_PLANE_API_KEY': 'synthetic-startup-test-key',
        'CONTROL_PLANE_TUNNEL_ID': 'tunnel_0123456789abcdef0123456789abcdef',
        # No OpenAI connection, even if the tests are run with network enabled.
        'CONTROL_PLANE_BASE_URL': 'https://127.0.0.1:1',
        'IMAP_EVENTS_ENABLED': '1' if events else '0',
        'IMAP_EVENT_STATE_DIR': str(tmp_path),
        'IMAP_HOST': 'imap.example.com', 'IMAP_USERNAME': 'synthetic', 'IMAP_PASSWORD': 'synthetic',
    }
    log_path = tmp_path / 'tunnel.log'
    with log_path.open('w') as log:
        process = subprocess.Popen([sys.executable, '-m', 'imap_mcp.runtime', *command],
                                   env=env, stdout=log, stderr=subprocess.STDOUT)
        try:
            deadline = time.monotonic() + 10
            while process.poll() is None and time.monotonic() < deadline:
                if health_url.exists():
                    address = health_url.read_text().strip()
                    assert address.startswith('http://127.0.0.1:')
                    try:
                        with urlopen(address + '/healthz', timeout=1) as response:
                            assert response.status == 200
                        if events:
                            with pytest.raises(HTTPError) as error:
                                urlopen('http://127.0.0.1:8787/mcp', timeout=1)
                            assert error.value.code == 401
                        assert process.poll() is None
                        return
                    except (URLError, TimeoutError):
                        pass
                time.sleep(0.05)
            pytest.fail('Production tunnel command did not start: ' + log_path.read_text())
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
