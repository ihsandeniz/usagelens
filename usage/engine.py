#!/usr/bin/env python3
"""
Kullanım motoru (bağımsız — Odak Paneli/dashboard'dan tamamen ayrı).

İki boyut:
  1) LİMİT (FAZ 0): ~/.claude/projects/**/*.jsonl turn'lerinden AĞIRLIKLI birim → kullanıcının
     bir kez girdiği gerçek /usage %'siyle çapalanır. 5s oturum + 7g haftalık pencere, reset geri sayım.
  2) HARCAMA (FAZ 1): aynı turn'lere models.dev gerçek fiyatı uygulanır → Today/Yesterday/30g $ + per-model.

Kaynak dosyalar SADECE OKUNUR. Kalibrasyon kullanıcının state dizininde
(usage/platform.py; eski sürümlerin kod yanına yazdığı dosya da okunmaya devam eder). Stdlib-only.
"""
import json
import os
import sys
import threading
import time
from collections import namedtuple
from datetime import datetime, timedelta
from pathlib import Path

from . import pricing
from . import live
from . import platform as _paths
from . import settings as _settings

CLAUDE_PROJECTS_DIR  = Path.home() / '.claude' / 'projects'
# Kalibrasyon kullanıcının verisidir, kurulumun değil: kod salt-okunur bir yerde
# durabilir (PyInstaller, Program Files, /usr/lib). Eski sürümlerin kodun yanına
# yazdığı dosya, yenisi oluşana kadar okunmaya devam eder — kimse kalibrasyonunu
# kaybetmez. Ayrıntı: usage/platform.py
CALIB_PATH           = _paths.state_dir() / 'usage_calib.json'
LEGACY_CALIB_PATH    = Path(__file__).resolve().parent.parent / 'usage_calib.json'
USAGE_SESSION_WINDOW = 5 * 3600            # sn — 5 saatlik oturum limiti
USAGE_WEEKLY_WINDOW  = 7 * 24 * 3600       # sn — haftalık limit
# Kalibrasyondan gelen yüzde bunu aşarsa bütçe tahmini bayat/yanlış demektir —
# gerçekten limit aşımı değil. Üstünü "bilinmiyor" say (bkz. bar() içindeki not).
_CALIB_SANITY_PCT    = 110.0

_CACHE = {}                                # {path: (mtime, size, [Turn...], inode, offset)}
_LOCK  = threading.Lock()

# ms=epoch ms · model=ham model str · units=ağırlıklı birim · raw=ham token toplamı
# inp/out/cc/cr = fiyatlama için token bileşenleri · mid=dedup için message id
# sid=oturum (sessionId) · req=requestId · side=alt ajan (isSidechain ya da subagents/ yolu)
# ver=Claude Code sürümü — limit aralığı dökümü (limitseri.aralik_dokumu) için
# cc1h=cc'nin 1 saatlik önbelleğe yazılan kısmı (fiyatı 5 dakikalığın üstünde, bkz. pricing)
Turn = namedtuple('Turn', 'ms model units raw inp out cc cr mid sid req side ver cc1h',
                  defaults=('', '', False, '', 0))


def _dedup_key(t):
    """Aynı yanıtın tekrar satırları (akış parçaları, devam ettirilen oturuma kopyalanan
    geçmiş) bir kez sayılır. message.id yanıt başına tekildir → birincil anahtar; yoksa
    requestId. İkisi de yoksa tekilleştirilemez (None)."""
    if t.mid:
        return ('m', t.mid)
    if t.req:
        return ('r', t.req)
    return None


# ── ağırlık (limit boyutu — gerçek $ DEĞİL, kalibrasyon mutlak ölçeği düzeltir) ──
def _model_weight(model: str) -> float:
    m = (model or '').lower()
    if 'opus' in m or 'fable' in m: return 1.0
    if 'sonnet' in m: return 0.25
    if 'haiku' in m:  return 0.05
    return 0.5


def _short_model(model: str) -> str:
    m = (model or '').lower()
    for tag in ('opus', 'sonnet', 'haiku', 'fable'):
        if tag in m:
            return tag
    parts = m.split('-')
    return parts[1] if len(parts) > 1 else (m or 'model')


def _iso_to_ms(ts: str):
    try:
        return int(datetime.fromisoformat(ts.replace('Z', '+00:00')).timestamp() * 1000)
    except Exception:
        return None


