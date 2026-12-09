"""Incremental transcript reads, page-cache release, and the model-scoped weekly limit row.

Two findings from 2026-12-04:
  * the service was charged 4.5 GB that was kernel file cache of transcripts it had read,
    and re-read every growing transcript from byte 0 on each refresh;
  * the Claude app shows two weekly limits ("All models", "Fable only"); we published one.
"""
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from usage import engine, live, summary
from usage import platform as paths


def _line(mid, out=10, ts='2026-12-04T10:00:00Z', model='claude-fable-5-2', **extra):
    return json.dumps({'timestamp': ts, 'sessionId': 's1', 'requestId': 'r' + mid,
                       'version': '2.1.0',
                       'message': {'id': mid, 'model': model,
                                   'usage': {'input_tokens': 1, 'output_tokens': out}},
                       **extra}) + '\n'


class Incremental(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.kok = self.tmp / 'projects'
        (self.kok / 'p').mkdir(parents=True)
        self.f = self.kok / 'p' / 'a.jsonl'
        p = mock.patch.object(engine, 'CLAUDE_PROJECTS_DIR', self.kok)
        p.start()
        self.addCleanup(p.stop)
        engine._CACHE.clear()
        self.addCleanup(engine._CACHE.clear)
        self.okunan = []
        asil = engine._read_turns

        def say(f, stt, cached, alt):
            turns, offset = asil(f, stt, cached, alt)
            self.okunan.append((offset, len(turns)))
            return turns, offset
        p2 = mock.patch.object(engine, '_read_turns', say)
        p2.start()
        self.addCleanup(p2.stop)

    def scan(self):
        return engine._scan_turns(0)

    def yaz(self, metin, kip='a'):
        with open(self.f, kip, encoding='utf-8', newline='') as fh:
            fh.write(metin)
        # mtime çözünürlüğü kaba olan dosya sistemlerinde de "değişti" görünsün
        st = self.f.stat()
        os.utime(self.f, ns=(st.st_atime_ns, st.st_mtime_ns + len(self.okunan) + 1))

    def test_append_reads_only_the_new_bytes(self):
        self.yaz(_line('m1') + _line('m2'), 'w')
        self.assertEqual(len(self.scan()), 2)
        ilk = self.f.stat().st_size
        self.yaz(_line('m3'))
        turns = self.scan()
        self.assertEqual([t.mid for t in turns], ['m1', 'm2', 'm3'])
        self.assertEqual(engine._CACHE[str(self.f)][4], self.f.stat().st_size)
        self.assertEqual(engine._CACHE[str(self.f)][4] - ilk, len(_line('m3').encode()))

    def test_append_does_not_reparse_old_lines(self):
        self.yaz(_line('m1') + _line('m2'), 'w')
        self.scan()
        self.yaz(_line('m3'))
        with mock.patch.object(engine, '_turn_of', wraps=engine._turn_of) as sayac:
            self.scan()
        self.assertEqual(sayac.call_count, 1)

    def test_unchanged_file_is_not_opened(self):
        self.yaz(_line('m1'), 'w')
        self.scan()
        n = len(self.okunan)
        self.scan()
        self.assertEqual(len(self.okunan), n)

    def test_streamed_reply_completed_by_an_appended_line_keeps_first_time(self):
        self.yaz(_line('m1', out=3, ts='2026-12-04T10:00:00Z'), 'w')
        self.scan()
        self.yaz(_line('m1', out=40, ts='2026-12-04T10:00:09Z'))
        turns = self.scan()
        self.assertEqual(len(turns), 1)
        self.assertEqual(turns[0].out, 40)
        self.assertEqual(turns[0].ms, engine._iso_to_ms('2026-12-04T10:00:00Z'))

    def test_rewritten_file_is_read_from_the_start(self):
        self.yaz(_line('m1') + _line('m2'), 'w')
        self.scan()
        # aynı inode, daha uzun, ama eski devam noktası artık satır sonu değil
        self.yaz(_line('x1', model='claude-sonnet-5-5' + 'x' * 7) + _line('x2') + _line('x3'), 'w')
        self.assertEqual(sorted(t.mid for t in self.scan()), ['x1', 'x2', 'x3'])

    def test_truncated_file_is_read_from_the_start(self):
        self.yaz(_line('m1') + _line('m2'), 'w')
        self.scan()
        self.yaz(_line('k1'), 'w')
        self.assertEqual([t.mid for t in self.scan()], ['k1'])

    def test_half_written_last_line_is_picked_up_when_finished(self):
        tam = _line('m2')
        self.yaz(_line('m1') + tam[:25], 'w')
        self.assertEqual([t.mid for t in self.scan()], ['m1'])
        self.yaz(tam[25:])
        self.assertEqual([t.mid for t in self.scan()], ['m1', 'm2'])

    def test_complete_last_line_without_newline_counts_once(self):
        self.yaz(_line('m1') + _line('m2').rstrip('\n'), 'w')
        self.assertEqual([t.mid for t in self.scan()], ['m1', 'm2'])
        self.yaz('\n' + _line('m3'))
        self.assertEqual([t.mid for t in self.scan()], ['m1', 'm2', 'm3'])

    def test_bad_bytes_do_not_abort_the_file(self):
        with open(self.f, 'wb') as fh:
            fh.write(_line('m1').encode() + b'{"usage" \xff\xfe broken}\n' + _line('m2').encode())
        self.assertEqual([t.mid for t in self.scan()], ['m1', 'm2'])

    def test_cached_list_is_not_mutated_in_place(self):
        self.yaz(_line('m1'), 'w')
        self.scan()
        eski = engine._CACHE[str(self.f)][2]
        self.yaz(_line('m2'))
        self.scan()
        self.assertEqual(len(eski), 1)

    def test_repeated_strings_are_shared(self):
        self.yaz(_line('m1') + _line('m2'), 'w')
        a, b = self.scan()
        self.assertIs(a.model, b.model)
        self.assertIs(a.sid, b.sid)
        self.assertIs(a.ver, b.ver)


class PageCache(unittest.TestCase):
    def test_reader_releases_the_cache_after_each_file(self):
        tmp = Path(tempfile.mkdtemp()).resolve()
        (tmp / 'p').mkdir()
        (tmp / 'p' / 'a.jsonl').write_text(_line('m1'), encoding='utf-8')
        engine._CACHE.clear()
        self.addCleanup(engine._CACHE.clear)
        with mock.patch.object(engine, 'CLAUDE_PROJECTS_DIR', tmp), \
                mock.patch.object(paths, 'drop_page_cache') as drop:
            engine._scan_turns(0)
        self.assertEqual(drop.call_count, 1)

    @unittest.skipUnless(hasattr(os, 'posix_fadvise'), 'posix_fadvise yok')
    def test_advises_dontneed_for_the_whole_file(self):
        with tempfile.TemporaryFile() as fh, mock.patch.object(os, 'posix_fadvise') as adv, \
                mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop('USAGE_KEEP_PAGECACHE', None)
            paths.drop_page_cache(fh)
            adv.assert_called_once_with(fh.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)

    @unittest.skipUnless(hasattr(os, 'posix_fadvise'), 'posix_fadvise yok')
    def test_opt_out_and_errors_are_silent(self):
        with tempfile.TemporaryFile() as fh:
            with mock.patch.object(os, 'posix_fadvise') as adv, \
                    mock.patch.dict(os.environ, {'USAGE_KEEP_PAGECACHE': '1'}):
                paths.drop_page_cache(fh)
                adv.assert_not_called()
            with mock.patch.object(os, 'posix_fadvise', side_effect=OSError(22, 'x')):
                paths.drop_page_cache(fh)

    def test_platform_without_fadvise_is_a_no_op(self):
        with tempfile.TemporaryFile() as fh, mock.patch.object(paths, 'os') as sahte:
            sahte.environ = {}
            del sahte.posix_fadvise
            paths.drop_page_cache(fh)


RAW = {
    'five_hour': {'utilization': 5.0, 'resets_at': '2099-12-04T17:59:59+00:00'},
    'seven_day': {'utilization': 39.0, 'resets_at': '2099-12-10T04:00:00+00:00'},
    'limits': [
        {'kind': 'session', 'group': 'session', 'percent': 5, 'scope': None},
        {'kind': 'weekly_all', 'group': 'weekly', 'percent': 39, 'scope': None},
        {'kind': 'weekly_scoped', 'group': 'weekly', 'percent': 74, 'percent_precise': 74.3,
         'resets_at': '2099-12-10T04:00:00+00:00', 'is_active': True,
         'scope': {'model': {'id': None, 'display_name': 'Fable'}, 'surface': None}},
    ],
}


class ScopedParse(unittest.TestCase):
    def test_fable_row(self):
        self.assertEqual(live._parse_scoped(RAW), [
            {'kind': 'weekly_scoped', 'name': 'Fable', 'utilization': 74.3,
             'resets_at': '2099-12-10T04:00:00+00:00', 'active': True}])

    def test_falls_back_to_integer_percent(self):
        raw = {'limits': [{'kind': 'weekly_scoped', 'percent': 74,
                           'scope': {'model': {'display_name': 'Fable'}}}]}
        self.assertEqual(live._parse_scoped(raw)[0]['utilization'], 74.0)

    def test_surface_scope_and_junk(self):
        raw = {'limits': [None, 'x', {'kind': 'k', 'percent': True, 'scope': {'model': {}}},
                          {'kind': 'k', 'percent': 10, 'scope': {'model': None, 'surface': None}},
                          {'kind': 'k', 'percent': 10, 'scope': {'surface': 'cowork'}}]}
        self.assertEqual([r['name'] for r in live._parse_scoped(raw)], ['cowork'])
        for bad in (None, {}, {'limits': None}, {'limits': {}}, []):
            self.assertEqual(live._parse_scoped(bad), [])

    def test_no_money_field_survives(self):
        raw = json.loads(json.dumps(RAW))
        raw['limits'][2].update({'used_dollars': 12.5, 'limit_dollars': 99})
        self.assertNotIn('dollars', json.dumps(live._parse_scoped(raw)))


class ScopedFetch(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        for ad in ('_disk_cache_path', '_retry_path', '_statusline_path'):
            p = mock.patch.object(live, ad, lambda ad=ad: self.tmp / (ad + '.json'))
            p.start()
            self.addCleanup(p.stop)
        for ad, deger in (('_CACHE', None), ('_SCOPED', None), ('_SCOPED_TRY_AT', 0.0),
                          ('_RETRY_AT', 0.0)):
            p = mock.patch.object(live, ad, deger)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(live, '_read_token', lambda: ('tok', None, 'tier'))
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(live.limitseri, 'ekle', lambda *a, **k: None)
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.dict(os.environ, {}, clear=False)
        p.start()
        self.addCleanup(p.stop)
        os.environ.pop('USAGE_DEMO', None)

    def statusline(self, yas=0.0):
        at = time.time() - yas
        (self.tmp / '_statusline_path.json').write_text(json.dumps({'at': at, 'windows': {
            'five_hour': {'used_percentage': 5, 'resets_at': 4102444800, 'at': at},
            'seven_day': {'used_percentage': 39, 'resets_at': 4102444800, 'at': at}}}), encoding='utf-8')

    def ag(self, raw=RAW):
        return mock.patch.object(live, '_fetch_raw', return_value={
            'ok': True, 'error': None, 'raw': raw, 'rateLimitTier': 'tier',
            'windows': live._parse(raw)})

    def test_network_result_carries_scoped(self):
        with self.ag():
            res = live.fetch()
        self.assertEqual([(r['name'], r['utilization'], r['stale']) for r in res['scoped']],
                         [('Fable', 74.3, False)])

    def test_fresh_statusline_fetches_scoped_once_then_waits(self):
        self.statusline()
        with self.ag() as ag:
            res = live.fetch()
            live.fetch()
            live.fetch(force=True)
        self.assertEqual(ag.call_count, 1)
        self.assertEqual(res['source'], 'statusline')
        self.assertEqual(res['windows']['seven_day']['utilization'], 39.0)
        self.assertEqual(res['scoped'][0]['name'], 'Fable')

    def test_failed_refresh_is_not_retried_for_ten_minutes(self):
        self.statusline()
        with mock.patch.object(live, '_fetch_raw', return_value={
                'ok': False, 'error': 'x', 'reason': 'network', 'raw': None}) as ag:
            a = live.fetch()
            live.fetch()
        self.assertEqual(ag.call_count, 1)
        self.assertTrue(a['ok'])
        self.assertNotIn('scoped', a)

    def test_rate_limit_is_recorded_and_respected(self):
        self.statusline()
        with mock.patch.object(live, '_fetch_raw', return_value={
                'ok': False, 'error': 'HTTP 429', 'rateLimited': True, 'retryAfterSec': 900,
                'reason': 'rate_limited', 'raw': None}):
            res = live.fetch()
        self.assertTrue(res['ok'])                       # ana yüzdeler durum satırından
        self.assertGreater(live._RETRY_AT, time.time() + 800)
        live._SCOPED_TRY_AT = 0.0
        with self.ag() as ag:
            live.fetch()
        self.assertEqual(ag.call_count, 0)

    def test_old_reading_is_reused_from_disk_and_flagged_stale(self):
        eski = time.time() - live.SCOPED_STALE_SEC - 60
        live._save_disk_cache(eski, {'ok': True, 'raw': RAW, 'windows': live._parse(RAW)})
        self.statusline()
        with mock.patch.object(live, '_fetch_raw', return_value={
                'ok': False, 'error': 'x', 'reason': 'network', 'raw': None}):
            res = live.fetch()
        self.assertEqual(res['scoped'][0]['utilization'], 74.3)
        self.assertTrue(res['scoped'][0]['stale'])

    def test_recent_disk_reading_needs_no_network(self):
        live._save_disk_cache(time.time() - 60, {'ok': True, 'raw': RAW,
                                                 'windows': live._parse(RAW)})
        self.statusline()
        with self.ag() as ag:
            res = live.fetch()
        self.assertEqual(ag.call_count, 0)
        self.assertFalse(res['scoped'][0]['stale'])

    def test_account_without_scoped_limit_has_empty_list(self):
        raw = {k: v for k, v in RAW.items() if k != 'limits'}
        with self.ag(raw):
            res = live.fetch()
        self.assertEqual(res.get('scoped'), [])


class ScopedOverlay(unittest.TestCase):
    NOW = 1_800_000_000_000
    WEEK = 7 * 24 * 3600 * 1000

    def out(self, model=None):
        return {'weeklyModel': model}

    def row(self, pct=74.3, name='Fable', reset=None, stale=False):
        return {'kind': 'weekly_scoped', 'name': name, 'utilization': pct,
                'resets_at': (self.NOW + 3 * 86400_000) / 1000 if reset is None else reset,
                'active': True, 'stale': stale}

    def test_fills_weekly_model(self):
        out = self.out({'units': 9, 'rawTokens': 9, 'budget': 9, 'pct': None, 'name': 'opus'})
        engine._overlay_scoped(out, [self.row()], False, self.NOW, self.WEEK)
        b = out['weeklyModel']
        self.assertEqual((b['name'], b['pct'], b['live'], b['stale']),
                         ('Fable', 74.3, True, False))
        self.assertEqual(b['resetAtMs'], self.NOW + 3 * 86400_000)
        self.assertIsNone(b['units'])            # opus'un birimi Fable yüzdesinin yanında durmaz
        self.assertIsNone(b['budget'])

    def test_creates_the_bar_when_calibration_had_none(self):
        out = self.out(None)
        engine._overlay_scoped(out, [self.row()], False, self.NOW, self.WEEK)
        self.assertEqual(out['weeklyModel']['pct'], 74.3)

    def test_highest_of_several(self):
        out = self.out(None)
        engine._overlay_scoped(out, [self.row(20, 'A'), self.row(81, 'B'), self.row(50, 'C')],
                               False, self.NOW, self.WEEK)
        self.assertEqual(out['weeklyModel']['name'], 'B')

    def test_reading_older_than_its_reset_is_dropped(self):
        eski = {'pct': None, 'name': 'opus'}
        out = self.out(eski)
        engine._overlay_scoped(out, [self.row(reset=(self.NOW - 1000) / 1000)], False,
                               self.NOW, self.WEEK)
        self.assertIs(out['weeklyModel'], eski)

    def test_stale_from_either_side(self):
        for ana, satir in ((True, False), (False, True)):
            out = self.out(None)
            engine._overlay_scoped(out, [self.row(stale=satir)], ana, self.NOW, self.WEEK)
            self.assertTrue(out['weeklyModel']['stale'])

    def test_nothing_scoped_leaves_bar_alone(self):
        eski = {'pct': None, 'name': 'opus'}
        for sc in (None, [], [{'utilization': None}], ['x'], [{'utilization': True}]):
            out = self.out(eski)
            engine._overlay_scoped(out, sc, False, self.NOW, self.WEEK)
            self.assertIs(out['weeklyModel'], eski)


class LimitsRow(unittest.TestCase):
    def wire(self, model_pct=74.3, stale=False):
        bar = lambda p, **k: {'pct': p, 'resetAtMs': 1, 'stale': False, **k}
        return {'generatedAtMs': 1, 'thresholds': {'warn': 60, 'crit': 85}, 'providers': [{
            'id': 'claude', 'name': 'Claude Code', 'live': {'ok': True},
            'limits': {'session': bar(5.0), 'weekly': bar(39.0),
                       'weeklyModel': bar(model_pct, name='Fable', stale=stale)}}]}

    def test_fable_is_its_own_bar_and_drives_the_headline(self):
        row = summary.from_wire(self.wire())['rows'][0]
        self.assertEqual([(b['scope'], b['name'], b['pct']) for b in row['bars']],
                         [('session', None, 5.0), ('weekly', None, 39.0),
                          ('weeklyModel', 'Fable', 74.3)])
        self.assertEqual((row['pct'], row['scope'], row['level']), (74.3, 'weeklyModel', 'warn'))

    def test_stale_fable_does_not_drive_the_headline(self):
        row = summary.from_wire(self.wire(stale=True))['rows'][0]
        self.assertEqual((row['pct'], row['scope']), (39.0, 'weekly'))
        self.assertTrue(row['bars'][2]['stale'])


if __name__ == '__main__':
    unittest.main()
