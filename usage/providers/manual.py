#!/usr/bin/env python3
"""
Manual rows — subscriptions that CANNOT be measured from this machine, kind='manual'.

Some services publish no CLI, no local log and no balance endpoint (a web-only image or
music tool, a chat subscription used in the browser). Leaving them out makes the panel
look complete when it is not. This adapter lists them anyway, clearly marked: a grey row
that says "manual / unknown" and where to look, never a number we did not measure.

Source: `<config_dir>/manual_providers.json`, written by the user:

  {"providers": [
     {"id": "grok", "name": "Grok", "plan": "Plus",
      "note": "No CLI installed; check the app's usage screen.",
      "url": "https://example.com/usage",
      "value": "about half left", "asOf": "2026-12-04"}
  ]}

Only `id` and `name` are required. `value` is free text the user typed and `asOf` the day
they typed it — both are shown as "entered by hand", never parsed into a percentage.
Amounts of money do not belong here; nothing stops a user typing one, so `value` is kept
out of the compact `/v1/limits` summary.

No file → no cards. An entry whose id collides with a measured adapter (or `claude`) is
dropped: a measured number always wins over a hand-written row.

Unlike every other adapter this one yields SEVERAL cards, so it exposes `collect_many`.
"""
import json
import re

from .. import platform as _paths

PROVIDER_ID = 'manual'
PROVIDER_NAME = 'Manual'
PROVIDER_KIND = 'manual'
MAX_ROWS = 40

CONFIG_PATH = _paths.config_dir() / 'manual_providers.json'

_ID_RE = re.compile(r'^[a-z0-9][a-z0-9_-]{0,39}$')


def _text(v, limit):
    if not isinstance(v, str):
        return None
    v = ' '.join(v.split())
    return v[:limit] or None


def _url(v):
    v = _text(v, 300)
    return v if v and v.startswith(('https://', 'http://')) else None


def _rows() -> list:
    try:
        doc = json.loads(CONFIG_PATH.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return []
    rows = doc.get('providers') if isinstance(doc, dict) else None
    return rows if isinstance(rows, list) else []


def collect_many(days: int = 30, reserved=()) -> list:
    reserved = set(reserved) | {'claude', PROVIDER_ID}
    cards, seen = [], set()
    for row in _rows()[:MAX_ROWS]:
        if not isinstance(row, dict):
            continue
        pid = row.get('id')
        name = _text(row.get('name'), 60)
        if not isinstance(pid, str) or not _ID_RE.match(pid) or not name:
            continue
        if pid in reserved or pid in seen:
            continue
        seen.add(pid)
        cards.append({
            'id': pid, 'name': name, 'kind': PROVIDER_KIND,
            'currency': None, 'available': True, 'status': 'manual', 'error': None,
            'source': 'manual',
            'plan': _text(row.get('plan'), 40),
            'manual': {
                'note': _text(row.get('note'), 240),
                'url': _url(row.get('url')),
                'value': _text(row.get('value'), 80),
                'asOf': _text(row.get('asOf'), 20),
            },
        })
    return cards


def names() -> dict:
    """id → name, for listing a hidden manual row in the View settings."""
    return {c['id']: c['name'] for c in collect_many()}


def collect(days: int = 30):
    """Single-card protocol: this adapter has no single card. See `collect_many`."""
    return None


if __name__ == '__main__':
    print(json.dumps(collect_many(), ensure_ascii=False, indent=2))