def _turn_of(o: dict, alt_ajan_yolu: bool):
    """Bir transcript satırı → Turn ya da None (kullanım taşımıyorsa)."""
    msg = o.get('message')
    if not isinstance(msg, dict):
        return None
    u = msg.get('usage')
    ts = o.get('timestamp')
    if not isinstance(u, dict) or not ts:
        return None
    ms = _iso_to_ms(ts)
    if ms is None:
        return None
    model = msg.get('model', '')
    inp = u.get('input_tokens', 0) or 0
    out_ = u.get('output_tokens', 0) or 0
    cc  = u.get('cache_creation_input_tokens', 0) or 0
    cr  = u.get('cache_read_input_tokens', 0) or 0
    cc_bol = u.get('cache_creation')
    cc1h = (cc_bol.get('ephemeral_1h_input_tokens', 0) or 0) \
        if isinstance(cc_bol, dict) else 0
    raw = inp + out_ + cc + cr
    # Ağırlıklı limit birim heuristigi: output 4×, input 1×, cache_write (cc) 1×, cache_read (cr) 0.1×.
    # Bu ağırlıklar gerçek /usage % ile kalibrasyon dosyasında çapalanır (usage_calib.json).
    # Sayısal katsayıları değiştirmek kalibrasyon ilişkisini bozar — düzeltmeden önce live veriyle doğrula.
    units = _model_weight(model) * (out_ * 4 + inp + cc + cr * 0.1)
    # model / oturum / sürüm on binlerce turda aynı birkaç değerdir; json her satırda yeni
    # bir kopya üretir. intern tek kopyada toplar (bellekte duran tek şey bu Turn'ler).
    return Turn(ms, _intern(model), units, raw, inp, out_, cc, cr,
                msg.get('id') or '',
                _intern(o.get('sessionId') or ''),
                o.get('requestId') or '',
                o.get('isSidechain') is True or alt_ajan_yolu,
                _intern(o.get('version') or ''), cc1h)


def _intern(s):
    return sys.intern(s) if type(s) is str else s


def _read_turns(f, stt, cached, alt_ajan_yolu: bool):
    """Dosyanın turn'leri → (turns, offset). OSError çağırana çıkar.

    Transcript yalnız sona eklenir. Önceki okumadan bu yana büyümüşse yalnız eklenen
    kısım okunur: eskiden dosya her değiştiğinde baştan okunuyordu, açık bir oturumun
    onlarca MB'lık dosyası her yenilemede yeniden (ölçüm 2026-12-04: 8,5 saatte 13 GB okuma).
    `cached` = (mtime, size, turns, inode, offset) ya da None; liste yerinde değişmez
    (başka bir istek aynı anda eski listeyi okuyor olabilir)."""
    turns, offset = [], 0
    with open(f, 'rb') as fh:
        if (cached and len(cached) >= 5 and cached[3] == stt.st_ino
                and 0 < cached[4] <= stt.st_size and cached[1] <= stt.st_size):
            # Devam noktası hâlâ bir satır sonuysa dosya yeniden yazılmamıştır.
            fh.seek(cached[4] - 1)
            if fh.read(1) == b'\n':
                turns, offset = list(cached[2]), cached[4]
            else:
                fh.seek(0)
        # aynı dosyada dedup anahtarı → turns'teki sıra
        sira = {dk: i for i, dk in enumerate(map(_dedup_key, turns)) if dk is not None}
        for line in fh:
            tam = line.endswith(b'\n')
            o = None
            if b'"usage"' in line:
                try:
                    o = json.loads(line)
                except ValueError:       # UnicodeDecodeError dahil
                    o = None
            if not tam and o is None and b'"usage"' in line:
                break                    # yazımı süren son satır: sonraki turda yeniden okunur
            offset += len(line)
            if not isinstance(o, dict):
                continue
            t = _turn_of(o, alt_ajan_yolu)
            if t is None:
                continue
            # Bir yanıt birkaç satıra yazılır; output_tokens son satırda
            # tamamlanır (Haiku 5.5'te ilk satır gerçeğin 3,5'te biri, ölçüm
            # 2026-11-05). Zaman ilk satırdan kalır, sayılar son satırdan.
            dk = _dedup_key(t)
            if dk in sira:
                i = sira[dk]
                turns[i] = t._replace(ms=turns[i].ms)
            else:
                if dk is not None:
                    sira[dk] = len(turns)
                turns.append(t)
        _paths.drop_page_cache(fh)
    return turns, offset


def _scan_turns(since_ms: int):
    """since_ms'ten yeni turn'ler (dedup'lı). Dosya-mtime cache'li."""
    out = []
    if not CLAUDE_PROJECTS_DIR.exists():
        return out
    cutoff_mtime = (since_ms / 1000) - 3600            # biraz pay
    seen = {}                                          # dedup anahtarı → out'taki sıra

    def _walk_jsonl(root: Path):
        """Recursively yield .jsonl file paths using os.scandir (stat-cached DirEntry)."""
        try:
            for entry in os.scandir(root):
                if entry.is_file(follow_symlinks=False) and entry.name.endswith('.jsonl'):
                    yield Path(entry.path)
                elif entry.is_dir(follow_symlinks=False):
                    yield from _walk_jsonl(Path(entry.path))
        except OSError:
            pass

    for f in _walk_jsonl(CLAUDE_PROJECTS_DIR):
        try:
            stt = f.stat()
        except OSError:
            continue
        alt_ajan_yolu = 'subagents' in f.relative_to(CLAUDE_PROJECTS_DIR).parts[:-1]
        if stt.st_mtime < cutoff_mtime:
            continue
        key = str(f)
        with _LOCK:
            cached = _CACHE.get(key)
        if cached and cached[0] == stt.st_mtime and cached[1] == stt.st_size:
            turns = cached[2]
        else:
            try:
                turns, offset = _read_turns(f, stt, cached, alt_ajan_yolu)
            except OSError:
                continue
            with _LOCK:
                _CACHE[key] = (stt.st_mtime, stt.st_size, turns, stt.st_ino, offset)
        for t in turns:
            if t.ms < since_ms:
                continue
            key = _dedup_key(t)
            if key is not None:
                if key in seen:
                    # Aynı yanıtın başka dosyadaki kopyası (devam ettirilen oturum). Yarım
                    # kalmış kopya önce taransa da tam olan sayılır.
                    if t.out > out[seen[key]].out:
                        out[seen[key]] = t
                    continue
                seen[key] = len(out)
            out.append(t)
    return out


