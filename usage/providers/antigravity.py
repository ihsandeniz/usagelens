#!/usr/bin/env python3
"""
Antigravity (Google `agy` CLI) adapter — account QUOTA, kind='limit'.

Source: `agy usage --json` (measured 2026-12-04: ~2 s, 0 tokens, no conversation):

  {"status":"SUCCESS", "command":{"name":"usage","data":{"groups":[
     {"name":"Gemini Models","buckets":[
        {"id":"gemini-weekly","name":"Weekly Limit Remaining","window":"weekly",
         "remaining_fraction":0.7756,"reset_time":"2026-12-10T07:48:13Z"}]}]}}}

The CLI reports what is LEFT; the wire speaks in what is USED (`pct`), like every other
bar, so `pct = (1 - remaining_fraction) * 100`. The card publishes the Claude `limits`
shape (docs/WIRE.md "limits on an adapter card"), which is what gives it a bar, a glance
chip and a `guard` scope without any surface learning the word "antigravity".

Bucket → bar slot: a `weekly` window fills `weekly`; a second weekly group (the CLI groups
models that share a limit) fills `weeklyModel`; any shorter window fills `session`. Every
bucket is also listed verbatim-ish in `buckets[]` so nothing is lost when there are more
groups than slots.

No key and no file of ours: the CLI holds its own login. CLI missing → None (no card).
"""
import threading
import time
from datetime import datetime, timezone

from . import _cli

PROVIDER_ID = 'antigravity'
PROVIDER_NAME = 'Antigravity'
PROVIDER_KIND = 'limit'
CACHE_TTL = 300.0          # the number moves slowly and each read costs ~2 s

_LOCK = threading.Lock()
_CACHE = None              # (fetched_at, card)


def _binary():
    return _cli.find('agy', env_var='AGY_BIN')


def _iso_ms(s):
    try:
        dt = datetime.fromisoformat(str(s).replace('Z', '+00:00'))
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000)


def _bar(name, remaining, reset_ms, window, now_ms):
    pct = None
    if isinstance(remaining, (int, float)) and not isinstance(remaining, bool) \
            and 0.0 <= remaining <= 1.0:
        pct = round((1.0 - remaining) * 100, 1)
    reset_in = None
    if reset_ms is not None:
        reset_in = max(0, int((reset_ms - now_ms) / 1000))
    return {
        'name': name,
        'pct': pct,
        'used': None, 'units': None, 'budget': None,
        'calibSuspect': False,
        'resetAtMs': reset_ms,
        'resetInSec': reset_in,
        'forecast': None,
        'live': True,
        'stale': False,
        'windowMinutes': 10080 if window == 'weekly' else None,
        'observedAtMs': now_ms,
        'ageSec': 0.0,
        'expired': False,
        'reportedPct': pct,
        'limitId': 'antigravity',
        'reachedType': None,
    }


def _parse(doc: dict, now_ms: int) -> dict:
    """`agy usage --json` → card. Pure; tested with a fixture."""
    card = {'id': PROVIDER_ID, 'name': PROVIDER_NAME, 'kind': PROVIDER_KIND,
            'currency': None, 'available': True, 'status': 'ok', 'error': None,
            'source': 'cli'}
    data = ((doc or {}).get('command') or {}).get('data') or {}
    groups = data.get('groups') if isinstance(data.get('groups'), list) else []
    limits, buckets = {}, []
    for g in groups:
        if not isinstance(g, dict):
            continue
        gname = str(g.get('name') or '').strip()
        for b in (g.get('buckets') or []):
            if not isinstance(b, dict):
                continue
            window = str(b.get('window') or '').lower()
            weekly = 'week' in window
            bar = _bar(gname, b.get('remaining_fraction'), _iso_ms(b.get('reset_time')),
                       'weekly' if weekly else window, now_ms)
            buckets.append({'group': gname, 'id': b.get('id'), 'window': window or None,
                            'pct': bar['pct'],
                            'remainingPct': (None if bar['pct'] is None
                                             else round(100 - bar['pct'], 1)),
                            'resetAtMs': bar['resetAtMs']})
            slot = ('weekly' if 'weekly' not in limits else 'weeklyModel') if weekly else 'session'
            limits.setdefault(slot, bar)
    card['limits'] = limits
    card['buckets'] = buckets
    if not buckets:
        card['status'] = 'nodata'
        card['note'] = '`agy usage` answered but listed no quota bucket.'
    elif all(b['pct'] is None for b in buckets):
        card['status'] = 'partial'
        card['warnings'] = ['Quota buckets came back without a readable fraction.']
    return card


def _build() -> dict:
    binary = _binary()
    if not binary:
        return None
    base = {'id': PROVIDER_ID, 'name': PROVIDER_NAME, 'kind': PROVIDER_KIND,
            'currency': None, 'available': True, 'status': 'ok', 'error': None,
            'source': 'cli'}
    try:
        doc = _cli.run_json(binary, ['usage', '--json'])
    except RuntimeError as e:
        return {**base, 'status': 'error', 'error': f'agy usage: {e}'}
    if not isinstance(doc, dict) or doc.get('status') not in (None, 'SUCCESS'):
        return {**base, 'status': 'error', 'error': 'agy usage: not signed in or refused'}
    return _parse(doc, int(time.time() * 1000))


def collect(days: int = 30) -> dict:
    global _CACHE
    if _binary() is None:
        return None
    now = time.time()
    with _LOCK:
        if _CACHE and (now - _CACHE[0]) < CACHE_TTL:
            return _refresh_ages(_CACHE[1], _CACHE[0])
    card = _build()
    if card and card.get('status') in ('ok', 'partial'):
        with _LOCK:
            _CACHE = (now, card)
    return card


def _refresh_ages(card: dict, fetched_at: float) -> dict:
    """A cached card must not claim it was observed 0 s ago."""
    now_ms = int(time.time() * 1000)
    out = dict(card)
    out['limits'] = {}
    for slot, bar in (card.get('limits') or {}).items():
        b = dict(bar)
        b['ageSec'] = round(time.time() - fetched_at, 1)
        if b.get('resetAtMs') is not None:
            b['resetInSec'] = max(0, int((b['resetAtMs'] - now_ms) / 1000))
            if b['resetAtMs'] <= now_ms:          # window rolled over since the reading
                b['expired'] = True
                b['stale'] = True
                b['pct'] = None
        out['limits'][slot] = b
    return out


if __name__ == '__main__':
    import json
    print(json.dumps(collect(30), ensure_ascii=False, indent=2))
