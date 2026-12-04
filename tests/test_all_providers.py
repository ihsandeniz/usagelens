"""Antigravity + Meshy (vendor-CLI adapters), manual rows, and the `/v1/limits` summary.

Hermetic: no test here runs a real CLI or reads a real config file. The CLI adapters are
exercised through their pure `_parse` with the shapes recorded from the real tools on
2026-12-04; process handling is tested against a throwaway script in a temp dir.
"""
import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from usage import demo, providers, summary
from usage.providers import _cli, antigravity, manual, meshy

NOW_MS = 1_796_360_000_000

AGY_DOC = {"conversation_id": "", "status": "SUCCESS", "command": {"name": "usage", "data": {
    "groups": [{"name": "Gemini Models", "buckets": [
        {"id": "gemini-weekly", "name": "Weekly Limit Remaining", "window": "weekly",
         "remaining_fraction": 0.7756096124649048, "reset_time": "2026-12-10T07:48:13Z"}]}]}}}

MESHY_DOC = {"schema_version": "meshy.cli/v1", "command": "balance", "ok": True, "result": {
    "balance": 500, "monthly_credits": 300, "permanent_credits": 200,
    "monthly_resets_at": 1796939333000, "saved_json": None}}


class AntigravityReportsUsedNotRemaining(unittest.TestCase):

    def test_remaining_fraction_becomes_a_used_percentage(self):
        card = antigravity._parse(AGY_DOC, NOW_MS)
        self.assertEqual(card['limits']['weekly']['pct'], 22.4)        # 100 - 77.56
        self.assertEqual(card['buckets'][0]['remainingPct'], 77.6)

    def test_reset_time_is_epoch_milliseconds_in_utc(self):
        bar = antigravity._parse(AGY_DOC, NOW_MS)['limits']['weekly']
        self.assertEqual(bar['resetAtMs'], 1796888893000)
        self.assertEqual(bar['resetInSec'], (1796888893000 - NOW_MS) // 1000)
        self.assertEqual(bar['windowMinutes'], 10080)

    def test_card_is_a_limit_card_with_no_money(self):
        card = antigravity._parse(AGY_DOC, NOW_MS)
        self.assertEqual((card['kind'], card['status'], card['source']), ('limit', 'ok', 'cli'))
        self.assertIsNone(card['currency'])

    def test_a_second_weekly_group_takes_the_model_slot_and_a_short_window_the_session(self):
        doc = json.loads(json.dumps(AGY_DOC))
        groups = doc['command']['data']['groups']
        groups.append({'name': 'Other Models', 'buckets': [
            {'id': 'o-weekly', 'window': 'weekly', 'remaining_fraction': 0.5, 'reset_time': None},
            {'id': 'o-5h', 'window': '5h', 'remaining_fraction': 0.9, 'reset_time': None}]})
        card = antigravity._parse(doc, NOW_MS)
        self.assertEqual(card['limits']['weekly']['name'], 'Gemini Models')
        self.assertEqual(card['limits']['weeklyModel']['pct'], 50.0)
        self.assertEqual(card['limits']['session']['pct'], 10.0)
        self.assertEqual(len(card['buckets']), 3)

    def test_an_unreadable_fraction_is_unknown_not_zero(self):
        for bad in (None, 'lots', True, 1.7, -0.1):
            doc = json.loads(json.dumps(AGY_DOC))
            doc['command']['data']['groups'][0]['buckets'][0]['remaining_fraction'] = bad
            with self.subTest(fraction=bad):
                card = antigravity._parse(doc, NOW_MS)
                self.assertIsNone(card['limits']['weekly']['pct'])
                self.assertEqual(card['status'], 'partial')

    def test_no_bucket_is_nodata(self):
        card = antigravity._parse({'status': 'SUCCESS', 'command': {'data': {'groups': []}}}, NOW_MS)
        self.assertEqual(card['status'], 'nodata')
        self.assertEqual(card['limits'], {})

    def test_no_cli_no_card(self):
        with mock.patch.object(antigravity, '_binary', return_value=None):
            self.assertIsNone(antigravity.collect(30))

    def test_a_failing_cli_is_an_error_card_not_a_crash(self):
        with mock.patch.object(antigravity, '_binary', return_value='/x/agy'), \
             mock.patch.object(_cli, 'run_json', side_effect=RuntimeError('exit 1')):
            antigravity._CACHE = None
            card = antigravity.collect(30)
        self.assertEqual(card['status'], 'error')
        self.assertIn('exit 1', card['error'])

    def test_a_cached_reading_ages_and_expires(self):
        card = antigravity._parse(AGY_DOC, NOW_MS)
        with mock.patch('time.time', return_value=1796888893 + 60):     # a minute past reset
            aged = antigravity._refresh_ages(card, fetched_at=1796888893 - 240)
        bar = aged['limits']['weekly']
        self.assertEqual(bar['ageSec'], 300.0)
        self.assertTrue(bar['expired'])
        self.assertIsNone(bar['pct'])                    # the new window was never measured
        self.assertEqual(bar['reportedPct'], 22.4)
        self.assertEqual(card['limits']['weekly']['pct'], 22.4)        # original untouched


class MeshyShowsWhatIsLeftAndInventsNoPercentage(unittest.TestCase):

    def test_balance_is_the_remaining_credits(self):
        card = meshy._parse(MESHY_DOC)
        self.assertEqual(card['quota']['remaining'], 500)
        self.assertEqual(card['quota']['unit'], 'credits')
        self.assertEqual(card['credits'], {'monthly': 300, 'permanent': 200})

    def test_there_is_no_denominator_so_there_is_no_percentage(self):
        q = meshy._parse(MESHY_DOC)['quota']
        self.assertIsNone(q['pct'])
        self.assertIsNone(q['limit'])
        self.assertIsNone(q['used'])

    def test_reset_is_unix_seconds_like_the_other_quota_card(self):
        self.assertEqual(meshy._parse(MESHY_DOC)['quota']['reset'], 1796939333)

    def test_a_reply_without_a_balance_is_nodata(self):
        card = meshy._parse({'ok': True, 'result': {}})
        self.assertEqual(card['status'], 'nodata')
        self.assertIsNone(card['quota']['remaining'])

    def test_refused_cli_is_an_error_card(self):
        with mock.patch.object(meshy, '_binary', return_value='/x/meshy'), \
             mock.patch.object(_cli, 'run_json', return_value={'ok': False}):
            meshy._CACHE = None
            self.assertEqual(meshy.collect(30)['status'], 'error')

    def test_no_cli_no_card(self):
        with mock.patch.object(meshy, '_binary', return_value=None):
            self.assertIsNone(meshy.collect(30))


@unittest.skipIf(sys.platform == 'win32', 'POSIX shebang script')
class CliHelper(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name).resolve()
        self.addCleanup(self.tmp.cleanup)

    def _script(self, rel, body):
        path = self.home / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('#!/bin/sh\n' + body + '\n', encoding='utf-8')
        path.chmod(path.stat().st_mode | stat.S_IXUSR)
        return path

    def _find(self, *a, **kw):
        with mock.patch.object(_cli._paths, 'home', return_value=self.home), \
             mock.patch.object(_cli.shutil, 'which', return_value=None), \
             mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop('X_BIN', None)
            return _cli.find(*a, **kw)

    def test_a_cli_in_a_version_manager_directory_is_found_without_path(self):
        self._script('.nvm/versions/node/v20.0.0/bin/tool', 'true')
        got = self._find('tool', extra_globs=('.nvm/versions/node/*/bin/tool',))
        self.assertEqual(got, str(self.home / '.nvm/versions/node/v20.0.0/bin/tool'))

    def test_local_bin_is_found_without_path(self):
        self._script('.local/bin/tool', 'true')
        self.assertEqual(self._find('tool'), str(self.home / '.local/bin/tool'))

    def test_nothing_installed_is_none(self):
        self.assertIsNone(self._find('tool', extra_globs=('.nvm/versions/node/*/bin/tool',)))

    def test_an_explicit_override_that_does_not_exist_is_none_not_a_fallback(self):
        self._script('.local/bin/tool', 'true')
        with mock.patch.object(_cli._paths, 'home', return_value=self.home), \
             mock.patch.dict(os.environ, {'X_BIN': str(self.home / 'missing')}):
            self.assertIsNone(_cli.find('tool', env_var='X_BIN'))

    def test_run_json_parses_stdout(self):
        tool = self._script('bin/tool', 'echo \'{"ok": true, "n": 3}\'')
        self.assertEqual(_cli.run_json(str(tool), ['balance']), {'ok': True, 'n': 3})

    def test_the_binary_directory_is_on_path_so_its_interpreter_resolves(self):
        self._script('bin/helper', 'echo \'{"from": "helper"}\'')
        tool = self._script('bin/tool', 'helper')
        with mock.patch.dict(os.environ, {'PATH': '/usr/bin:/bin'}):
            self.assertEqual(_cli.run_json(str(tool), []), {'from': 'helper'})

    def test_failures_raise_a_short_message_without_the_output(self):
        secret = self._script('bin/a', 'echo "token=abc123" >&2; exit 4')
        with self.assertRaises(RuntimeError) as ctx:
            _cli.run_json(str(secret), [])
        self.assertEqual(str(ctx.exception), 'exit 4')
        junk = self._script('bin/b', 'echo not-json')
        with self.assertRaises(RuntimeError) as ctx:
            _cli.run_json(str(junk), [])
        self.assertEqual(str(ctx.exception), 'output is not JSON')

    def test_a_hanging_cli_is_cut_off(self):
        slow = self._script('bin/slow', 'sleep 5')
        with self.assertRaises(RuntimeError) as ctx:
            _cli.run_json(str(slow), [], timeout=0.3)
        self.assertIn('no answer', str(ctx.exception))


class ManualRows(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'manual_providers.json'
        patcher = mock.patch.object(manual, 'CONFIG_PATH', self.path)
        patcher.start()
        self.addCleanup(patcher.stop)

    def write(self, rows):
        self.path.write_text(json.dumps({'providers': rows}), encoding='utf-8')

    def test_no_file_no_rows(self):
        self.assertEqual(manual.collect_many(), [])

    def test_a_broken_file_is_no_rows_not_a_crash(self):
        self.path.write_text('{not json', encoding='utf-8')
        self.assertEqual(manual.collect_many(), [])
        self.path.write_text('[1, 2]', encoding='utf-8')
        self.assertEqual(manual.collect_many(), [])

    def test_a_row_is_a_manual_card_with_no_number(self):
        self.write([{'id': 'grok', 'name': 'Grok', 'plan': 'Plus', 'note': 'App only.',
                     'url': 'https://example.com/usage'}])
        (card,) = manual.collect_many()
        self.assertEqual((card['id'], card['kind'], card['status'], card['source']),
                         ('grok', 'manual', 'manual', 'manual'))
        self.assertEqual(card['plan'], 'Plus')
        self.assertEqual(card['manual'], {'note': 'App only.', 'url': 'https://example.com/usage',
                                          'value': None, 'asOf': None})
        for money_or_bar in ('limits', 'quota', 'spend', 'balance', 'limit'):
            self.assertNotIn(money_or_bar, card)

    def test_a_typed_value_stays_text_and_keeps_its_date(self):
        self.write([{'id': 'suno', 'name': 'Suno', 'value': 'about half', 'asOf': '2026-12-04'}])
        (card,) = manual.collect_many()
        self.assertEqual(card['manual']['value'], 'about half')
        self.assertEqual(card['manual']['asOf'], '2026-12-04')

    def test_a_measured_provider_wins_over_a_hand_written_row(self):
        self.write([{'id': 'codex', 'name': 'Mine'}, {'id': 'claude', 'name': 'Mine'},
                    {'id': 'kling', 'name': 'Kling'}])
        ids = [c['id'] for c in manual.collect_many(reserved={'codex'})]
        self.assertEqual(ids, ['kling'])

    def test_bad_rows_are_dropped_one_by_one(self):
        self.write([{'id': 'Bad Id', 'name': 'x'}, {'id': 'ok-1'}, 'text', {'name': 'no id'},
                    {'id': 'dup', 'name': 'A'}, {'id': 'dup', 'name': 'B'},
                    {'id': '<script>', 'name': 'x'}])
        cards = manual.collect_many()
        self.assertEqual([(c['id'], c['name']) for c in cards], [('dup', 'A')])

    def test_only_web_links_are_kept(self):
        self.write([{'id': 'a', 'name': 'A', 'url': 'javascript:alert(1)'},
                    {'id': 'b', 'name': 'B', 'url': 'file:///etc/passwd'},
                    {'id': 'c', 'name': 'C', 'url': 'https://example.com'}])
        urls = [c['manual']['url'] for c in manual.collect_many()]
        self.assertEqual(urls, [None, None, 'https://example.com'])

    def test_text_is_trimmed_and_the_list_is_capped(self):
        self.write([{'id': f'p{i}', 'name': 'N' * 500, 'note': 'x  \n y' * 200}
                    for i in range(manual.MAX_ROWS + 5)])
        cards = manual.collect_many()
        self.assertEqual(len(cards), manual.MAX_ROWS)
        self.assertEqual(len(cards[0]['name']), 60)
        self.assertLessEqual(len(cards[0]['manual']['note']), 240)
        self.assertNotIn('\n', cards[0]['manual']['note'])

    def test_the_registry_appends_manual_rows_after_measured_cards_and_can_hide_them(self):
        self.write([{'id': 'grok', 'name': 'Grok'}, {'id': 'suno', 'name': 'Suno'}])

        class Measured:
            PROVIDER_ID, PROVIDER_NAME = 'grok2', 'G2'

            @staticmethod
            def collect(days):
                return {'id': 'grok2', 'name': 'G2', 'kind': 'local', 'available': True,
                        'status': 'ok'}

        with mock.patch.object(providers, '_ADAPTERS', (Measured,)):
            self.assertEqual([c['id'] for c in providers.collect(30)], ['grok2', 'grok', 'suno'])
            self.assertEqual([c['id'] for c in providers.collect(30, skip={'grok'})],
                             ['grok2', 'suno'])
            self.assertEqual([c['id'] for c in providers.collect(30, only={'suno'})], ['suno'])
            self.assertEqual(providers.name_of('suno'), 'Suno')

    def test_a_manual_row_cannot_shadow_a_real_adapter_through_the_registry(self):
        self.write([{'id': 'meshy', 'name': 'My Meshy'}])
        with mock.patch.object(providers, '_ADAPTERS', (meshy,)), \
             mock.patch.object(meshy, '_binary', return_value=None):
            self.assertEqual(providers.collect(30), [])


def _keys(obj, path=''):
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield k, f'{path}.{k}'
            yield from _keys(v, f'{path}.{k}')
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield from _keys(v, f'{path}[{i}]')


class LimitsSummary(unittest.TestCase):
    MONEY_WORDS = ('usd', 'spend', 'balance', 'amount', 'currency', 'cost', 'price', 'credit')

    def setUp(self):
        with mock.patch.dict(os.environ, {'USAGE_DEMO': '1'}):
            self.wire = demo.usage_wire()
        self.out = summary.from_wire(self.wire)
        self.rows = {r['id']: r for r in self.out['rows']}

    def test_one_row_per_card_in_wire_order(self):
        self.assertEqual([r['id'] for r in self.out['rows']],
                         [c['id'] for c in self.wire['providers']])
        self.assertEqual(self.out['schema'], 'limits/v1')
        self.assertEqual(self.out['counts']['total'], len(self.wire['providers']))

    def test_no_money_field_ever_reaches_the_summary(self):
        offenders = [p for k, p in _keys(self.out)
                     if any(w in k.lower() for w in self.MONEY_WORDS)]
        self.assertEqual(offenders, [])

    def test_no_money_value_leaks_even_when_a_card_is_all_money(self):
        """Plant a recognisable amount everywhere a card keeps money; look for it in the output."""
        marker = 98765.4321
        card = {'id': 'x', 'name': 'X', 'kind': 'spend', 'status': 'ok', 'currency': 'USD',
                'spend': {'today': marker, 'month': marker, 'total': marker},
                'balance': {'total': marker, 'used': marker, 'remaining': marker},
                'limit': {'amount': marker, 'used': marker, 'remaining': marker, 'pct': 12.0},
                'total': {'usd': marker}, 'today': {'usd': marker},
                'quota': {'remaining': marker, 'unit': 'USD', 'pct': None}}
        text = json.dumps(summary.from_wire({'providers': [card]}))
        self.assertNotIn('98765', text)
        row = summary.from_wire({'providers': [card]})['rows'][0]
        self.assertEqual((row['pct'], row['scope'], row['remaining']), (12.0, 'limit', None))

    def test_a_manual_row_is_listed_and_marked_unmeasured(self):
        row = self.rows['midjourney']
        self.assertEqual((row['source'], row['measured'], row['pct'], row['level']),
                         ('manual', False, None, 'unknown'))
        self.assertEqual(self.out['counts']['manual'], 1)

    def test_a_typed_manual_value_is_not_repeated(self):
        card = {'id': 'm', 'name': 'M', 'kind': 'manual', 'status': 'manual',
                'manual': {'value': 'paid 20 this month', 'note': 'n', 'url': None, 'asOf': None}}
        self.assertNotIn('paid 20', json.dumps(summary.from_wire({'providers': [card]})))

    def test_the_headline_is_the_worst_bar(self):
        claude = self.wire['providers'][0]
        expect = max(b['pct'] for b in claude['limits'].values()
                     if isinstance(b, dict) and b.get('pct') is not None and not b.get('stale'))
        self.assertEqual(self.rows['claude']['pct'], expect)

    def test_a_stale_bar_is_listed_but_cannot_be_the_headline(self):
        card = {'id': 'c', 'name': 'C', 'kind': 'tokens', 'status': 'ok', 'limits': {
            'session': {'pct': 99.0, 'stale': True, 'expired': True, 'resetAtMs': 1},
            'weekly': {'pct': 10.0, 'stale': False, 'resetAtMs': 2}}}
        row = summary.from_wire({'providers': [card], 'thresholds': {'warn': 75, 'crit': 90}})['rows'][0]
        self.assertEqual((row['pct'], row['scope'], row['level'], row['resetAtMs']),
                         (10.0, 'weekly', 'ok', 2))
        self.assertEqual(len(row['bars']), 2)

    def test_levels_follow_the_wire_thresholds(self):
        def level(pct, th):
            card = {'id': 'c', 'kind': 'limit', 'status': 'ok',
                    'limits': {'weekly': {'pct': pct}}}
            return summary.from_wire({'providers': [card], 'thresholds': th})['rows'][0]['level']
        self.assertEqual(level(60, {'warn': 50, 'crit': 80}), 'warn')
        self.assertEqual(level(60, {'warn': 75, 'crit': 90}), 'ok')
        self.assertEqual(level(95, None), 'crit')

    def test_credits_are_published_as_a_remaining_count(self):
        row = self.rows['meshy']
        self.assertEqual(row['remaining'], {'value': 640, 'unit': 'credits'})
        self.assertIsNone(row['pct'])
        self.assertTrue(row['measured'])
        self.assertIsNotNone(row['resetAtMs'])

    def test_antigravity_gets_a_percentage_through_the_shared_bar_shape(self):
        row = self.rows['antigravity']
        self.assertEqual((row['pct'], row['scope'], row['source']), (41.0, 'weekly', 'cli'))

    def test_an_empty_wire_is_an_empty_list(self):
        self.assertEqual(summary.from_wire({})['rows'], [])
        self.assertEqual(summary.from_wire(None)['counts'],
                         {'total': 0, 'measured': 0, 'manual': 0})


if __name__ == '__main__':
    unittest.main()
