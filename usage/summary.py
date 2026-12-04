#!/usr/bin/env python3
"""
`/v1/limits` — one flat row per provider, for surfaces that only want "how close to a wall".

`/v1/usage` is the full contract: every card, every bar, every money figure. A status bar
or a phone widget wants none of that depth — it wants one list it can loop over without
knowing the eight card kinds. This module flattens the wire into that list.

Two promises:

1. **No money.** A row never carries a currency amount (spend, balance, credit in $).
   This summary is the kind of thing that ends up on a lock screen or a shared screenshot.
   A provider that only has money (OpenRouter without a limit) still gets a row — with
   `pct: null` — so the list stays complete. `tests/test_summary.py` holds this.
2. **Nothing is hidden.** A provider that cannot be measured (a `manual` row) is listed
   with `measured: false`; a consumer must show it as unknown, not skip it.

Pure function of the wire: no I/O, no clock other than the wire's own `generatedAtMs`.
"""

SCHEMA = 'limits/v1'
_BAR_KEYS = ('session', 'weekly', 'weeklyModel')
#: Non-money units a `remaining` may be published in. Anything else is dropped rather than
#: risk a balance in dollars leaking through a provider that calls it "units".
_SAFE_UNITS = frozenset({'credits', 'karakter', 'characters', 'chars', 'requests', 'units'})


def _num(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _level(pct, thresholds) -> str:
    if pct is None:
        return 'unknown'
    warn = _num((thresholds or {}).get('warn'))
    crit = _num((thresholds or {}).get('crit'))
    warn = 75 if warn is None else warn
    crit = 90 if crit is None else crit
    return 'crit' if pct >= crit else 'warn' if pct >= warn else 'ok'


def _bars(card: dict) -> list:
    out = []
    limits = card.get('limits')
    if isinstance(limits, dict):
        for key in _BAR_KEYS:
            b = limits.get(key)
            if not isinstance(b, dict):
                continue
            out.append({'scope': key, 'name': b.get('name') or None,
                        'pct': _num(b.get('pct')),
                        'resetAtMs': _num(b.get('resetAtMs')),
                        'stale': bool(b.get('stale')),
                        'expired': bool(b.get('expired'))})
    limit = card.get('limit')
    if isinstance(limit, dict) and _num(limit.get('pct')) is not None:
        out.append({'scope': 'limit', 'name': None, 'pct': _num(limit.get('pct')),
                    'resetAtMs': None, 'stale': False, 'expired': False})
    quota = card.get('quota')
    if isinstance(quota, dict) and _num(quota.get('pct')) is not None:
        reset = _num(quota.get('reset'))
        out.append({'scope': 'quota', 'name': None, 'pct': _num(quota.get('pct')),
                    'resetAtMs': int(reset * 1000) if reset else None,
                    'stale': False, 'expired': False})
    return out


def _remaining(card: dict):
    quota = card.get('quota')
    if not isinstance(quota, dict):
        return None
    value, unit = _num(quota.get('remaining')), quota.get('unit')
    if value is None or unit not in _SAFE_UNITS:
        return None
    reset = _num(quota.get('reset'))
    return {'value': value, 'unit': unit, 'resetAtMs': int(reset * 1000) if reset else None}


def _source(card: dict) -> str:
    if card.get('kind') == 'manual':
        return 'manual'
    if card.get('source') in ('cli', 'manual'):
        return card['source']
    if card.get('id') == 'claude':
        return 'live' if (card.get('live') or {}).get('ok') else 'estimate'
    return {'spend': 'api', 'quota': 'api', 'tokens': 'log', 'local': 'local'}.get(
        card.get('kind'), 'unknown')


def row_of(card: dict, thresholds=None) -> dict:
    bars = _bars(card)
    usable = [b for b in bars if b['pct'] is not None and not b['stale']]
    worst = max(usable, key=lambda b: b['pct']) if usable else None
    manual = card.get('kind') == 'manual'
    remaining = _remaining(card)
    status = card.get('status') or ('ok' if card.get('id') == 'claude' else 'unknown')
    return {
        'id': card.get('id'),
        'name': card.get('name') or card.get('id'),
        'kind': card.get('kind') or ('limit' if card.get('id') == 'claude' else None),
        'source': _source(card),
        'status': status,
        # measured = we read this provider ourselves (it may still have no percentage:
        # a money-only card is measured, its amounts just are not repeated here)
        'measured': bool(not manual and status in ('ok', 'partial')),
        'pct': worst['pct'] if worst else None,
        'scope': worst['scope'] if worst else None,
        'level': _level(worst['pct'] if worst else None, thresholds),
        'resetAtMs': worst['resetAtMs'] if worst else (remaining or {}).get('resetAtMs'),
        'remaining': ({'value': remaining['value'], 'unit': remaining['unit']}
                      if remaining else None),
        'plan': card.get('plan') or None,
        'bars': bars,
    }


def from_wire(wire: dict) -> dict:
    wire = wire or {}
    thresholds = wire.get('thresholds') if isinstance(wire.get('thresholds'), dict) else None
    rows = [row_of(c, thresholds) for c in (wire.get('providers') or []) if isinstance(c, dict)]
    return {
        'schema': SCHEMA,
        'generatedAtMs': wire.get('generatedAtMs'),
        'thresholds': thresholds,
        'rows': rows,
        'counts': {'total': len(rows),
                   'measured': sum(1 for r in rows if r['measured']),
                   'manual': sum(1 for r in rows if r['source'] == 'manual')},
    }