# ── kalibrasyon dosyası ──────────────────────────────────────────────────────
def _load_calib() -> dict:
    path = _paths.pick_existing(CALIB_PATH, LEGACY_CALIB_PATH)
    if not path.exists():
        return {}
    try:
        d = json.loads(path.read_text(encoding='utf-8'))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _save_calib(d: dict) -> bool:
    # Okuma eski konumu da kabul eder, yazma her zaman yeni konuma gider — göç
    # kullanıcı bir şey yapmadan, ilk kaydetmede kendiliğinden tamamlanır.
    try:
        _paths.atomic_write_text(CALIB_PATH, json.dumps(d, ensure_ascii=False, indent=2))
        return True
    except Exception:
        return False


def _roll_reset(reset_ms: int, window_ms: int, now_ms: int) -> int:
    if not reset_ms:
        return reset_ms
    while now_ms >= reset_ms:
        reset_ms += window_ms
    return reset_ms


def _top_model(turns, since_ms):
    agg = {}
    for t in turns:
        if t.ms >= since_ms:
            n = _short_model(t.model)
            agg[n] = agg.get(n, 0) + t.units
    return max(agg, key=agg.get) if agg else None


def _compute_forecast(pct, elapsed_ms, reset_at_ms, now_ms, window_ms):
    """
    Proaktif forecast hesabı: bu hızla ne zaman dolar?

    Args:
        pct: mevcut yüzde (0-100)
        elapsed_ms: pencere başından bu yana geçen süre (ms)
        reset_at_ms: reset zamanı (epoch ms)
        now_ms: şu an (epoch ms)
        window_ms: pencere süresi (ms) — oturum 5h, hafta 7d

    Returns:
        dict: {willExceed: bool, etaMs: int|None, etaText: str|None}
        — willExceed: true ise reset öncesinde dolar
        — etaMs: dolar zamanı (epoch ms), None ise hesaplayamadık
        — etaText: "2g 4s" formatta metin, None ise gösterme

    Güven kapısı:
        — elapsed < %5 pencere (gürültü) → forecast=null
        — pct < %2 (başında) → forecast=null
        — pct >= 99 (yaklaşan) → göster ama emin
    """
    # Güven kapısı
    if pct is None or pct < 0:
        return {'willExceed': False, 'etaMs': None, 'etaText': None}

    if elapsed_ms is None or elapsed_ms < 0:
        return {'willExceed': False, 'etaMs': None, 'etaText': None}

    # Pencere çok yeni başladı → gürültülü
    min_elapsed = max(window_ms * 0.05, 300_000)  # %5 veya 5 dakika, hangisi büyükse
    if elapsed_ms < min_elapsed:
        return {'willExceed': False, 'etaMs': None, 'etaText': None}

    # Yüzde çok düşük → gürültülü
    if pct < 2.0:
        return {'willExceed': False, 'etaMs': None, 'etaText': None}

    # Burn rate hesapla: %/ms
    burn_rate = pct / elapsed_ms  # unit: percent points per ms

    # Kalan yüzdeyi tüketme süresi (ms)
    remaining_pct = 100.0 - pct
    if burn_rate <= 0:
        return {'willExceed': False, 'etaMs': None, 'etaText': None}

    time_to_full_ms = remaining_pct / burn_rate
    projected_full_at = now_ms + time_to_full_ms

    # Reset'ten ÖNCE dolar mı?
    will_exceed = projected_full_at < reset_at_ms if reset_at_ms else False

    if not will_exceed:
        return {'willExceed': False, 'etaMs': None, 'etaText': None}

    # ETA text'i oluştur
    eta_sec = int(time_to_full_ms / 1000)
    if eta_sec < 0:
        eta_sec = 0

    days = eta_sec // 86400
    hours = (eta_sec % 86400) // 3600
    minutes = (eta_sec % 3600) // 60
    seconds = eta_sec % 60

    # "s" saat için belirsizdi: "69s 16dk" saniye ya da gün gibi okunuyordu.
    parts = []
    if days > 0:
        parts.append(f'{days}d')
    if hours > 0:
        parts.append(f'{hours}h')
    if days == 0 and (minutes > 0 or hours == 0):
        parts.append(f'{minutes}m')
    if seconds > 0 and days == 0 and hours == 0 and minutes < 5:
        parts.append(f'{seconds}s')

    eta_text = f'full in ≈ {" ".join(parts)}' if parts else 'full ≈ now'

    return {
        'willExceed': True,
        'etaMs': int(projected_full_at),
        'etaText': eta_text,
    }


