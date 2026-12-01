#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Быстрый импорт заказанного: файл из incoming, про который известно, по
какой заявке он скачан, ложится в фонотеку без поиска в MusicBrainz,
Spotify и Deezer.

Обычный импорт ищет каждому файлу совпадение в трёх источниках. 2026-11-30
все три буксовали разом (MusicBrainz лежал, Spotify выключил ключ на 4 часа,
Deezer резал домашний IP), импорт шёл по минуте на трек, и два часа в
downtify не уходило ни одной заявки. А для скачанного через пульт искать
нечего: мы сами знаем, что заказывали.

Как узнаём файл:
- downtify в своей очереди держит у песни имя файла и id (Spotify или
  YouTube); тот же id download.py записал у дорожки заявки (spotify_id,
  youtube_id). Пара «файл → дорожка» запоминается у дорожки (info.file) —
  очередь downtify живёт в памяти и пропадает при его перезапуске;
- SoundCloud качает сам download.py и пишет ссылку в комментарий файла.

Предохранители — не сошлось, файл остаётся обычному импорту:
- длина файла и длина дорожки в Deezer расходятся больше LEN_SAME секунд
  (downtify взял на YouTube другую версию);
- файл моложе MIN_AGE секунд (может ещё дописываться).

Теги — из нашей базы, то есть из Deezer, откуда пришла дискография:
название (кроме транслита: «Ya Soshla S Uma» у Deezer, «Я сошла с ума» в
файле — остаётся кириллица, disco.cyr_spelling), альбом (так же),
исполнитель альбома, номер дорожки и диска, дата, ISRC.
Исполнитель трека остаётся из файла (у downtify в нём все соавторы, имя
под нашу фонотеку приводит postimport.py). mb_trackid — id Spotify, как
ставит beets при совпадении со Spotify: по нему follow.py узнаёт доехавшее,
dedup.py — копии. Звук после импорта, как и раньше, сверяет verify.py --new.

  fastlane.py [--dry]
