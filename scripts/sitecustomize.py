import datetime
import os
import socket
import sqlite3
import time
import zlib
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import env  # noqa: E402

socket.setdefaulttimeout(120)

LOG = env.NET_LOG
CACHE_DB = env.SPOTIFY_CACHE_DB
# Состояние Spotify — у каждой роли (ключа) своё, см. env.py. Роль запроса —
# заголовок env.SPOTIFY_ROLE_HEADER (его ставит download.py), без него — lib.
ROLE_HEADER = env.SPOTIFY_ROLE_HEADER
BREAKER_FAILS = 5
BREAKER_MAX = 6 * 3600
PREMIUM_PAUSE = 3600
SPOTIFY_DAILY = env.SPOTIFY_DAILY
SLOW = 15.0
SLEEP_CAP = 45.0
PACE_MIN = 0.5
PACE_MAX = 3.0
PACE_STEP = 0.05
# Поиск живёт сутки: добивание раз в 1-2-4-8 дней должно СПРАШИВАТЬ ЗАНОВО,
# а не получать вчерашний ответ 'не найдено'. Внутри одного прогона кэш
# всё равно снимает повторы. Справочники (треки, альбомы по id) неизменны.
TTL_SEARCH = 86400
TTL_OBJECT = 90 * 86400

_orig_sleep = time.sleep


def _log(kind, url, elapsed, err=""):
    try:
        with open(LOG, "a") as f:
            f.write("%s %-6s %6.1fs %s %s\n" % (
                datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                kind, elapsed, str(url)[:110], err))
    except Exception:
        pass


# --------------------------------------------------------------- кэш Spotify
# Официальная рекомендация Spotify при упоре в лимит — кэшировать.
# track_for_id тратит 2 запроса на трек (трек + его альбом), причём альбом
# повторяется для каждой дорожки. Плюс ночное добивание переспрашивает одни
# и те же треки каждую ночь. Кэш убирает и то, и другое.
def _cache():
    try:
        db = sqlite3.connect(CACHE_DB, timeout=10)
        db.execute("create table if not exists c"
                   " (url text primary key, status int, body blob, ts int)")
        return db
    except Exception:
        return None


def _cache_get(url):
    db = _cache()
    if not db:
        return None
    try:
        row = db.execute("select status, body, ts from c where url=?", (url,)).fetchone()
        if not row:
            return None
        ttl = TTL_SEARCH if "/search" in url else TTL_OBJECT
        if time.time() - row[2] > ttl:
            return None
        return row[0], zlib.decompress(row[1])
    except Exception:
        return None
    finally:
        db.close()


def _cache_put(url, status, body):
    db = _cache()
    if not db:
        return
    try:
        db.execute("insert or replace into c values (?,?,?,?)",
                   (url, status, zlib.compress(body), int(time.time())))
        db.commit()
    except Exception:
        pass
    finally:
        db.close()


# ------------------------------------------------------- предохранитель
# Пока Spotify отдаёт 429, каждый запрос — потеря: ждём паузу, тратим бюджет,
# получаем отказ. Spotify в заголовке Retry-After сам говорит, сколько ждать —
# уважаем это и на время отключаемся, не трогая сеть вообще.
#
# Второй случай — 403 «Active premium subscription required for the owner of
# the app»: приложение в Development mode Spotify пускает, только пока у его
# владельца оплачен Premium. Это не на минуты, поэтому отключаемся сразу и на
# час, а причина пишется в файл третьим полем — её показывает пульт.
def _tag(role):
    """Пометка роли в net.log: строки ключа загрузки кончаются на [dl]."""
    return " [dl]" if role == "dl" else ""


def _breaker_until(role):
    try:
        return float(open(env.spotify_file("breaker", role)).read().split()[0])
    except Exception:
        return 0.0


def _breaker_fails(role):
    try:
        return int(open(env.spotify_file("breaker", role)).read().split()[1])
    except Exception:
        return 0


def _breaker_set(role, until, fails, why=""):
    try:
        with open(env.spotify_file("breaker", role), "w") as f:
            f.write(("%.0f %d %s" % (until, fails, why)).rstrip())
    except Exception:
        pass


def _breaker_open(role):
    return time.time() < _breaker_until(role)


LONG_BAN = 600   # с: Retry-After длиннее — Spotify выключил приложение надолго


def _breaker_hit(role, retry_after):
    # Retry-After на часы — это не «чуть подождать»: 2026-11-30 после тысячи
    # заявок Spotify ответил 15352 с. Ждать отказов подряд бессмысленно (любой
    # удачный ответ между ними сбрасывал счёт, и каждый трек импорта ждал по 45 с
    # на повторах) — отключаемся сразу на весь срок, не больше BREAKER_MAX
    try:
        ra = float(retry_after or 0)
    except ValueError:
        ra = 0.0
    if ra >= LONG_BAN:
        _breaker_trip(role, min(ra, BREAKER_MAX), "Spotify просит паузу %.0f мин" % (ra / 60))
        return
    fails = _breaker_fails(role) + 1
    until = 0.0
    if fails >= BREAKER_FAILS:
        wait = min(float(retry_after or 1800), BREAKER_MAX)
        until = time.time() + wait
        _log("BREAKER", "spotify отключён", wait, "после %d отказов подряд%s" % (fails, _tag(role)))
        fails = 0
    _breaker_set(role, until, fails)