# ── FAZ 0: LİMİTLER ──────────────────────────────────────────────────────────
def compute_usage() -> dict:
    if os.environ.get('USAGE_DEMO') == '1':
        from . import demo
        return demo.compute_usage()
    now_ms = int(time.time() * 1000)
    calib  = _load_calib()
    sess_win = USAGE_SESSION_WINDOW * 1000
    week_win = USAGE_WEEKLY_WINDOW * 1000

    sess_reset = _roll_reset(int(calib.get('sessionResetAtMs') or 0), sess_win, now_ms)
    week_reset = _roll_reset(int(calib.get('weeklyResetAtMs')  or 0), week_win, now_ms)
    if calib and (sess_reset != calib.get('sessionResetAtMs') or week_reset != calib.get('weeklyResetAtMs')):
        calib['sessionResetAtMs'] = sess_reset
        calib['weeklyResetAtMs']  = week_reset
        _save_calib(calib)

    sess_start = (sess_reset - sess_win) if sess_reset else (now_ms - sess_win)
    week_start = (week_reset - week_win) if week_reset else (now_ms - week_win)

    turns = _scan_turns(min(sess_start, week_start))
    sess_u = sum(t.units for t in turns if t.ms >= sess_start)
    sess_r = sum(t.raw   for t in turns if t.ms >= sess_start)
    week_u = sum(t.units for t in turns if t.ms >= week_start)
    week_r = sum(t.raw   for t in turns if t.ms >= week_start)

    mname = (calib.get('weeklyModelName') or _top_model(turns, week_start) or '')
    mod_u = sum(t.units for t in turns if t.ms >= week_start and mname and mname in (t.model or '').lower())
    mod_r = sum(t.raw   for t in turns if t.ms >= week_start and mname and mname in (t.model or '').lower())

    def bar(units, raw, budget, reset_ms, window_ms=None):
        pct = round(units / budget * 100, 1) if budget else None
        # A calibration-derived percentage way past 100 doesn't mean "you blew
        # through your limit" — it means the calibrated budget is wrong (stale
        # calibration, plan change, a new machine). Reporting 410% as a red
        # CRIT badge is a confident lie; "unknown" is the honest answer. The
        # live overlay, when it succeeds, overwrites this with the real number.
        suspect = pct is not None and pct > _CALIB_SANITY_PCT
        if suspect:
            pct = None
        forecast = None
        if pct is not None and reset_ms and window_ms:
            window_start_ms = reset_ms - window_ms
            elapsed_ms = now_ms - window_start_ms
            forecast = _compute_forecast(pct, elapsed_ms, reset_ms, now_ms, window_ms)
        return {
            'units':      int(units),
            'rawTokens':  int(raw),
            'budget':     int(budget) if budget else None,
            'pct':        pct,
            'calibSuspect': suspect or None,
            'resetAtMs':  reset_ms or None,
            'resetInSec': int((reset_ms - now_ms) / 1000) if reset_ms else None,
            'forecast':   forecast,
        }

    out = {
        'updated':     datetime.now().strftime('%H:%M:%S'),
        'calibrated':  bool(calib.get('sessionBudget') or calib.get('weeklyBudget')),
        'source':      'calibration',
        'session':     bar(sess_u, sess_r, calib.get('sessionBudget'),      sess_reset, sess_win),
        'weeklyAll':   bar(week_u, week_r, calib.get('weeklyBudget'),        week_reset, week_win),
        'weeklyModel': {**bar(mod_u, mod_r, calib.get('weeklyModelBudget'),  week_reset, week_win), 'name': mname} if mname else None,
        # Eşik artık bir tercih dosyasında (FAZ 6/B, usage/settings.py); eski kalibrasyon
        # dosyasına yazmış olanlar oradan okunmaya devam eder — kimse ayarını kaybetmez.
        'thresholds':  _settings.thresholds(),
    }
    _overlay_live(out, now_ms)
    return out


def _reset_in(resets_at, now_ms):
    """resets_at (ISO str veya epoch s/ms) → (resetAtMs, resetInSec)."""
    if resets_at is None:
        return None, None
    ms = None
    if isinstance(resets_at, str):
        ms = _iso_to_ms(resets_at)
    elif isinstance(resets_at, (int, float)):
        ms = int(resets_at * 1000) if resets_at < 1e12 else int(resets_at)
    if ms is None:
        return None, None
    return ms, int((ms - now_ms) / 1000)


def _statusline_state():
    try:
        from . import claude_statusline
        return claude_statusline.probe().get('state')
    except Exception:
        return None