"""
import json
import os
import re
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import discography as disco  # noqa: E402
import env  # noqa: E402
import janitordb as jdb  # noqa: E402

DRY = "--dry" in sys.argv
FLAGS = {"--dry"}
# та же запись: до 5 с или 1,5 % — как download.len_ok, по которому трек и
# выбирался. С ±3 с треть заказанного (видео YouTube с тишиной в начале или
# конце: 342 с против 339 в Deezer) уходила в обычный импорт, и плагин
# spotify beets тратил на неё ключ «Фонотеки» — 2026-12-01 бан после 872
# запросов. Другие версии (Slowed, ремиксы — десятки секунд) отсекаются и так
LEN_SAME = 5
LEN_REL = 0.015
MIN_AGE = 60          # с: файл не трогали столько — дописан
AUDIO = (".mp3", ".flac", ".opus", ".m4a", ".ogg", ".wav", ".aac", ".wma")
CFG = os.path.join(env.CONFIG_DIR, "import-single.yaml")
FLAG = os.path.join(env.JANITOR_DIR, "fastlane-imported")   # сторож: было что импортировать


def downtify_files():
    """{id песни: имя файла} по готовым песням очереди downtify; None — не ответил."""
    import urllib.request
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(env.DOWNTIFY_URL + "/api/queue", timeout=30) as r:
            q = json.loads(r.read())
    except Exception:
        return None
    out = {}
    for i in q if isinstance(q, list) else []:
        sid = (i.get("song") or {}).get("song_id")
        if sid and i.get("status") == "done" and i.get("filename"):
            out[sid] = os.path.basename(i["filename"])
    return out


def candidates(con):
    """Дорожки заявок в работе, ушедшие в загрузку: со ссылкой, по которой их узнать."""
    return con.execute(
        "SELECT t.*, r.title AS rel_title, r.release_date, r.provider_id AS rel_provider, r.decided_at, "
        "coalesce(a.deezer_name, a.name) AS rel_artist FROM release_tracks t "
        "JOIN releases r ON r.id=t.release_id LEFT JOIN artists a ON a.id=r.artist_id "
        "WHERE r.status IN ('queued', 'downloading', 'failed') "
        "AND (json_extract(t.info, '$.spotify_id') IS NOT NULL OR json_extract(t.info, '$.youtube_id') IS NOT NULL "
        "OR json_extract(t.info, '$.soundcloud') IS NOT NULL) "
        "ORDER BY r.decided_at DESC, t.id").fetchall()


def remember(con, row, info, name):
    if info.get("file") == name or DRY:
        return
    info["file"] = name
    con.execute("UPDATE release_tracks SET info=? WHERE id=?", (json.dumps(info, ensure_ascii=False), row["id"]))


_positions = {}


def positions(rel_provider):
    """{id дорожки Deezer: (номер, диск, всего дорожек)} релиза; один запрос на релиз."""
    if rel_provider not in _positions:
        raw = disco.tracks_of(rel_provider) or []
        _positions[rel_provider] = {str(t.get("id")): (t.get("track_position"), t.get("disk_number"), len(raw))
                                    for t in raw}
    return _positions[rel_provider]


def tag(path, row, info):
    """Теги из нашей базы (Deezer). Вернуть None или причину, почему нельзя."""
    from mediafile import MediaFile
    f = MediaFile(path)
    if not row["duration"] or abs((f.length or 0) - row["duration"]) > max(LEN_SAME, LEN_REL * max(f.length or 0, row["duration"])):
        return "длина %s, в Deezer %s" % (round(f.length or 0), row["duration"])
    if DRY:
        return None
    # имя из файла (Spotify) кириллицей, если Deezer дал его же транслитом
    f.title = disco.cyr_spelling(f.title, row["title"]) or row["title"]
    f.album = disco.cyr_spelling(f.album, row["rel_title"]) or row["rel_title"]
    if row["rel_artist"]:
        f.albumartist = row["rel_artist"]
    pos = positions(row["rel_provider"]).get(str(row["provider_id"]))
    if pos and pos[0]:
        f.track, f.disc, f.tracktotal = pos[0], pos[1] or 1, pos[2]
    d = (row["release_date"] or "")[:10]
    if re.match(r"^\d{4}", d):
        f.year = int(d[:4])
        if re.match(r"^\d{4}-\d{2}-\d{2}$", d):
            f.month, f.day = int(d[5:7]), int(d[8:10])
    if row["isrc"]:
        f.isrc = row["isrc"]
    if info.get("spotify_id"):
        f.mb_trackid = info["spotify_id"]
    f.save()
    return None


def main():
    if any(a not in FLAGS for a in sys.argv[1:]):
        sys.exit(__doc__)
    con = jdb.connect()
    rows = candidates(con)
    if not rows:
        return
    files = {}
    try:
        files = {n: os.path.join(env.INCOMING_DIR, n) for n in os.listdir(env.INCOMING_DIR)
                 if n.lower().endswith(AUDIO) and os.path.isfile(os.path.join(env.INCOMING_DIR, n))}
    except OSError:
        pass
    if not files:
        return
    q = downtify_files() or {}
    by_name = {}
    sc_rows = {}
    for row in rows:
        info = jdb.loads(row["info"], {}) or {}
        sid = info.get("spotify_id") or info.get("youtube_id")
        name = q.get(sid) if sid else None
        if name:
            remember(con, row, info, name)
        name = name or info.get("file")
        if name and name in files:
            by_name.setdefault(name, (row, info))   # одна песня в двух заявках — берём свежую
        if info.get("soundcloud"):
            sc_rows[info["soundcloud"]] = (row, info)
    # SoundCloud: download.py пишет ссылку в комментарий
    if sc_rows:
        from mediafile import MediaFile
        for name, path in files.items():
            if name in by_name:
                continue
            try:
                c = (MediaFile(path).comments or "").strip()
            except Exception:
                continue
            if c in sc_rows:
                by_name[name] = sc_rows[c]

    now = time.time()
    take, skipped = [], []
    for name, (row, info) in sorted(by_name.items()):
        path = files[name]
        try:
            if now - os.path.getmtime(path) < MIN_AGE:
                continue
            why = tag(path, row, info)
        except Exception as e:
            why = "не читается: %s" % str(e)[:60]
        if why:
            skipped.append((name, why))
            continue
        take.append(path)
    for name, why in skipped:
        print("   ? %s — обычным импортом: %s" % (name[:70], why))
    if not take:
        return
    print("-- быстрый импорт: %d файлов (обычным импортом: %d)" % (len(take), len(skipped)))
    if DRY:
        for p in take:
            print("   + %s" % os.path.basename(p))
        return
    # одним вызовом: как есть (-A), теги уже наши; дубль beets пропустит
    # (duplicate_action: skip), его потом разберёт leftovers.py
    for i in range(0, len(take), 50):
        part = take[i:i + 50]
        try:
            subprocess.run(["beet", "-c", CFG, "import", "-q", "-s", "-A"] + part, timeout=1800)
        except subprocess.TimeoutExpired:
            print("!! быстрый импорт: beet не уложился в 30 мин")
    done = [p for p in take if not os.path.exists(p)]
    print("-- быстро импортировано: %d из %d" % (len(done), len(take)))
    if done:
        try:
            open(FLAG, "w").close()
        except OSError:
            pass
    out = os.environ.get("JANITOR_STATS_OUT")
    if out:
        with open(out, "w", encoding="utf-8") as f:
            json.dump({"fast": len(done), "tried": len(take), "slow": len(skipped)}, f)


if __name__ == "__main__":
    main()
