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

  cyrtitles.py [--dry]
"""
import collections
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import discography as disco  # noqa: E402
import janitordb as jdb  # noqa: E402

DRY = "--dry" in sys.argv
FLAGS = {"--dry"}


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


def modify(query, field, value, album_level=False):
    cmd = ["beet", "modify", "-y"] + (["-a"] if album_level else []) + [query, "%s=%s" % (field, value)]
    return subprocess.run(cmd, capture_output=True, text=True).returncode == 0


def main():
    if any(a not in FLAGS for a in sys.argv[1:]):
        sys.exit(__doc__)
    import retry
    lib = retry.open_library()
    con = jdb.connect()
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