def live_hint(lv: dict):
    """Canlı limit neden yok / ne zaman gelir — tek sade cümle (İngilizce; panel kendi
    diliyle `code`'dan kurar). Her zaman nesne (wire şekli sabit); canlı ve tazeyse
    `{'code': None, 'text': None}`."""
    none = {'code': None, 'text': None}
    if not isinstance(lv, dict):
        return none
    if lv.get('ok') and not lv.get('stale'):
        return none
    sl = lv.get('statusline')
    retry = lv.get('retryAtMs')
    wait = ''
    if lv.get('rateLimited') and isinstance(retry, (int, float)):
        mins = max(1, round((retry / 1000 - time.time()) / 60))
        wait = f" Anthropic's usage endpoint asked us to wait ~{mins} min before asking again."
    if sl == 'present':
        return {'code': 'sl_waiting', 'text': 'Status line is installed — live limits appear '
                'after your next message in Claude Code.' + wait}
    if sl == 'no-claude':
        return {'code': 'no_claude', 'text': 'Claude Code is not set up on this machine, so there '
                'are no live limits — spend still works.'}
    return {'code': 'sl_missing', 'text': 'Live limits need one setup step: run `usage-tracker '
            'setup` (or ./setup.sh) and accept "Show live limits". They appear after your next '
            'Claude Code message.' + wait}


def _overlay_live(out: dict, now_ms: int):
    """Anthropic'in canlı gerçek utilization %'sini limit barlarına bindir (kalibrasyonsuz)."""
    lv = live.fetch()
    out['live'] = {'ok': lv.get('ok'), 'error': lv.get('error'), 'cached': lv.get('cached'),
                   'fetchedAtMs': lv.get('fetchedAtMs'), 'ageSec': lv.get('ageSec'),
                   'stale': bool(lv.get('stale')), 'rateLimited': lv.get('rateLimited'),
                   'rateLimitTier': lv.get('rateLimitTier'),
                   # son iyi değer gösterilirken ağın neden düştüğü + 429'da tekrar deneme anı;
                   # bunlar olmadan panel "donuk" görünür ama sebep söylemez
                   'staleReason': lv.get('staleReason'), 'retryAtMs': lv.get('retryAtMs'),
                   # 'statusline' = Claude Code'un kendi cevaplarından (ağsız), 'api' = oauth/usage
                   'source': lv.get('source') or ('api' if lv.get('ok') else None),
                   'reason': lv.get('reason') or ('ok' if lv.get('ok') else None)}
    # Canlı yüzde yoksa panel "neden yok, ne yapmalı" cümlesini bundan kurar: durum satırı
    # kurulu değilse çözüm bir kurulum adımıdır, 429 bitişini beklemek değil.
    out['live']['statusline'] = _statusline_state()
    out['live']['hint'] = live_hint(out['live'])
    if not lv.get('ok'):
        return
    stale = bool(lv.get('stale'))
    windows = lv.get('windows') or {}

    def apply(bar, win_key, window_ms=None):
        w = windows.get(win_key)
        if not bar or not w or w.get('utilization') is None:
            return
        bar['pct'] = w['utilization']
        bar['live'] = True
        # Bindirilen sayının yaşı barın kendisinde durur. Ağ kesildiğinde `live.py` son iyi
        # kaydı 'stale' işaretiyle göstermeye devam eder — bir GÖSTERİM için doğru karar,
        # ama aynı sayı `guard`'ın kararına da giriyordu ve orada işaretsizdi: 7 gün önce
        # donmuş %5, "güvenle devam" diye okunuyordu (2026-08-12 ölçümü). İşaret artık
        # wire'a kadar geliyor, karar veren yüzey görmezden gelemiyor.
        bar['stale'] = stale
        rms, rsec = _reset_in(w.get('resets_at'), now_ms)
        if rms:
            bar['resetAtMs'], bar['resetInSec'] = rms, rsec
        if w.get('remaining') is not None:
            bar['remaining'] = w['remaining']
        # Tahmin kalibrasyon yüzdesinden hesaplanmıştı; yüzde değiştiyse tahmin de değişir.
        # Eskisini bırakmak, ekranda görünen sayıyla uyuşmayan bir "ne zaman dolar" demekti.
        reset_ms = bar.get('resetAtMs')
        if window_ms and reset_ms:
            bar['forecast'] = _compute_forecast(bar['pct'], now_ms - (reset_ms - window_ms),
                                                reset_ms, now_ms, window_ms)

    sess_win = USAGE_SESSION_WINDOW * 1000
    week_win = USAGE_WEEKLY_WINDOW * 1000
    apply(out['session'],   'five_hour', sess_win)
    apply(out['weeklyAll'], 'seven_day', week_win)
    if out.get('weeklyModel'):
        mn = (out['weeklyModel'].get('name') or '').lower()
        apply(out['weeklyModel'], 'seven_day_opus' if 'opus' in mn else
              'seven_day_sonnet' if 'sonnet' in mn else 'seven_day', week_win)
    _overlay_scoped(out, lv.get('scoped'), stale, now_ms, week_win)
    out['source'] = 'live'
    out['calibrated'] = True     # canlı = kalibrasyona gerek yok