def _breaker_trip(role, wait, why):
    _log("BREAKER", "spotify отключён", wait, why + _tag(role))
    _breaker_set(role, time.time() + wait, 0, why)


def _breaker_ok(role):
    if _breaker_fails(role) or _breaker_until(role):
        _breaker_set(role, 0.0, 0)


def _pmin(role):
    return env.SPOTIFY_PACE_MIN.get(role, PACE_MIN)


def _read_pace(role):
    try:
        return max(_pmin(role), float(open(env.spotify_file("pace", role)).read().strip()))
    except Exception:
        return _pmin(role)


_pace = {}    # роль -> пауза между запросами, с
_last = {}    # роль -> когда ушёл последний запрос (monotonic)


def _pace_of(role):
    if role not in _pace:
        _pace[role] = _read_pace(role)
    return _pace[role]


def _save_pace(role):
    try:
        with open(env.spotify_file("pace", role), "w") as f:
            f.write("%.2f" % _pace[role])
    except Exception:
        pass


def _slower(role):
    _pace[role] = min(_pace_of(role) * 1.5, PACE_MAX)
    _save_pace(role)


def _faster(role):
    if _pace_of(role) > _pmin(role):
        _pace[role] = max(_pmin(role), _pace[role] - PACE_STEP)
        _save_pace(role)


def _budget_ok(role):
    today = datetime.date.today().isoformat()
    day, used = today, 0
    budget_file = env.spotify_file("budget", role)
    try:
        day, raw = open(budget_file).read().split()
        used = int(raw)
    except Exception:
        pass
    if day != today:
        used = 0
    if used >= env.SPOTIFY_DAILY_ROLE.get(role, SPOTIFY_DAILY):
        return False
    try:
        with open(budget_file, "w") as f:
            f.write("%s %d" % (today, used + 1))
    except Exception:
        pass
    return True


def _req_log(role, url):
    """Каждый запрос к Spotify, ушедший в сеть: время, роль, вид (search
    isrc/upc/track, albums, tracks…) — чтобы видеть, на что уходит потолок."""
    try:
        path = url.split("/v1/", 1)[-1].split("?", 1)[0]
        kind = path.split("/")[0]
        if kind == "search":
            q = url.split("q=", 1)[-1].split("&", 1)[0]
            kind += ":" + (q.split("%3A", 1)[0] if "%3A" in q else "name")
        if os.path.exists(env.SPOTIFY_REQ_LOG) and os.path.getsize(env.SPOTIFY_REQ_LOG) > 5 * 2 ** 20:
            os.replace(env.SPOTIFY_REQ_LOG, env.SPOTIFY_REQ_LOG + ".1")
        with open(env.SPOTIFY_REQ_LOG, "a") as f:
            f.write("%s %s %s\n" % (datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), role, kind))
    except Exception:
        pass


def _throttle(role):
    wait = _pace_of(role) - (time.monotonic() - _last.get(role, 0.0))
    if wait > 0:
        _orig_sleep(wait)
    _last[role] = time.monotonic()


# Пауза хоста: MusicBrainz лежит — каждый запрос висит до таймаута (2026-11-30:
# 83–93 с на запрос, импорт шёл по минуте на трек). После сбоя или 5xx хост
# на HOST_PAUSE секунд «выключен»: запросы сразу отказывают, beets берёт
# кандидатов из Spotify/Deezer, а не стоит. Состояние — в файле: каждый трек
# импортируется отдельным процессом beet.
HOST_PAUSE = 600
_PAUSE_DIR = env.CONFIG_DIR


def _host_paused(host):
    try:
        return time.time() < float(open(os.path.join(_PAUSE_DIR, ".pause-" + host)).read().split()[0])
    except Exception:
        return False


def _host_pause(host, sec, why):
    try:
        with open(os.path.join(_PAUSE_DIR, ".pause-" + host), "w") as f:
            f.write("%.0f %s" % (time.time() + sec, why))
        _log("PAUSE", host, sec, why)
    except Exception:
        pass


# Deezer под нагрузкой режет домашний IP (403-страница вместо JSON), а через
# VPN в то же время отвечает. После отказа его запросы DEEZER_VIA_PROXY секунд
# идут через прокси (в compose api.deezer.com стоит в NO_PROXY — напрямую быстрее)
DEEZER_VIA_PROXY = 1800
_PROXY = os.environ.get("DEEZER_PROXY") or os.environ.get("HTTPS_PROXY") or ""

