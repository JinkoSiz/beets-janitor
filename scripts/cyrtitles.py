#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Вернуть кириллицу названиям, которые fastlane.py затёр транслитом Deezer.

Deezer хранит часть русских релизов транслитом («200 Po Vstrechnoy»,
«Ya Soshla S Uma»), Spotify — как издано. downtify называет файл по
Spotify, а fastlane.py до 2026-12-01 ставил в теги название из Deezer: у
t.A.T.u. русские альбомы выглядели английскими.

Исходное имя файла downtify («t.A.T.u - 200 По встречной - Я сошла с
ума.mp3») хранится у дорожки заявки (release_tracks.info.file), по id
Spotify в mb_trackid находим дорожку фонотеки. Название и альбом
меняются, только если в фонотеке — транслит того же кириллического имени
(disco.cyr_spelling): перевод («Not Gonna Get Us») не трогается.

Второй источник (--mb) — MusicBrainz, для транслита, который пришёл от
самого Spotify («Happy Smiles» у t.A.T.u.: «Snegopady», «Beliy Plaschik»).
Поиск MusicBrainz транслит с кириллицей не сопоставляет, поэтому у
исполнителя берётся весь список записей и альбомов (по 100 за запрос) и
сравнивается здесь. Кандидаты — исполнители альбома, у которых в фонотеке
есть хоть одно кириллическое название или кириллическое имя: английские
названия («Fly on the Wall») не тронет — у них нет кириллического
двойника. Список кэшируется (mb-recordings.json). Запускать без
sitecustomize (PYTHONPATH= …): его пауза хоста после 503 MusicBrainz
оборвала бы прогон.

  cyrtitles.py [--dry]
  cyrtitles.py --mb [--dry]