def _overlay_scoped(out: dict, scoped, stale: bool, now_ms: int, week_win: int):
    """Model başı haftalık sınırı ("Yalnızca Fable") `weeklyModel` barına yaz.

    Claude uygulaması haftalık sınırı iki satır gösterir: tüm modeller ve tek model. İkincisi
    daha erken dolabilir (2026-12-04: tüm %39, Fable %74) ve onu göstermeyen yüzey "rahatsın"
    der. Birden çok kapsamlı sınır varsa en dolu olan yazılır. Sıfırlanma anı geçmiş okuma
    artık geçerli değildir, yazılmaz."""
    best = None
    for s in scoped if isinstance(scoped, list) else []:
        pct = s.get('utilization') if isinstance(s, dict) else None
        if not isinstance(pct, (int, float)) or isinstance(pct, bool):
            continue
        rms, rsec = _reset_in(s.get('resets_at'), now_ms)
        if rms and rms <= now_ms:
            continue
        if best is None or pct > best[0]['utilization']:
            best = (s, rms, rsec)
    if best is None:
        return
    s, rms, rsec = best
    eski = out.get('weeklyModel') or {}
    ayni = (eski.get('name') or '').lower() == s['name'].lower()
    out['weeklyModel'] = {
        # units/budget kalibrasyondaki modele aittir; başka modelin yüzdesinin yanında durmaz
        'units': eski.get('units') if ayni else None,
        'rawTokens': eski.get('rawTokens') if ayni else None,
        'budget': eski.get('budget') if ayni else None,
        'pct': s['utilization'], 'calibSuspect': None,
        'resetAtMs': rms or None, 'resetInSec': rsec,
        'forecast': (_compute_forecast(s['utilization'], now_ms - (rms - week_win), rms,
                                       now_ms, week_win) if rms else None),
        'name': s['name'], 'live': True,
        'stale': bool(stale or s.get('stale')),
    }


def calibrate_usage(req) -> tuple:
    if not isinstance(req, dict):
        return False, 'invalid body'
    now_ms = int(time.time() * 1000)

    # Alan-bazlı parse — her alan kendi validation'ı
    try:
        sess_reset = int(req.get('sessionResetAtMs') or 0)
    except (TypeError, ValueError):
        return False, 'sessionResetAtMs invalid'

    try:
        week_reset = int(req.get('weeklyResetAtMs') or 0)
    except (TypeError, ValueError):
        return False, 'weeklyResetAtMs invalid'

    try:
        sess_pct = float(req.get('sessionPct') or 0)
    except (TypeError, ValueError):
        return False, 'sessionPct invalid'

    try:
        week_pct = float(req.get('weeklyAllPct') or 0)
    except (TypeError, ValueError):
        return False, 'weeklyAllPct invalid'

    try:
        mname = (req.get('weeklyModelName') or '').lower().strip()[:20] or None
    except (TypeError, ValueError, AttributeError):
        return False, 'weeklyModelName invalid'

    try:
        mod_pct = float(req.get('weeklyModelPct') or 0)
    except (TypeError, ValueError):
        return False, 'weeklyModelPct invalid'
    if sess_reset and not (now_ms - 3600_000 <= sess_reset <= now_ms + 6 * 3600_000):
        return False, 'session reset time out of range'
    if week_reset and not (now_ms - 3600_000 <= week_reset <= now_ms + 8 * 24 * 3600_000):
        return False, 'weekly reset time out of range'
    for p in (sess_pct, week_pct, mod_pct):
        if not (0 <= p <= 100):
            return False, 'percent must be between 0 and 100'

    sess_win = USAGE_SESSION_WINDOW * 1000
    week_win = USAGE_WEEKLY_WINDOW * 1000
    sess_start = (sess_reset - sess_win) if sess_reset else (now_ms - sess_win)
    week_start = (week_reset - week_win) if week_reset else (now_ms - week_win)
    turns = _scan_turns(min(sess_start, week_start))
    sess_u = sum(t.units for t in turns if t.ms >= sess_start)
    week_u = sum(t.units for t in turns if t.ms >= week_start)
    mod_u  = sum(t.units for t in turns if t.ms >= week_start and mname and mname in (t.model or '').lower()) if mname else 0

    calib = _load_calib()
    calib['sessionResetAtMs']  = sess_reset
    calib['weeklyResetAtMs']   = week_reset
    calib['sessionBudget']     = round(sess_u / (sess_pct / 100)) if sess_pct > 0 and sess_u > 0 else None
    calib['weeklyBudget']      = round(week_u / (week_pct / 100)) if week_pct > 0 and week_u > 0 else None
    calib['weeklyModelName']   = mname
    calib['weeklyModelBudget'] = round(mod_u / (mod_pct / 100)) if mname and mod_pct > 0 and mod_u > 0 else None
    calib['calibratedAtMs']    = now_ms
    # Eşik kalibrasyonun bir parçası değil, bir tercih — sahibi settings.py (FAZ 6/B).
    # Bu uç eskiden eşiği de kabul ediyordu; sözleşmeyi bozmamak için hâlâ kabul ediyor,
    # ama yazma tek yerden geçiyor (aynı doğrulama, tek dosya).
    th = req.get('thresholds')
    if isinstance(th, dict):
        _settings.save_settings({'thresholds': th})
    ok = _save_calib(calib)
    return (ok, None if ok else 'kaydedilemedi')


# ── FAZ 1: GERÇEK $ HARCAMA ──────────────────────────────────────────────────
def _day_start_ms(dt: datetime) -> int:
    return int(datetime(dt.year, dt.month, dt.day).timestamp() * 1000)


