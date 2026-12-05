#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Дискография исполнителя против фонотеки: что уже есть, что скачать.

Источник — Deezer. Открытый API без ключа, и главное: ISRC у каждой дорожки
приходит прямо в списке треков альбома, одним запросом. У Spotify ISRC
отдаётся только поштучно, по запросу на трек и из суточного лимита, а поиск
по имени у Deezer ненадёжен («Eminem» находил «Emine'm»), поэтому
исполнителя подтверждаем пересечением с фонотекой.

Разбор каждой дорожки, по порядку (порядок важен). Решение, принятое в
пульте, хранится рядом с вердиктом (release_tracks.decision) и при повторном
разборе не затирается — вопрос второй раз не задаётся.

  1. ISRC уже встречался     -> повтор внутри дискографии: сингл, вошедший в
     в этой дискографии         альбом, приходит вместе с альбомом
  2. тот же ISRC в фонотеке  -> есть
  3. пометка версии          -> другая версия: инструментал, ремикс, live…
                                По умолчанию не качаем. Пометка побеждает
                                отпечаток: инструментал и вокал рэп-трека дают
                                86–96%, читка в отпечатке почти не видна.
                                Если помечена только копия в фонотеке (live),
                                студийную версию, наоборот, надо скачать
  4. то же название и длина  -> повтор внутри дискографии: Deluxe-издание,
     уже встречались здесь      сингл с альбома
  5. в фонотеке то же        -> превью Deezer против файла: от ref_ok — та же
     название и длина,          запись (переиздание), иначе спросить
     но ISRC другой
  6. иначе                   -> скачать

Релизы разбираются от альбомов к синглам, внутри — обычное издание раньше
Deluxe и раньше помеченного (инструментального): повтором считается сингл
или дорожка Deluxe, а не альбомная.

Проверено на Кровостоке (251 дорожка, 27 секунд): есть 110, повторов 39
(дорожки Deluxe-изданий и синглы с альбомов), других версий 87
(инструменталы), спросить 0, скачать 15 — новый альбом «Пиры и раны»,
бонусы «Науки (Deluxe)» и студийная «Голова», которой в фонотеке нет, есть
только live.

Работает без beets: фонотеку читает из library.db напрямую и только на
чтение. Поэтому модуль годится и для пульта, и для ночного follow.py.

  discography.py "Кровосток"        кандидаты и разбор лучшего из них
  discography.py --id 12345         разбор по идентификатору Deezer
"""
import json
import os
import re
import sqlite3
import sys
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import requests  # noqa: E402

import env  # noqa: E402

API = "https://api.deezer.com/"
# У Deezer потолок 50 запросов за 5 секунд. Раньше запросы шли по одному с
# паузой 0.15 с после каждого и новым соединением на каждый (через прокси —
# новое TLS-рукопожатие); дискография Oxxxymiron разбиралась больше 9 минут.
# С 2026-12-05: одна сессия (соединение переиспользуется), треки релизов
# тянутся в WORKERS потоков, а темп общий на все потоки — не чаще запроса в
# RATE секунд (≈45 за 5 с, с запасом до потолка)
RATE = 0.11
WORKERS = 4
# Напрямую Deezer под нагрузкой режет домашний IP: вместо JSON — страница 403
# или молчание до таймаута (2026-11-30, пока шли 500 заявок: 6 запросов из
# 15 сорвались, разбор дискографии шёл по минуте на релиз). Через прокси в то
# же время — 12 из 12. Поэтому после первого сбоя повтор идёт через прокси.
PROXY = os.environ.get("DEEZER_PROXY") or os.environ.get("HTTPS_PROXY") or ""
# соединение / ответ: напрямую Deezer, когда режет, молчит до таймаута — ждать
# соединения 10 с незачем, после сбоя повтор всё равно идёт через прокси
TIMEOUT = (4, 10)
LEN_SAME = 3            # секунд: одна и та же запись на разных релизах
ISRC_SPLIT = re.compile(r"[;,/\s]+")   # в теге бывает несколько ISRC подряд
TYPE_ORDER = {"album": 0, "ep": 1, "single": 2, "compile": 3}

# Пометки версии. Ремастер сюда не входит нарочно: это та же запись, и её
# проверит отпечаток на шаге 5.
MARK = re.compile(
    r"instrumental|инструментал|acapella|a cappella|karaoke|караоке|remix|ремикс|\brmx\b|"
    r"sped ?up|slowed|radio edit|nightcore|\blive (?:at|in|from)\b|\bконцерт в\b",
    re.I)
# эти бывают и просто словами названия: «So Fresh, So Clean» Kizaru,
# «Live Fast move fast», «Хорошая акустика» не скачивались как «другая
# версия» (2026-10-29). Версию они значат только в скобках или в хвосте
# « - …»: «(Clean)», « - Live», «(Acoustic Version)»
MARK_PART = re.compile(
    r"\blive\b|лайв|концерт|минус|reverb|\bclean\b|acoustic|акустик|\bdemo\b|демо|extended", re.I)

TRANSLIT = str.maketrans({
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e", "ж": "zh",
    "з": "z", "и": "i", "й": "i", "к": "k", "л": "l", "м": "m", "н": "n", "о": "o",
    "п": "p", "р": "r", "с": "s", "т": "t", "у": "u", "ф": "f", "х": "h", "ц": "c",
    "ч": "ch", "ш": "sh", "щ": "sch", "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu",
    "я": "ya"})

SPLIT = re.compile(r"\s*(?:,|;|&|\+|/|\bfeat\.?\b|\bft\.?\b|\bfeaturing\b|\bvs\.?\b|\bx\b)\s*", re.I)


# ---------------------------------------------------------------- имена
# Кириллица против транслита. Deezer часто хранит русские релизы
# транслитом («200 Po Vstrechnoy», «Ya Soshla S Uma»), а Spotify — как
# издано («200 По встречной», «Я сошла с ума»); downtify пишет в файл
# имя из Spotify, и fastlane.py затирал его транслитом Deezer — у t.A.T.u.
# русские версии выглядели английскими (2026-12-01).
_CYR_RE = re.compile("[а-яё]", re.I)
_HOMO = str.maketrans("ABEKMHOPCTYXaeopcyx", "АВЕКМНОРСТУХаеорсух")
_SKEL = (("sch", "sh"), ("ts", "c"), ("kh", "h"), ("ck", "k"), ("ph", "f"), ("w", "v"), ("x", "ks"),
         ("q", "k"), ("j", "i"), ("y", "i"), ("io", "e"))


def skeleton(s):
    """Имя без алфавита и разночтений транслита: «Весёлые улыбки» =
    «Vesyolye Ulybki», «Досчитай до ста» = «Doschitay Do Sta»."""
    n = str(s or "").lower().replace("ё", "е").translate(TRANSLIT)
    for a, b in _SKEL:
        n = n.replace(a, b)
    n = re.sub(r"[^a-z0-9]", "", n)
    return re.sub(r"(.)\1+", r"\1", n)


def unmix(s):
    """Латинские двойники в кириллическом слове — кириллицей: «Mальчик» ->
    «Мальчик». Слова целиком латиницей не трогаем."""
    def fix(m):
        w = m.group(0)
        return w.translate(_HOMO) if _CYR_RE.search(w) else w
    return re.sub(r"\w+", fix, str(s or ""))


def cyr_spelling(theirs, ours):
    """theirs — имя из файла (Spotify), ours — из Deezer. Если ours —
    транслит кириллического theirs, вернуть theirs (без латинских двойников),
    иначе None."""
    if not theirs or not ours or not _CYR_RE.search(theirs) or _CYR_RE.search(ours):
        return None
    theirs = unmix(theirs.strip())
    return theirs if skeleton(theirs) and skeleton(theirs) == skeleton(ours) else None


def norm_name(s):
    s = str(s or "").lower().replace("ё", "е")
    return re.sub(r"[^a-zа-я0-9]+", " ", s).strip()


def name_keys(s):
    """Ключи сравнения имени исполнителя: как есть и в латинице."""
    n = norm_name(s)
    return {n, n.translate(TRANSLIT)} if n else set()


def artist_names(s):
    """«Xcho (Feat. Gor)», «Лигалайз + П-13» -> отдельные имена."""
    s = re.sub(r"[\(\[]\s*(?:feat|ft)\.?[^\)\]]*[\)\]]", ",", str(s or ""), flags=re.I)
    return [p.strip() for p in SPLIT.split(s) if p and p.strip()]


def primary_artist(s):
    names = artist_names(s)
    return names[0] if names else ""


def norm_title(s):
    s = str(s or "").lower().replace("ё", "е")
    s = re.sub(r"[\(\[].*?[\)\]]", " ", s)
    s = re.sub(r"\b(feat|ft)\.?\b.*$", " ", s)
    return re.sub(r"[^a-zа-я0-9]+", " ", s).strip()


DASH_TAIL = re.compile(r"\s+[-–—]\s+.*$")


def title_keys(s):
    """Ключи сравнения названия: как есть и без хвоста « - …».

    Spotify пишет версию через дефис («Танец костей - prod. by Minigunpunk»),
    Deezer — в скобках («Танец костей (prod. by Minigunpunk)»); скобки
    norm_title убирает, а хвост после дефиса — только этот второй ключ.
    """
    s = str(s or "").strip()
    return {k for k in (norm_title(s), norm_title(DASH_TAIL.sub("", s))) if k}


def version_part(s):
    """Скобки и хвост « - …» названия — там, где пишут версию."""
    s = str(s or "")
    tail = DASH_TAIL.search(s)
    return " ".join(re.findall(r"[\(\[](.*?)[\)\]]", s) + ([tail.group(0)] if tail else []))


def marked(*texts):
    return any(MARK.search(str(t or "")) or MARK_PART.search(version_part(t)) for t in texts)


def unique(items):
    """Дорожки фонотеки без повторов, в прежнем порядке."""
    seen, out = set(), []
    for it in items:
        if it["id"] not in seen:
            seen.add(it["id"])
            out.append(it)
    return out


# ---------------------------------------------------------------- Deezer
_session = requests.Session()
_slot_lock = threading.Lock()
_next_slot = [0.0]


def _wait_slot():
    """Общий темп запросов к Deezer на все потоки процесса."""
    with _slot_lock:
        now = time.monotonic()
        at = max(now, _next_slot[0])
        _next_slot[0] = at + RATE
    if at > now:
        time.sleep(at - now)


def parallel(fn, items):
    """fn по каждому элементу в WORKERS потоков; результаты — в исходном порядке."""
    items = list(items)
    if len(items) < 2:
        return [fn(x) for x in items]
    with ThreadPoolExecutor(WORKERS) as ex:
        return list(ex.map(fn, items))


def deezer(path, **params):
    """Запрос к Deezer с повтором при исчерпании квоты. None — не вышло."""
    via = {}
    for attempt in range(4):
        _wait_slot()
        try:
            r = _session.get(API + path.lstrip("/"), params=params, timeout=TIMEOUT, **via)
            j = r.json()
        except Exception:
            if PROXY and not via:
                via = {"proxies": {"https": PROXY, "http": PROXY}}   # сразу, без паузы
                continue
            time.sleep(2 * (attempt + 1))
            continue
        err = (j or {}).get("error") if isinstance(j, dict) else None
        if err:
            # code 4 — квота: подождать и повторить; остальное — окончательный отказ
            if isinstance(err, dict) and err.get("code") == 4:
                time.sleep(5)
                continue
            return None
        return j
    return None


def deezer_all(path, **params):
    params.setdefault("limit", 100)
    out, index = [], 0
    while True:
        j = deezer(path, index=index, **params)
        if not j:
            break
        data = j.get("data") or []
        out.extend(data)
        if not j.get("next") or not data:
            break
        index += len(data)
    return out


# ---------------------------------------------------------------- фонотека
class Library:
    """Фонотека из library.db, только на чтение.

    beets не нужен: пульт живёт в своём контейнере, и держать открытой
    чужую базу через её библиотеку значило бы рисковать блокировками.
    """

    def __init__(self, path=None):
        path = path or env.LIBRARY_DB
        con = sqlite3.connect("file:%s?mode=ro" % path, uri=True, timeout=30)
        con.row_factory = sqlite3.Row
        cols = {r[1] for r in con.execute("PRAGMA table_info(items)")}
        isrc = "isrc" if "isrc" in cols else "'' AS isrc"
        self.items = []
        for r in con.execute("SELECT id, path, artist, albumartist, title, album, length, mb_trackid, %s FROM items" % isrc):
            p = r["path"]
            p = p.decode("utf-8", "replace") if isinstance(p, bytes) else str(p)
            # beets 2 хранит пути относительно папки фонотеки
            if not os.path.isabs(p):
                p = os.path.join(env.MUSIC_DIR, p)
            self.items.append({
                "id": r["id"], "path": p,
                "artist": r["artist"] or "", "albumartist": r["albumartist"] or "",
                "title": r["title"] or "", "album": r["album"] or "",
                "length": float(r["length"] or 0), "isrc": str(r["isrc"] or "").strip().upper(),
                "track_id": str(r["mb_trackid"] or "")})
        con.close()
        self.by_isrc = {}
        # у дорожек, найденных в Spotify, beets пишет в mb_trackid id трека Spotify
        self.by_track_id = {}
        for it in self.items:
            # из MusicBrainz beets пишет все ISRC записи через «;»
            # («GBAMC8400002;USEV18400001» у «Am I Evil?»): каждый — отдельный
            # ключ, иначе трек из фонотеки не узнавался и качался второй раз
            for code in ISRC_SPLIT.split(it["isrc"]):
                if code:
                    self.by_isrc.setdefault(code, it)
            if it["track_id"]:
                self.by_track_id.setdefault(it["track_id"], it)
        self._by_title = None

    def titled(self, title):
        """Дорожки с тем же названием: как есть или без хвоста « - …»."""
        if self._by_title is None:
            self._by_title = defaultdict(list)
            for it in self.items:
                for k in title_keys(it["title"]):
                    self._by_title[k].append(it)
        return unique(it for k in title_keys(title) for it in self._by_title.get(k, []))

    def of_artist(self, *names):
        """Дорожки, где среди исполнителей есть любое из имён."""
        keys = set()
        for n in names:
            keys |= name_keys(n)
        out = []
        for it in self.items:
            for n in artist_names(it["artist"]) + artist_names(it["albumartist"]):
                if name_keys(n) & keys:
                    out.append(it)
                    break
        return out


# ---------------------------------------------------------------- исполнитель
class DeezerDown(RuntimeError):
    """Deezer не ответил — о кандидатах ничего не известно."""


def search_artists(name, lib, limit=6, strict=False):
    """Кандидаты в Deezer с пересечением с фонотекой.

    Поиск по имени у Deezer путается («Hikiraze» -> «Niko Haze»), поэтому
    для каждого кандидата смотрим его популярные треки и считаем, сколько
    из них уже лежит в фонотеке у исполнителя с таким именем. Сортировка:
    совпало имя, потом пересечение, потом число поклонников.

    strict — любой несостоявшийся запрос к Deezer поднимает DeezerDown:
    пустой ответ из-за сбоя иначе неотличим от «общих треков нет», и
    2026-09-28 сбой одного дня записал 52 исполнителей в «тёзки» навсегда.
    """
    def ask(path, **params):
        j = deezer(path, **params)
        if j is None and strict:
            raise DeezerDown(path)
        return j or {}

    # У Deezer бывает две карточки одной группы: кириллическая с парой
    # синглов и латинская со всей дискографией («Молчат Дома» 2 релиза,
    # «Molchat Doma» 19). По кириллице латинскую поиск не показывает,
    # поэтому ищем ещё и транслитом и сливаем по ID (2026-11-29).
    queries = [name]
    lat = norm_name(name).translate(TRANSLIT)
    if re.search(r"[а-я]", norm_name(name)) and lat:
        queries.append(lat)
    found = {}
    for q in queries:
        for a in ask("search/artist", q=q, limit=limit).get("data") or []:
            found.setdefault(a["id"], a)
    j = {"data": list(found.values())}
    mine = defaultdict(set)
    for it in lib.of_artist(name):
        mine[norm_title(it["title"])].add(it["id"])
    want = name_keys(name)
    out = []
    for a in j.get("data") or []:
        top = ask("artist/%s/top" % a["id"], limit=50).get("data") or []
        overlap = sum(1 for t in top if norm_title(t.get("title")) in mine)
        out.append({"id": a["id"], "name": a.get("name"), "picture": a.get("picture_medium"),
                    "albums": a.get("nb_album"), "fans": a.get("nb_fan"), "link": a.get("link"),
                    "exact": bool(name_keys(a.get("name")) & want), "overlap": overlap,
                    "library_tracks": sum(len(v) for v in mine.values())})
    probe_tracks(name, mine, out, ask)
    out.sort(key=lambda c: (not c["exact"], -c["overlap"], -(c["fans"] or 0)))
    return out


TRACK_PROBE = 8   # треков фонотеки, которые ищем в Deezer поштучно


def probe_tracks(name, mine, cands, ask):
    """Пересечение по самим трекам фонотеки, если по популярным — ноль.

    Популярные 50 — не вся дискография: когда в фонотеке пара нехитовых
    треков исполнителя, пересечение у всех тёзок 0 и выбрать некого.
    2026-12-01 так висели 52 исполнителя, среди них Future, Слава КПСС и
    PHARAOH, — и их альбомы не дополнялись с сентября. Здесь ищем в Deezer
    треки фонотеки по названию и смотрим, у какого кандидата они нашлись.
    """
    exact = {c["id"]: c for c in cands if c["exact"]}
    if not mine or not exact or any(c["overlap"] for c in exact.values()):
        return
    hits = defaultdict(set)
    for t in sorted(mine)[:TRACK_PROBE]:
        res = ask("search", q='artist:"%s" track:"%s"' % (name, t), limit=10).get("data") or []
        others = 0
        for x in res:
            if norm_title(x.get("title")) != t:
                continue
            aid = (x.get("artist") or {}).get("id")
            if aid in exact:
                hits[aid].add(t)
            elif others < 2:
                # исполнитель в фонотеке часто только гость: «Слава КПСС» —
                # фитом у чужих треков; у Deezer трек числится за основным
                others += 1
                tr = ask("track/%s" % x["id"])
                for c in tr.get("contributors") or []:
                    if c.get("id") in exact:
                        hits[c["id"]].add(t)
    for aid, ts in hits.items():
        exact[aid]["overlap"] = len(ts)
        exact[aid]["probe"] = True


def pick_artist(cands):
    """Однозначный выбор для автоматики или None — тогда решает человек.

    Берём кандидата, только если имя совпало, с фонотекой есть пересечение
    и второго такого же нет.
    """
    good = [c for c in cands if c["exact"] and c["overlap"] > 0]
    if not good:
        return None
    if len(good) > 1 and good[1]["overlap"] >= good[0]["overlap"]:
        return None
    return good[0]


EXPANDED = re.compile(r"deluxe|expanded|anniversary|bonus|special edition|делюкс|переиздан", re.I)


def releases_of(artist_id):
    """Релизы в порядке разбора: альбомы, EP, синглы, сборники; внутри —
    по дате, и обычное издание раньше расширенного. Тогда повтором
    считается дорожка Deluxe-издания, а не альбомная."""
    rels = deezer_all("artist/%s/albums" % artist_id)
    rels += hidden_releases(artist_id, rels)
    rels.sort(key=lambda r: (TYPE_ORDER.get(r.get("record_type"), 9), r.get("release_date") or "",
                             marked(r.get("title")), bool(EXPANDED.search(r.get("title") or ""))))
    return rels


def hidden_releases(artist_id, rels):
    """Релизы исполнителя, которых Deezer не показывает на его странице.

    У PHARAOH artist/albums отдаёт 41 релиз (и nb_album — тоже 41), а
    «10:13» (2025, 20 дорожек) с тем же id исполнителя есть только в поиске
    альбомов — и с сентября стоял неполным (2026-12-01). Поэтому каждый раз
    ищем альбомы по имени обычным поиском (с «artist:"…"» Deezer его не
    находит) и берём те, где основной исполнитель — этот же id.
    """
    a = deezer("artist/%s" % artist_id) or {}
    if not a.get("name"):
        return []
    have = {str(r.get("id")) for r in rels}
    hits = []
    for x in (deezer("search/album", q=a["name"], limit=100) or {}).get("data") or []:
        if str((x.get("artist") or {}).get("id")) != str(artist_id) or str(x.get("id")) in have:
            continue
        have.add(str(x["id"]))
        hits.append(x)
    # в поиске нет даты выхода — полные карточки альбомов, параллельно
    fulls = parallel(lambda x: deezer("album/%s" % x["id"]), hits)
    return [f for f in fulls if f and f.get("release_date")]


def tracks_of(album_id):
    return deezer_all("album/%s/tracks" % album_id, limit=500)


# ---------------------------------------------------------------- разбор
class Resolver:
    """Разбор дорожек против фонотеки с общей памятью на всю дискографию."""

    def __init__(self, lib, artist_names_, ok_t=0.85, compare=True):
        self.lib = lib
        self.mine = lib.of_artist(*artist_names_)
        self.by_title = defaultdict(list)
        for it in self.mine:
            for k in title_keys(it["title"]):
                self.by_title[k].append(it)
        self.ok_t = ok_t
        self.compare = compare
        self.seen_isrc = {}
        self.seen_name = {}
        self._fp = {}

    def _file_fp(self, path):
        if path not in self._fp:
            import verify
            self._fp[path] = verify.fingerprint(path) if os.path.isfile(path) else []
        return self._fp[path]

    def _same_recording(self, preview_url, cands):
        """Лучшее сходство превью с файлами-кандидатами. None — не сравнилось."""
        if not preview_url or not self.compare:
            return None, None
        import verify
        pf = verify.preview_fingerprint(preview_url)
        if not pf:
            return None, None
        best, best_it = None, None
        for c in cands:
            s = verify.best_match(pf, self._file_fp(c["path"]))
            if s is not None and (best is None or s > best):
                best, best_it = s, c
        return best, best_it

    def track(self, t, release):
        """Вердикт одной дорожки Deezer. Вернуть dict для release_tracks."""
        tid = str(t.get("id"))
        isrc = str(t.get("isrc") or "").strip().upper()
        dur = int(t.get("duration") or 0)
        title = str(t.get("title") or "")
        key = norm_title(title)
        who = t.get("artist") or {}
        out = {"provider_id": tid, "isrc": isrc or None, "title": title, "duration": dur,
               "verdict": None, "library_item": None, "similarity": None,
               "info": {"preview": t.get("preview"), "version": t.get("title_version") or None,
                        "artist": who.get("name"), "artist_id": str(who.get("id") or "") or None}}

        # title_version у Deezer — вся целиком пометка версии, со скобками или без
        tv = t.get("title_version")
        is_marked = marked(title, "(%s)" % tv if tv else None, release.get("title"))

        def done(verdict, why, item=None, sim=None):
            out["verdict"], out["library_item"], out["similarity"] = verdict, item and item["id"], sim
            out["info"]["why"] = why
            if item is not None:
                out["info"]["library_path"] = item["path"]
            if isrc:
                self.seen_isrc.setdefault(isrc, release.get("title"))
            # повтором по названию бывает только обычная версия: иначе вокальный
            # трек посчитался бы повтором инструментала той же длины
            if not is_marked:
                self.seen_name.setdefault(key, []).append((dur, release.get("title")))
            return out

        if isrc and isrc in self.seen_isrc:
            return done("dup", "уже есть в релизе «%s»" % self.seen_isrc[isrc])
        if isrc and isrc in self.lib.by_isrc:
            return done("have_isrc", "тот же ISRC", self.lib.by_isrc[isrc])

        named = unique(c for k in title_keys(title) for c in self.by_title.get(k, []))
        same_len = [c for c in named if abs(c["length"] - dur) <= LEN_SAME]
        if is_marked:
            twins = [c for c in same_len if marked(c["title"], c["album"])]
            if not twins:
                return done("version", "другая версия: пометка в названии")
            sim, it = self._same_recording(t.get("preview"), twins)
            if sim is not None and sim >= self.ok_t:
                return done("have_same", "та же запись под другим ISRC", it, sim)
            return done("version", "другая версия: пометка в названии")

        # повтор внутри дискографии раньше сравнения с фонотекой: дорожка
        # Deluxe-издания или сингл с альбома решается вместе с тем релизом,
        # где она уже встретилась, — есть он в фонотеке или скачивается
        for d, where in self.seen_name.get(key, []):
            if abs(d - dur) <= LEN_SAME:
                return done("dup", "то же название и длина в релизе «%s»" % where)

        plain = [c for c in same_len if not marked(c["title"], c["album"])]
        if plain:
            sim, it = self._same_recording(t.get("preview"), plain)
            if sim is not None and sim >= self.ok_t:
                return done("have_same", "та же запись под другим ISRC", it, sim)
            why = ("похожее название и длина, звук %.0f%%" % (sim * 100) if sim is not None
                   else "похожее название и длина, сравнить звук не вышло")
            return done("ask", why, it or plain[0], sim)
        return done("get", "нет в фонотеке")


VERDICT_GROUP = {"have_isrc": "have", "have_same": "have", "dup": "dup", "version": "version",
                 "ask": "ask", "get": "get"}


def counts(tracks):
    c = defaultdict(int)
    for t in tracks:
        c[VERDICT_GROUP.get(t["verdict"], t["verdict"])] += 1
    return dict(c)


def wanted(track):
    """Качать ли дорожку: решение из пульта перекрывает вердикт разбора."""
    decision = track["decision"] if "decision" in track.keys() else None
    if decision:
        return decision == "get"
    return track["verdict"] == "get"


def resolve(artist_id, artist_name, lib, ok_t=0.85, releases=None, progress=None):
    """Вся дискография (или переданные релизы) с вердиктом по каждой дорожке."""
    rels = releases if releases is not None else releases_of(artist_id)
    res = Resolver(lib, [artist_name], ok_t)
    out = []
    # треки релизов тянутся заранее в несколько потоков, а разбираются строго
    # по порядку: вердикт дорожки зависит от уже разобранных релизов
    with ThreadPoolExecutor(WORKERS) as ex:
        futs = [ex.submit(tracks_of, r["id"]) for r in rels]
        for n, (r, fut) in enumerate(zip(rels, futs), 1):
            if progress:
                progress(n, len(rels), r.get("title"))
            raw = fut.result()
            tracks = [res.track(t, r) for t in raw]
            out.append({"provider": "deezer", "provider_id": str(r["id"]), "title": r.get("title"),
                        "type": r.get("record_type"), "release_date": r.get("release_date"),
                        "tracks_total": len(tracks), "cover": r.get("cover_medium"), "link": r.get("link"),
                        "tracks": tracks, "counts": counts(tracks), "feat": is_feat(raw, artist_id)})
    return out


def is_feat(raw_tracks, artist_id):
    """Фит — чужой релиз, где исполнитель только гость.

    Deezer кладёт такие синглы в дискографию гостя, а главным исполнителем
    у каждой дорожки стоит хозяин релиза: «Jealous» — 9mice, madk1d в гостях.
    Навидром потом покажет релиз под хозяином, а не под тем, чью дискографию
    разбирали.
    """
    return bool(raw_tracks) and all(str((t.get("artist") or {}).get("id")) != str(artist_id) for t in raw_tracks)


# ---------------------------------------------------------------- хранение
def store(con, artist_id, rels, status):
    """Сохранить разбор в releases / release_tracks общей базы.

    status — статус для релизов, которых в базе ещё нет: строка или функция
    от релиза. У известных статус не трогается: его ведут пульт и follow.py.
    Решения из пульта (release_tracks.decision) не затираются. Вернуть
    {provider_id релиза: id строки}.
    """
    import janitordb as jdb
    ids = {}
    for r in rels:
        c = json.dumps(r["counts"], ensure_ascii=False)
        row = con.execute("SELECT id FROM releases WHERE provider=? AND provider_id=?",
                          (r["provider"], r["provider_id"])).fetchone()
        feat = None if r.get("feat") is None else int(bool(r["feat"]))
        if row is None:
            st = status(r) if callable(status) else status
            rid = con.execute(
                "INSERT INTO releases(artist_id, provider, provider_id, title, type, release_date, tracks_total, "
                "status, counts, found_at, cover, link, feat) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (artist_id, r["provider"], r["provider_id"], r["title"], r["type"], r["release_date"],
                 r["tracks_total"], st, c, jdb.now(), r.get("cover"), r.get("link"), feat)).lastrowid
        else:
            rid = row["id"]
            con.execute("UPDATE releases SET title=?, type=?, release_date=?, cover=?, link=?, "
                        "artist_id=COALESCE(artist_id, ?) WHERE id=?",
                        (r["title"], r["type"], r["release_date"], r.get("cover"), r.get("link"), artist_id, rid))
            # релиз без разбора дорожек (release_row) прежний разбор не затирает
            if r.get("tracks"):
                con.execute("UPDATE releases SET tracks_total=?, counts=?, feat=? WHERE id=?",
                            (r["tracks_total"], c, feat, rid))
        for t in r.get("tracks") or []:
            con.execute(
                "INSERT INTO release_tracks(release_id, provider_id, isrc, title, duration, verdict, library_item, "
                "similarity, info) VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(release_id, provider_id) DO UPDATE SET "
                "isrc=excluded.isrc, title=excluded.title, duration=excluded.duration, verdict=excluded.verdict, "
                "library_item=excluded.library_item, similarity=excluded.similarity, info=excluded.info",
                (rid, t["provider_id"], t["isrc"], t["title"], t["duration"], t["verdict"], t["library_item"],
                 None if t["similarity"] is None else round(t["similarity"], 3),
                 json.dumps(t["info"], ensure_ascii=False)))
        ids[r["provider_id"]] = rid
    return ids


def release_row(r):
    """Релиз Deezer без разбора дорожек — для отметки «уже известен»."""
    return {"provider": "deezer", "provider_id": str(r["id"]), "title": r.get("title"),
            "type": r.get("record_type"), "release_date": r.get("release_date"), "tracks_total": None,
            "cover": r.get("cover_medium"), "link": r.get("link"), "tracks": [], "counts": {}}


# ---------------------------------------------------------------- CLI
def _print(rels):
    total = defaultdict(int)
    print("%-4s %-7s %-40s %4s  %s" % ("год", "тип", "релиз", "дор", "есть/повтор/версии/спросить/скачать"))
    for r in rels:
        c = r["counts"]
        for k, v in c.items():
            total[k] += v
        print("%-4s %-7s %-40s %4d  %d/%d/%d/%d/%d" % (
            (r["release_date"] or "")[:4], r["type"], str(r["title"])[:40], r["tracks_total"],
            c.get("have", 0), c.get("dup", 0), c.get("version", 0), c.get("ask", 0), c.get("get", 0)))
    print()
    print("итого дорожек %d: есть %d, повторов %d, других версий %d, спросить %d, скачать %d"
          % (sum(total.values()), total["have"], total["dup"], total["version"], total["ask"], total["get"]))
    for r in rels:
        for t in r["tracks"]:
            if t["verdict"] == "ask":
                print("   ? %-30s %-30s %s" % (str(r["title"])[:30], t["title"][:30], t["info"]["why"]))


def main():
    lib = Library()
    if "--id" in sys.argv:
        aid = sys.argv[sys.argv.index("--id") + 1]
        a = deezer("artist/%s" % aid) or {}
        name = a.get("name") or aid
    else:
        name = " ".join(a for a in sys.argv[1:] if not a.startswith("--"))
        cands = search_artists(name, lib)
        for c in cands:
            print("%-10s %-28s альбомов %-4s поклонников %-8s имя %s, пересечение %d"
                  % (c["id"], str(c["name"])[:28], c["albums"], c["fans"],
                     "совпало" if c["exact"] else "другое", c["overlap"]))
        best = pick_artist(cands)
        if best is None:
            sys.exit("однозначного кандидата нет — нужно выбрать руками (--id)")
        aid, name = best["id"], best["name"]
        print("беру: %s (%s)\n" % (name, aid))
    t0 = time.time()
    rels = resolve(aid, name, lib)
    _print(rels)
    print("\n%.0f с" % (time.time() - t0))
    if "--json" in sys.argv:
        print(json.dumps(rels, ensure_ascii=False)[:2000])


if __name__ == "__main__":
    main()