try:
    import requests
    import requests.adapters as _ra

    _orig_send = _ra.HTTPAdapter.send

    def _make_response(request, status, body):
        r = requests.models.Response()
        r.status_code = status
        r._content = body
        r.url = request.url
        r.request = request
        r.encoding = "utf-8"
        r.headers["Content-Type"] = "application/json"
        return r

    def _send(self, request, **kw):
        url = request.url or ""
        if "musicbrainz.org/ws/" in url and _host_paused("musicbrainz.org"):
            raise requests.exceptions.ConnectionError("musicbrainz на паузе после сбоя")
        if "api.deezer.com" in url and _PROXY:
            if _host_paused("deezer-direct") and not kw.get("proxies"):
                kw["proxies"] = {"http": _PROXY, "https": _PROXY}
            else:
                try:
                    r = _send_inner(self, request, **kw)
                except requests.exceptions.RequestException:
                    r = None
                if r is not None and r.status_code != 403:
                    return r
                _host_pause("deezer-direct", DEEZER_VIA_PROXY, "напрямую %s, иду через прокси"
                            % (r.status_code if r is not None else "сбой"))
                kw["proxies"] = {"http": _PROXY, "https": _PROXY}
        try:
            r = _send_inner(self, request, **kw)
        except requests.exceptions.RequestException:
            if "musicbrainz.org/ws/" in url:
                _host_pause("musicbrainz.org", HOST_PAUSE, "не отвечает")
            raise
        if "musicbrainz.org/ws/" in url and r.status_code >= 500:
            _host_pause("musicbrainz.org", HOST_PAUSE, "отвечает %d" % r.status_code)
        return r

    def _send_inner(self, request, **kw):
        url = request.url or ""
        spotify = "api.spotify.com" in url
        cacheable = spotify and request.method == "GET"
        role = "lib"
        if spotify:
            try:
                role = request.headers.pop(ROLE_HEADER, None) or "lib"
            except Exception:
                pass
            if role not in env.SPOTIFY_ROLES:
                role = "lib"

        if cacheable:
            hit = _cache_get(url)
            if hit:
                return _make_response(request, hit[0], hit[1])
        if spotify and _breaker_open(role):
            raise requests.exceptions.ConnectionError("spotify на паузе после отказов")
        if spotify:
            if not _budget_ok(role):
                _log("BUDGET", url, 0, "суточный лимит %d исчерпан%s"
                     % (env.SPOTIFY_DAILY_ROLE.get(role, SPOTIFY_DAILY), _tag(role)))
                raise requests.exceptions.ConnectionError("spotify daily budget exhausted")
            _throttle(role)
            _req_log(role, url)

        if not kw.get("timeout"):
            kw["timeout"] = (30, 120)
        try:
            request.headers["Connection"] = "close"
        except Exception:
            pass
        t = time.time()
        try:
            r = _orig_send(self, request, **kw)
        except Exception as e:
            _log("FAIL", url, time.time() - t, type(e).__name__)
            raise
        d = time.time() - t
        if spotify:
            if getattr(r, "status_code", 0) == 429:
                _slower(role)
                _breaker_hit(role, r.headers.get("Retry-After"))
                _log("429", url, d, "пауза -> %.2fs%s" % (_pace[role], _tag(role)))
            elif r.status_code == 403 and b"premium" in (r.content or b"").lower():
                _log("403", url, d, "у владельца приложения нет Premium" + _tag(role))
                _breaker_trip(role, PREMIUM_PAUSE, "нет Premium у владельца приложения")
            else:
                _faster(role)
                _breaker_ok(role)
                if cacheable and r.status_code in (200, 404):
                    try:
                        _cache_put(url, r.status_code, r.content)
                    except Exception:
                        pass
        if d >= SLOW:
            _log("SLOW", url, d)
        return r

    _ra.HTTPAdapter.send = _send
except Exception:
    pass


try:
    import urllib.request as _ur

    _orig_open = _ur.OpenerDirector.open

    def _open(self, fullurl, *a, **kw):
        u = getattr(fullurl, "full_url", fullurl)
        t = time.time()
        try:
            r = _orig_open(self, fullurl, *a, **kw)
        except Exception as e:
            _log("FAIL", u, time.time() - t, type(e).__name__)
            raise
        d = time.time() - t
        if d >= SLOW:
            _log("SLOW", u, d)
        return r

    _ur.OpenerDirector.open = _open
except Exception:
    pass


def _capped_sleep(sec):
    try:
        if sec and sec > SLEEP_CAP:
            _log("SLEEP", "ожидание урезано", float(sec), "-> %ds" % int(SLEEP_CAP))
            sec = SLEEP_CAP
    except Exception:
        pass
    return _orig_sleep(sec)


time.sleep = _capped_sleep

try:
    import faulthandler
    import signal
    faulthandler.register(signal.SIGUSR1, all_threads=True)
except Exception:
    pass