def _days_back_start_ms(now: datetime, days: int) -> int:
    """`days` takvim günü öncesinin yerel gece yarısı.

    Sabit 86.400.000 ms çıkarmak yerel günün her zaman 24 saat olduğunu varsayar; DST
    uygulayan bölgelerde geçiş günü 23 veya 25 saattir. Eski hesapla "dün" penceresi bir
    saat kayıyor, o saatteki harcama yanlış güne düşüyor ve 30 günlük listede bir tarih ya
    tekrarlanıyor ya atlanıyordu. Türkiye 2016'dan beri sabit UTC+3 — bu kusur yayınlanan
    aracı DST bölgesinde çalıştıran herkesi etkiliyordu.

    Naif datetime aritmetiği takvimseldir (gün bileşenini kaydırır); yerel saat farkını
    `timestamp()` çözer. Sıra bu yüzden önce tarih, sonra gece yarısı.
    """
    return _day_start_ms(now - timedelta(days=days))


def compute_spend(days: int = 30) -> dict:
    """Today / Yesterday / son N gün gerçek $ + per-model + per-day kırılım (yerel gün sınırı)."""
    if os.environ.get('USAGE_DEMO') == '1':
        from . import demo
        return demo.compute_spend(days)
    now = datetime.now()
    now_ms = int(now.timestamp() * 1000)
    today_start = _day_start_ms(now)
    yday_start  = _days_back_start_ms(now, 1)
    window_start = _days_back_start_ms(now, days - 1)

    turns = _scan_turns(window_start)

    today = yesterday = total = 0.0
    by_model = {}     # full model -> {usd, tokens{...}, source, short}
    by_day = {}       # 'YYYY-MM-DD' -> usd
    estimated = set()
    unknown_tokens = {}  # model -> fiyatlanamayan token; $ toplamına dahil edilmez
    tokens_total = {'input': 0, 'output': 0, 'cache_write': 0, 'cache_read': 0}

    for t in turns:
        usd, source = pricing.turn_cost_usd(t.inp, t.out, t.cc, t.cr, t.model, cc1h=t.cc1h)
        day_key = datetime.fromtimestamp(t.ms / 1000).strftime('%Y-%m-%d')
        # `unknown` fiyatın sıfır olduğu anlamına gelmez. Bilinen kısmı bir taban
        # (floor) olarak tut; fiyatlanamayan tokenları aşağıda ayrıca yayınla.
        if source != 'unknown':
            total += usd
            if t.ms >= today_start:
                today += usd
            elif t.ms >= yday_start:
                yesterday += usd
            by_day[day_key] = by_day.get(day_key, 0.0) + usd

        mk = t.model or '(bilinmiyor)'
        e = by_model.setdefault(mk, {
            'usd': 0.0, 'source': source, 'short': _short_model(t.model),
            'tokens': {'input': 0, 'output': 0, 'cache_write': 0, 'cache_read': 0},
        })
        e['usd'] += usd
        e['tokens']['input']       += t.inp
        e['tokens']['output']      += t.out
        e['tokens']['cache_write'] += t.cc
        e['tokens']['cache_read']  += t.cr
        tokens_total['input']       += t.inp
        tokens_total['output']      += t.out
        tokens_total['cache_write'] += t.cc
        tokens_total['cache_read']  += t.cr
        if source == 'estimate':
            estimated.add(mk)
        elif source == 'unknown':
            unknown_tokens[mk] = unknown_tokens.get(mk, 0) + t.raw

    model_list = sorted(
        ({'model': k, **v, 'usd': round(v['usd'], 4)} for k, v in by_model.items()
         if pricing._norm(k) not in ('', '<synthetic>', 'synthetic')),
        key=lambda x: x['usd'], reverse=True,
    )
    # Takvim günleri — sabit 24 saatlik adımlar DST geçişinde bir tarihi iki kez üretiyordu.
    day_list = [{'day': d, 'usd': round(by_day.get(d, 0.0), 4)}
                for d in ((now - timedelta(days=offset)).strftime('%Y-%m-%d')
                          for offset in range(days - 1, -1, -1))]

    return {
        'currency':      'USD',
        'updated':       now.strftime('%H:%M:%S'),
        'windowDays':    days,
        'today':         round(today, 4),
        'yesterday':     round(yesterday, 4),
        'total':         round(total, 4),
        'tokensTotal':   tokens_total,
        'byModel':       model_list,
        'byDay':         day_list,
        # Fiyatlar nereden geldi + güvenilir mi. Katalog eksik/bayatsa buradaki `warning`
        # doludur ve yüzeyler onu göstermek zorundadır — sessiz $0 yasak (B1).
        'catalog':       pricing.catalog_status(),
        'priceComplete': not estimated and not unknown_tokens,
        'estimatedModels': sorted(estimated),
        'unknownPriceModels': [
            {'model': model, 'tokens': unknown_tokens[model]}
            for model in sorted(unknown_tokens)
        ],
        'note': '1M-context (opus[1m]) premium and batch/service_tier discounts are not separated; '
                'estimate models can be corrected via price_overrides.json; tokens with unknown '
                'prices are not included in the $ total.',
    }


