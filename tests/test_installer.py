"""Exercise the Linux installer with a fake Docker CLI; never contact a service."""
import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest

pytestmark = pytest.mark.skipif(os.name == 'nt' or not shutil.which('bash'), reason='Linux/Bash installer')
ROOT = Path(__file__).resolve().parents[1]
TUNNEL = 'tunnel_0123456789abcdef0123456789abcdef'
PASSWORD = r'''synthetic $HOME $(touch PWNED) " ' \ # ! password'''
KEY = 'synthetic-runtime-key'


@pytest.fixture
def installer(tmp_path):
    # Copy to a path containing spaces; invoke from a different working directory.
    project = tmp_path / 'project with spaces'
    project.mkdir()
    shutil.copy(ROOT / 'install.sh', project / 'install.sh')
    shutil.copy(ROOT / 'compose.yaml', project / 'compose.yaml')
    (project / '.env').write_text('must remain untouched\n')
    calls = tmp_path / 'calls.jsonl'
    bindir = tmp_path / 'bin'
    bindir.mkdir()
    fake = bindir / 'docker'
    fake.write_text('''#!/usr/bin/env python3
import json, os, sys
with open(os.environ['FAKE_CALLS'], 'a') as log:
    log.write(json.dumps({'args': sys.argv[1:], 'env': {k: os.environ.get(k) for k in (
        'IMAP_HOST', 'IMAP_PORT', 'IMAP_USERNAME', 'IMAP_PASSWORD', 'IMAP_TIMEOUT',
        'CONTROL_PLANE_TUNNEL_ID', 'CONTROL_PLANE_API_KEY', 'COMPOSE_DISABLE_ENV_FILE')}}) + '\\n')
if os.environ.get('FAKE_FAILURE') in sys.argv[1:]:
    sys.exit(1)
''')
    fake.chmod(0o700)
    env = {k: v for k, v in os.environ.items() if not k.startswith(('IMAP_', 'CONTROL_PLANE_', 'COMPOSE_'))}
    env.update(PATH=f'{bindir}{os.pathsep}{env.get("PATH", "")}', FAKE_CALLS=str(calls))

    def run(action='install', answers=None, extra_env=None):
        result = subprocess.run(['bash', str(project / 'install.sh'), action],
                                input=answers if answers is not None else '', text=True,
                                capture_output=True, cwd=tmp_path, env=env | (extra_env or {}), timeout=15)
        records = [json.loads(line) for line in calls.read_text().splitlines()] if calls.exists() else []
        assert (project / '.env').read_text() == 'must remain untouched\n'
        assert not (tmp_path / 'PWNED').exists()
        assert set(p.name for p in project.iterdir()) == {'install.sh', 'compose.yaml', '.env'}
        return result, records, project
    return run


def answers(host='imap.example.com', port='', password=PASSWORD, timeout='', tunnel=TUNNEL):
    return '\n'.join([host, port, 'test-user', password, timeout, tunnel, KEY, ''])


def compose_calls(records):
    return [r for r in records if r['args'][0] == 'compose' and '--project-directory' in r['args']]


def test_install_exports_exact_values_without_files_or_shell_evaluation(installer):
    result, records, project = installer(answers=answers())
    assert result.returncode == 0, result.stderr
    operations = compose_calls(records)
    assert len(operations) == 5  # config, build, doctor, up, ps
    for record in operations:
        assert record['env']['IMAP_PASSWORD'] == PASSWORD
        assert record['env']['CONTROL_PLANE_API_KEY'] == KEY
        assert record['env']['COMPOSE_DISABLE_ENV_FILE'] == '1'
        assert record['env']['IMAP_PORT'] == '993'
        assert record['env']['IMAP_TIMEOUT'] == '20'
        assert record['args'][record['args'].index('--project-directory') + 1] == str(project)
        assert record['args'][record['args'].index('--env-file') + 1] == '/dev/null'
        assert PASSWORD not in ' '.join(record['args'])
        assert KEY not in ' '.join(record['args'])
    assert 'config' in operations[0]['args'] and '--quiet' in operations[0]['args']
    assert 'doctor' in operations[2]['args']
    assert '--wait' in operations[3]['args']
    assert '--wait-timeout' in operations[3]['args']
    assert 'bereit' in result.stdout
    assert PASSWORD not in result.stdout + result.stderr
    assert KEY not in result.stdout + result.stderr


@pytest.mark.parametrize('action,command', [('status', 'ps'), ('logs', 'logs'), ('stop', 'stop'), ('restart', 'restart')])
def test_management_does_not_prompt_or_recreate_container(installer, action, command):
    result, records, _ = installer(action)
    assert result.returncode == 0, result.stderr
    operations = compose_calls(records)
    assert len(operations) == 1
    assert command in operations[0]['args']
    assert 'up' not in operations[0]['args'] and 'build' not in operations[0]['args']
    assert operations[0]['env']['IMAP_PASSWORD'] == 'unused'


@pytest.mark.parametrize('stage', ['build', 'doctor', 'up'])
def test_failure_never_reports_ready(installer, stage):
    result, records, _ = installer(answers=answers(), extra_env={'FAKE_FAILURE': stage})
    assert result.returncode != 0
    assert 'Container bereit.' not in result.stdout
    operations = compose_calls(records)
    assert stage in operations[-1]['args']
    if stage != 'up':
        assert not any('up' in r['args'] for r in operations)


def test_cancel_before_secrets_does_not_build_or_start(installer):
    result, records, _ = installer(answers='imap.example.com\n')
    assert result.returncode != 0
    assert 'Eingabe abgebrochen' in result.stderr
    assert not compose_calls(records)


def test_retry_invalid_host_port_timeout_and_tunnel(installer):
    inputs = '\n'.join(['https://invalid/path', 'imap.example.com', '0', '65536', '0993',
                        'test-user', PASSWORD, '121', '20', 'bad-tunnel', TUNNEL, KEY, ''])
    result, records, _ = installer(answers=inputs)
    assert result.returncode == 0, result.stderr
    env = compose_calls(records)[0]['env']
    assert env['IMAP_HOST'] == 'imap.example.com'
    assert env['IMAP_PORT'] == '993'
    assert env['IMAP_TIMEOUT'] == '20'
    assert env['CONTROL_PLANE_TUNNEL_ID'] == TUNNEL


def test_existing_environment_values_can_be_kept_without_printing_secrets(installer):
    env = {'IMAP_HOST': 'imap.example.com', 'IMAP_PORT': '993', 'IMAP_USERNAME': 'test-user',
           'IMAP_PASSWORD': PASSWORD, 'IMAP_TIMEOUT': '20', 'CONTROL_PLANE_TUNNEL_ID': TUNNEL,
           'CONTROL_PLANE_API_KEY': KEY}
    result, records, _ = installer(answers='\n' * 7, extra_env=env)
    assert result.returncode == 0, result.stderr
    assert compose_calls(records)[0]['env']['IMAP_PASSWORD'] == PASSWORD
    assert PASSWORD not in result.stdout + result.stderr
    assert KEY not in result.stdout + result.stderr


def test_unknown_action_does_not_call_docker(installer):
    result, records, _ = installer(action='unsafe-command')
    assert result.returncode == 2
    assert not records
