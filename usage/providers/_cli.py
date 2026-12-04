#!/usr/bin/env python3
"""
Shared helper for adapters whose only honest source is the vendor's own CLI
(Antigravity `agy usage`, Meshy `meshy balance`).

Why a helper: the panel usually runs under systemd, whose PATH is not the login shell's.
A CLI installed by a version manager (`~/.nvm/versions/node/<v>/bin/meshy`) or into
`~/.local/bin` is invisible to `shutil.which`, and a node script additionally needs `node`
on PATH. `find()` looks in the usual places; `run_json()` prepends the binary's own
directory to PATH so its interpreter resolves.

Read-only by construction: callers pass a fixed argv that only *reports* (no prompt, no
generation). No shell, stdin closed, short timeout.
"""
import json
import os
import shutil
import subprocess
from pathlib import Path

from .. import platform as _paths

TIMEOUT = 8.0


def find(name: str, env_var: str = None, extra_globs=()):
    """Absolute path of CLI `name`, or None. Order: $env_var → PATH → ~/.local/bin →
    `extra_globs` under the home directory (newest match wins)."""
    if env_var:
        p = os.environ.get(env_var, '').strip()
        if p:
            return p if os.path.isfile(p) else None
    hit = shutil.which(name)
    if hit:
        return hit
    home = _paths.home()
    cand = home / '.local' / 'bin' / name
    if cand.is_file():
        return str(cand)
    for pattern in extra_globs:
        try:
            found = sorted(home.glob(pattern), key=lambda q: q.stat().st_mtime)
        except OSError:
            found = []
        if found:
            return str(found[-1])
    return None


def run_json(binary: str, args, timeout: float = TIMEOUT):
    """Run `binary args…` and parse stdout as one JSON document.
    Raises RuntimeError with a short, value-free message on any failure."""
    env = dict(os.environ)
    env['PATH'] = str(Path(binary).parent) + os.pathsep + env.get('PATH', '')
    env.setdefault('NO_COLOR', '1')
    try:
        p = subprocess.run([binary, *args], stdin=subprocess.DEVNULL, capture_output=True,
                           timeout=timeout, env=env, encoding='utf-8', errors='replace')
    except subprocess.TimeoutExpired:
        raise RuntimeError(f'no answer in {timeout:.0f}s')
    except OSError as e:
        raise RuntimeError(type(e).__name__)
    if p.returncode != 0:
        raise RuntimeError(f'exit {p.returncode}')
    try:
        return json.loads(p.stdout)
    except ValueError:
        raise RuntimeError('output is not JSON')