"""
import collections
import os
import re
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import discography as disco  # noqa: E402
import env  # noqa: E402
import janitordb as jdb  # noqa: E402

DRY = "--dry" in sys.argv
FLAGS = {"--dry", "--mb"}
MB_MODE = "--mb" in sys.argv
CYR = disco._CYR_RE


def from_file(name, title, album):
    """(название, альбом) кириллицей из имени файла «исполнитель - альбом -
    название» или None на месте того, что не сошлось."""
    parts = os.path.splitext(name)[0].split(" - ")
    new_t = new_a = None
    cut = None
    for k in range(1, len(parts)):
        cand = " - ".join(parts[-k:])
        got = disco.cyr_spelling(cand, title)
        if got:
            new_t, cut = got, len(parts) - k
            break
    rest = parts[1:cut] if cut else parts[1:-1]
    for i in range(len(rest)):
        got = disco.cyr_spelling(" - ".join(rest[i:]), album)
        if got:
            new_a = got
            break
    # в имени файла «?», «:», «/» заменены на «_» — такое название не берём
    return (None if new_t and "_" in new_t else new_t), (None if new_a and "_" in new_a else new_a)


def mb_get(path, **params):
    """Ответ MusicBrainz с повтором: через общий выход VPN он часто «busy» (503)."""
    import time
    import requests
    for attempt in range(6):
        try:
            r = requests.get("https://musicbrainz.org/ws/2/" + path, params=dict(params, fmt="json"),
                             headers={"User-Agent": "beets-janitor/1.0 (titles)"}, timeout=25,
                             proxies={"https": os.environ.get("MB_PROXY", "http://singbox:1081")})
            if r.status_code == 200:
                time.sleep(1.1)
                return r.json()
            if r.status_code == 404:
                return None
        except requests.RequestException:
            pass
        time.sleep(3 * (attempt + 1))
    raise RuntimeError("MusicBrainz не ответил: %s" % path)


def mb_artist(name):
    """MBID исполнителя или None."""
    for a in (mb_get("artist", query='artist:"%s"' % name, limit=5) or {}).get("artists") or []:
        if int(a.get("score") or 0) >= 95 and disco.skeleton(a.get("name")) == disco.skeleton(name):
            return a["id"]
    return None


def mb_titles(mbid):
    """Все названия записей и альбомов исполнителя в MusicBrainz."""
    out = {"recordings": set(), "albums": set()}
    for kind, key, field in (("recording", "recordings", "title"), ("release-group", "release-groups", "title")):
        off = 0
        while True:
            j = mb_get(kind, artist=mbid, limit=100, offset=off) or {}
            rows = j.get(key) or []
            out["recordings" if kind == "recording" else "albums"].update(r[field] for r in rows if r.get(field))
            off += len(rows)
            if not rows or off >= int(j.get("%s-count" % kind) or 0) or off >= 3000:
                break
    return {k: sorted(v) for k, v in out.items()}


def by_skeleton(titles):
    """{скелет: кириллическое название} — только кириллица, одно на скелет."""
    out = {}
    for t in titles:
        if CYR.search(t):
            out.setdefault(disco.skeleton(t), t)
    return out


# Служебные слова — английские и так: «Intro» не транслит «Интро»
GENERIC = {"intro", "outro", "interlude", "skit", "bonus", "prolog", "epilog", "remix", "mix"}
LAT_RE = re.compile("[a-z]", re.I)


def plausible(old, new):
    """Транслит, а не случайно совпавший скелет: «QQ» -> «КККК», «AMTV» ->
    «А.M.T.V.», «Intro» -> «Интро» отсекаются (прогон 2026-12-01)."""
    k = disco.skeleton(old)
    words = set(re.findall(r"[a-z]+", old.lower()))
    return len(k) >= 4 and not (words & GENERIC) and not LAT_RE.search(new)


def mb_plan(lib):
    """(дорожка, новое название) и {(альбом, старое, новое): id дорожек} по MusicBrainz."""
    import json
    cache_path = os.path.join(env.JANITOR_DIR, "mb-recordings.json")
    try:
        cache = json.load(open(cache_path, encoding="utf-8"))
    except Exception:
        cache = {}
    items = list(lib.items())
    by_artist = collections.defaultdict(list)
    for it in items:
        by_artist[str(it.albumartist or it.artist or "")].append(it)
    cand = [a for a, its in by_artist.items() if a and (CYR.search(a) or any(CYR.search(str(i.title or "")) for i in its))
            and any(not CYR.search(str(i.title or "")) or not CYR.search(str(i.album or "")) for i in its)]
    print("исполнителей-кандидатов: %d" % len(cand), flush=True)
    titles, albums, retitled = [], collections.defaultdict(set), set()
    for n, a in enumerate(sorted(cand)):
        if a not in cache:
            mbid = mb_artist(a)
            cache[a] = mb_titles(mbid) if mbid else {}
            if n % 5 == 0:
                json.dump(cache, open(cache_path, "w", encoding="utf-8"), ensure_ascii=False)
                print("  %d/%d %s" % (n + 1, len(cand), a), flush=True)
        rec, alb = by_skeleton(cache[a].get("recordings", [])), by_skeleton(cache[a].get("albums", []))
        for it in by_artist[a]:
            t = str(it.title or "")
            new = rec.get(disco.skeleton(t))
            new = disco.cyr_spelling(new, t) if new and not CYR.search(t) else None
            if new and plausible(t, new):
                titles.append((it, new))
                retitled.add((it.album_id or 0, str(it.album or "")))
            al = str(it.album or "")
            new = alb.get(disco.skeleton(al))
            new = disco.cyr_spelling(new, al) if new and not CYR.search(al) else None
            if new and plausible(al, new):
                albums[(it.album_id or 0, al, new)].add(it.id)
    json.dump(cache, open(cache_path, "w", encoding="utf-8"), ensure_ascii=False)
    # альбом — только если транслитом оказалась и хоть одна его дорожка:
    # «London», «Brutality» сами по себе — английские слова
    albums = {k: v for k, v in albums.items() if (k[0], k[1]) in retitled}
    return titles, albums


def modify(query, field, value, album_level=False):
    cmd = ["beet", "modify", "-y"] + (["-a"] if album_level else []) + [query, "%s=%s" % (field, value)]
    return subprocess.run(cmd, capture_output=True, text=True).returncode == 0


def main():
    if any(a not in FLAGS for a in sys.argv[1:]):
        sys.exit(__doc__)
    import retry
    lib = retry.open_library()
    con = jdb.connect()
    if MB_MODE:
        titles, albums = mb_plan(lib)
        return report_apply(lib, con, titles, albums)
    files = {}
    for r in con.execute("SELECT info FROM release_tracks WHERE json_extract(info, '$.file') IS NOT NULL "
                         "AND json_extract(info, '$.spotify_id') IS NOT NULL"):
        i = jdb.loads(r["info"], {}) or {}
        files[i["spotify_id"]] = i["file"]
    titles, albums = [], collections.defaultdict(set)
    for it in lib.items():
        name = files.get(str(it.mb_trackid or ""))
        if not name:
            continue
        t, a = from_file(name, str(it.title or ""), str(it.album or ""))
        if t and t != it.title:
            titles.append((it, t))
        if a and a != it.album:
            albums[(it.album_id or 0, str(it.album), a)].add(it.id)
    return report_apply(lib, con, titles, albums)


def report_apply(lib, con, titles, albums):
    for it, t in titles:
        print("   название  %-26s %-32s -> %s" % (str(it.artist)[:26], str(it.title)[:32], t))
    for (aid, old, new), ids in sorted(albums.items(), key=lambda x: x[0][1]):
        print("   альбом    %-32s -> %s (дорожек %d)" % (old[:32], new, len(ids)))
    print("названий: %d, альбомов: %d%s" % (len(titles), len(albums), "   [СУХОЙ ПРОГОН]" if DRY else ""))
    if DRY:
        return
    for it, t in titles:
        if modify("id:%d" % it.id, "title", t):
            jdb.log_event(con, "cyrtitles", "retag", {"title": str(it.title)}, {"title": t, "why": "кириллица вместо транслита"},
                          item_id=it.id)
    for (aid, old, new), ids in albums.items():
        # альбом целиком, если все его дорожки сошлись; иначе по дорожкам
        whole = aid and lib.get_album(aid) is not None and len(lib.get_album(aid).items()) == len(ids)
        ok = modify("id:%d" % aid, "album", new, album_level=True) if whole else \
            all(modify("id:%d" % i, "album", new) for i in ids)
        if ok:
            for i in ids:
                jdb.log_event(con, "cyrtitles", "retag", {"album": old}, {"album": new, "why": "кириллица вместо транслита"},
                              item_id=i)
    con.commit()


if __name__ == "__main__":
    main()
