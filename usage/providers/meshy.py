#!/usr/bin/env python3
"""
Meshy adapter — CREDIT balance, kind='quota' (no money, no usage history).

Source: `meshy balance` (the official meshy-cli; measured 2026-12-04, ~0.6 s, spends
nothing — it is the read behind `GET /balance`):

  {"schema_version":"meshy.cli/v1","command":"balance","ok":true,
   "result":{"balance":N,"monthly_credits":N,"permanent_credits":N,
             "monthly_resets_at":<unix ms>}}

Meshy tells us what is LEFT, not what the month started with, so there is no honest
percentage: `quota.limit` and `quota.pct` stay null and the panel shows the remaining
credits and the reset date instead of a bar. Inventing a denominator would draw a bar
that means nothing.

The CLI keeps its own login (`~/.config/meshy/`); this adapter never opens that file.
CLI missing → None (no card).
"""
import threading
import time

from . import _cli

PROVIDER_ID = 'meshy'
PROVIDER_NAME = 'Meshy'
PROVIDER_KIND = 'quota'
CACHE_TTL = 300.0

_LOCK = threading.Lock()
_CACHE = None              # (fetched_at, card)


def _binary():
    return _cli.find('meshy', env_var='MESHY_BIN',
                     extra_globs=('.nvm/versions/node/*/bin/meshy',))


def _int(v):
    if isinstance(v, bool):
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _parse(doc: dict) -> dict:
    """`meshy balance` → card. Pure; tested with a fixture."""
    card = {'id': PROVIDER_ID, 'name': PROVIDER_NAME, 'kind': PROVIDER_KIND,
            'currency': None, 'available': True, 'status': 'ok', 'error': None,
            'source': 'cli', 'tier': 'credits'}
    res = (doc or {}).get('result') if isinstance((doc or {}).get('result'), dict) else {}
    balance = _int(res.get('balance'))
    reset_ms = _int(res.get('monthly_resets_at'))
    card['quota'] = {
        'used': None,
        'limit': None,
        'remaining': balance,
        'pct': None,
        'unit': 'credits',
        'reset': (reset_ms // 1000) if reset_ms else None,      # unix seconds, like ElevenLabs
    }
    card['credits'] = {'monthly': _int(res.get('monthly_credits')),
                       'permanent': _int(res.get('permanent_credits'))}
    if balance is None:
        card['status'] = 'nodata'
        card['note'] = '`meshy balance` answered without a balance.'
    return card


def _build() -> dict:
    binary = _binary()
    if not binary:
        return None
    base = {'id': PROVIDER_ID, 'name': PROVIDER_NAME, 'kind': PROVIDER_KIND,
            'currency': None, 'available': True, 'status': 'ok', 'error': None,
            'source': 'cli', 'tier': 'credits'}
    try:
        doc = _cli.run_json(binary, ['balance'])
    except RuntimeError as e:
        return {**base, 'status': 'error', 'error': f'meshy balance: {e}'}
    if not isinstance(doc, dict) or doc.get('ok') is False:
        return {**base, 'status': 'error', 'error': 'meshy balance: not signed in or refused'}
    return _parse(doc)


def collect(days: int = 30) -> dict:
    global _CACHE
    if _binary() is None:
        return None
    now = time.time()
    with _LOCK:
        if _CACHE and (now - _CACHE[0]) < CACHE_TTL:
            return _CACHE[1]
    card = _build()
    if card and card.get('status') == 'ok':
        with _LOCK:
            _CACHE = (now, card)
    return card


if __name__ == '__main__':
    import json
    print(json.dumps(collect(30), ensure_ascii=False, indent=2))