# ── /v1/usage — interop wire-format (overlay/waybar/eww için stabil sözleşme) ──
def usage_wire(include_hidden: bool = False) -> dict:
    if os.environ.get('USAGE_DEMO') == '1':
        from . import demo
        return demo.usage_wire()
    now_ms = int(time.time() * 1000)
    limits = compute_usage()
    spend  = compute_spend(30)

    def limit_bar(b):
        if not b:
            return None
        # 'used' = v0.2.0'da yayınlanan interop alan adı — dış tüketiciler (eww/tray/kullanıcı
        # scriptleri) buna bağlı, kaldırma. 'units' /api/usage ile aynı adı taşısın diye EK
        # olarak veriliyor; ikisi aynı değer. Tek ada indirme v0.3.0 (kırıcı) işi.
        #
        # 'forecast' burada DÜŞÜYORDU: compute_usage() hesaplıyor, bu fonksiyon kopyalamıyordu.
        # Alan yalnız demo wire'ında vardı ve golden şema demo'dan üretildiği için 195 testin
        # hiçbiri fark etmedi — panel, waybar ve tepsi üçü de okuduğu hâlde "limit dolacak"
        # uyarısı gerçek kullanıcıda hiç görünmedi (2026-08-12 ölçümü).
        # 'live'/'stale': sayının canlı uçtan mı geldiği ve tazeliği — karar veren yüzeyler
        # (guard) için wire'daki tek bayatlık işareti.
        return {'pct': b.get('pct'), 'used': b.get('units'), 'units': b.get('units'),
                'budget': b.get('budget'), 'calibSuspect': b.get('calibSuspect'),
                'resetAtMs': b.get('resetAtMs'), 'resetInSec': b.get('resetInSec'),
                'forecast': b.get('forecast'),
                'live': bool(b.get('live')), 'stale': bool(b.get('stale'))}

    claude = {
        'id': 'claude', 'name': 'Claude Code',
        'calibrated': limits['calibrated'],
        'live': limits.get('live'),
        'limits': {
            'session': limit_bar(limits['session']),
            'weekly':  limit_bar(limits['weeklyAll']),
            'weeklyModel': ({**limit_bar(limits['weeklyModel']), 'name': limits['weeklyModel']['name']}
                            if limits.get('weeklyModel') else None),
            'thresholds': limits['thresholds'],
        },
        'spend': {
            'currency': spend['currency'],
            'today': spend['today'], 'yesterday': spend['yesterday'], 'last30d': spend['total'],
            'byModel': [{'model': m['model'], 'short': m['short'], 'usd': m['usd'], 'source': m['source']}
                        for m in spend['byModel']],
            'priceComplete': spend['priceComplete'],
            'estimatedModels': spend['estimatedModels'],
            'unknownPriceModels': spend['unknownPriceModels'],
            'catalog': spend.get('catalog'),
        },
    }
    return {
        'schema': 'usage/v1',
        'generatedAtMs': now_ms,
        'generatedAt': datetime.now().isoformat(timespec='seconds'),
        # Eşik global bir görüntüleme politikasıdır, Claude'un bir özelliği değil: waybar
        # kotayı da, quota kartlarını da aynı warn/crit ile renklendiriyor. Üst seviyede
        # olmadığı için üç yüzey de kendi sabitini taşıyordu ve sunucu eşiği değiştirse
        # sessizce sapıyorlardı (Y6). `providers[0].limits.thresholds` uyumluluk için kalır.
        'thresholds': limits['thresholds'],
        'providers': [claude] + compute_providers(30, include_hidden=include_hidden),   # + codex/ollama/openrouter (FAZ 2)
    }


# ── FAZ 2: ÇOK-SAĞLAYICI ──────────────────────────────────────────────────────
def compute_providers(days: int = 30, include_hidden: bool = False,
                      only_hidden: bool = False) -> list:
    """Claude dışı sağlayıcı kartları (openrouter/codex/ollama). Yapılandırılmamış olan
       kart açmaz. Adaptör paketi kendi TTL cache'ini tutar."""
    if os.environ.get('USAGE_DEMO') == '1':
        from . import demo
        return demo.collect(days)
    try:
        from . import viewconfig
        from .providers import collect
        hidden = set(viewconfig.get_config().get('hidden_providers') or ()) \
            - set(viewconfig.PROTECTED_PROVIDERS)
        # Gizli kartın sağlayıcısına istek gitmez (API-F001); Claude gizlenemez. Yalnız açıkça
        # "hepsi" istenince (`providers --all`, `/v1/usage?all=1`) gizliler de sorgulanır.
        if only_hidden:
            return collect(days, only=hidden) if hidden else []
        return collect(days, skip=() if include_hidden else hidden)
    except Exception:
        return []


if __name__ == '__main__':
    # elle doğrulama: python3 -m usage.engine
    import pprint
    print('=== LIMITS ==='); pprint.pprint(compute_usage())
    print('\n=== SPEND (30d) ==='); s = compute_spend(30)
    print(f"Today ${s['today']} · Yesterday ${s['yesterday']} · 30d ${s['total']} · complete={s['priceComplete']}")
    for m in s['byModel']:
        print(f"  {m['model']:34s} [{m['source']:8s}] ${m['usd']:.4f}")
