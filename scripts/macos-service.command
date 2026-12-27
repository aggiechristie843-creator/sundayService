#!/bin/bash
set -eu
project_dir=$(cd "$(dirname "$0")/.." && pwd)
label=org.sunday-service.server
domain="gui/$(id -u)"
agent="$HOME/Library/LaunchAgents/$label.plist"
case "${1:-status}" in
  install)
    if [ ! -x "$project_dir/.venv/bin/sunday-service" ]; then
      echo 'Run uv sync in the project directory first.' >&2
      exit 1
    fi
    if [ ! -f "$project_dir/config.yaml" ]; then
      echo 'Copy config.example.yaml to config.yaml and configure it first.' >&2
      exit 1
    fi
    "$project_dir/.venv/bin/python" - "$project_dir" "$agent" <<'PY'
import plistlib, sys
from pathlib import Path
root, target = map(Path, sys.argv[1:])
logs = Path.home() / 'Library/Logs/Sunday Service'
logs.mkdir(parents=True, exist_ok=True)
logs.chmod(0o700)
for name in ('stdout.log', 'stderr.log'):
    p = logs / name
    p.touch(exist_ok=True)
    p.chmod(0o600)
target.parent.mkdir(parents=True, exist_ok=True)
target.write_bytes(plistlib.dumps({
    'Label': 'org.sunday-service.server',
    'ProgramArguments': [str(root / '.venv/bin/sunday-service'), 'serve', '--config', str(root / 'config.yaml'), '--host', '127.0.0.1', '--port', '8000'],
    'WorkingDirectory': str(root), 'RunAtLoad': True, 'KeepAlive': True,
    'ThrottleInterval': 10, 'ProcessType': 'Background', 'Umask': 63,
    'EnvironmentVariables': {'PATH': '/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin', 'PYTHONUNBUFFERED': '1'},
    'StandardOutPath': str(logs / 'stdout.log'),
    'StandardErrorPath': str(logs / 'stderr.log'),
}))
target.chmod(0o600)
PY
    /usr/bin/plutil -lint "$agent"
    /bin/launchctl bootout "$domain/$label" 2>/dev/null || true
    /bin/launchctl enable "$domain/$label"
    /bin/launchctl bootstrap "$domain" "$agent"
    echo 'Installed. Starts at login and recovers after exit; no Terminal tab is required.'
    ;;
  restart) /bin/launchctl kickstart -k "$domain/$label" ;;
  stop)
    /bin/launchctl disable "$domain/$label"
    /bin/launchctl bootout "$domain/$label"
    echo 'Stopped and disabled. Run install to enable it again.'
    ;;
  status) /bin/launchctl print "$domain/$label" ;;
  *) echo 'Usage: macos-service.command [install|restart|stop|status]' >&2; exit 2 ;;
esac
