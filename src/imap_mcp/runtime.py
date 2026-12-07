"""Run the tunnel and its private HTTP child as one Compose service."""

import os
import secrets
import signal
import subprocess
import sys
import time


def main():
    args = sys.argv[1:]
    if not args or args[0] != 'run' or os.environ.get('IMAP_EVENTS_ENABLED') != '1':
        os.execvp('tunnel-client', ['tunnel-client', *args])

    # Pass a per-start credential only through the child process environments.
    env = {**os.environ, 'IMAP_LOCAL_TUNNEL_TOKEN': secrets.token_urlsafe(32), 'NO_PROXY': '127.0.0.1,localhost'}
    upstream = 'X-IMAP-MCP-Tunnel: env:IMAP_LOCAL_TUNNEL_TOKEN'
    args = [
        'run', '--mcp.server-url', 'http://127.0.0.1:8787/mcp',
        '--mcp.oauth-discovery', 'disabled', '--mcp.extra-headers', upstream,
        '--mcp.discovery-extra-headers', upstream,
        '--mcp.startup-wait-timeout', '20s',
        *args[1:],
    ]
    children = []
    stopping = False

    def stop(signum, frame):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        # Docker's default command is also used for the stdio fallback. Replace
        # its default binding when the authenticated loopback endpoint is enabled.
        index = args.index('--mcp.command') if '--mcp.command' in args else None
        if index is not None:
            del args[index:index + 2]
        # The HTTP server does not need the OpenAI control-plane API key.
        http_env = {key: value for key, value in env.items() if key != 'CONTROL_PLANE_API_KEY'}
        children.append(subprocess.Popen([sys.executable, '-m', 'imap_mcp.http_server'], env=http_env))
        # The tunnel process does not need the IMAP password in HTTP mode.
        tunnel_env = {key: value for key, value in env.items() if not key.startswith('IMAP_')
                      or key == 'IMAP_LOCAL_TUNNEL_TOKEN'}
        children.append(subprocess.Popen(['tunnel-client', *args], env=tunnel_env))
        while not stopping:
            for child in children:
                if child.poll() is not None:
                    return child.returncode or 1
            time.sleep(0.25)
        return 0
    finally:
        for child in children:
            if child.poll() is None:
                child.terminate()
        for child in children:
            try:
                child.wait(timeout=4)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()


if __name__ == '__main__':
    raise SystemExit(main())
