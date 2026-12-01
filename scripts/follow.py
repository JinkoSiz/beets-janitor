#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Новинки исполнителей.

Раз в сутки у каждого отслеживаемого исполнителя смотрим список релизов в
Deezer. Что появилось с прошлого раза и вышло недавно, разбираем против
фонотеки (discography.py) и кладём в «Новинки» пульта. При auto_download=1
то, что решено скачать, сразу уходит в очередь на скачивание.

Список исполнителей собирается сам — из фонотеки, у кого не меньше
follow_min_tracks дорожек, — плюс добавленные в пульте вручную.
Исключённые в пульте пропускаются.

Кто есть кто в Deezer, решает пересечение с фонотекой: поиск по имени там
путается. Если однозначного кандидата нет, исполнитель помечается
«уточнить», и выбор делается в пульте.

При первой проверке исполнителя в новинки идёт только свежее — не старше
follow_new_days (60 дней); качается оно, как и любая новинка, по переключателю
auto_download. Остальное запоминается как известное, иначе в «Новинки» разом
высыпалась бы вся дискография. Недостающее из старого — это «Дискография».

Скачивание, которому помешал YouTube или downtify, ночью повторяется само —
не больше RETRY_MAX попыток на релиз; если мешала только блокировка YouTube
(403, «не бот») или downtify потерял очередь при перезапуске — до
RETRY_MAX_BLOCKED: сам релиз тут ни при чём. Причина сбоя записывается у
дорожки сразу, как её видно в очереди downtify, — очередь живёт в его памяти.

Пауза YouTube: YT_TRIP отказов за YT_WINDOW минут — на YT_PAUSE_HOURS
закачки останавливаются: ждущее в очереди downtify убирается, новое туда не
уходит (download.YouTubePaused), повтор ждёт конца паузы. 2026-11-20 смена
клиентов давала пару часов, потом YouTube резал всё подряд. Если не ответил сам Spotify (нет
Premium у владельца приложения, предохранитель), повтор ждёт, пока Spotify
снова заработает, и такие попытки в RETRY_MAX не считаются: до поиска дело
не дошло.

  follow.py [--dry] [--artist ИМЯ]
  follow.py --arrivals     только отметить скачанные релизы, доехавшие до фонотеки
  follow.py --watch        то же между разборами incoming, пока что-то качается:
                           упавшее в downtify сразу становится «не скачалось»
  follow.py --retry        повторить сейчас то, чему помешал YouTube, downtify или Spotify
  follow.py --catch-up     разово: свежие релизы, которые прежняя версия при
                           первой проверке записала известными, — в новинки
"""
import datetime
import json
import os
import re
import sys
import time
from collections import Counter, defaultdict

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import discography as disco  # noqa: E402
import download  # noqa: E402
import env  # noqa: E402
import janitordb as jdb  # noqa: E402

DRY = "--dry" in sys.argv
RESOLVE_PER_RUN = 40      # столько новых исполнителей опознаём в Deezer за ночь
NEW_DAYS = 60             # релиз старше — не новинка, а поздно добавленный старый
ARRIVE_HOURS = 6          # скачанное не доехало до фонотеки за столько — «не скачалось»
LOST_GRACE_MIN = 15       # downtify не знает о дорожке столько минут после заявки — очередь потеряна
RETRY_MAX = 3             # попыток скачать релиз, считая первую; дальше решать в пульте
RETRY_MAX_BLOCKED = 8     # то же, если мешала только блокировка YouTube или потеря очереди downtify
YT_TRIP = 10              # столько отказов YouTube за YT_WINDOW минут — пауза закачек
YT_WINDOW = 30
YT_PAUSE_HOURS = 6        # YouTube отпускает через несколько часов
DRIP = 15                 # релизов, которым помешал Spotify, — в очередь за круг сторожа (--watch)
DRIP_INFLIGHT = 40        # …и только пока в работе меньше стольких: ровный поток, а не пачка
BOT = re.compile(r"not a bot|sign in to confirm(?! your age)", re.I)
LOST = ("lost", "downtify потерял задачу (перезапускался?)")
BLOCKED = {"youtube", "lost"}   # виды сбоя, в которых сам релиз не виноват
AGE = re.compile(r"confirm your age|inappropriate for some users", re.I)
VA = {"various artists", "various", "va", "сборник", "разные исполнители", "v a"}


def parse_ts(s):
    try:
        return datetime.datetime.fromisoformat(str(s)[:19])
    except ValueError:
        return None


def owner(it):
    """Чей это трек: исполнитель альбома, если он не «сборник», иначе исполнитель трека."""
    aa = it["albumartist"]
    if aa and disco.norm_name(aa) not in VA:
        return disco.primary_artist(aa)
    return disco.primary_artist(it["artist"])


def sync_artists(con, lib, min_tracks):
    """Исполнители из фонотеки: новых заводим, у известных обновляем счётчик."""
    count, spelled = Counter(), defaultdict(Counter)
    for it in lib.items:
        name = owner(it)
        k = disco.norm_name(name)
        if not k or k in VA:
            continue
        count[k] += 1
        spelled[k][name] += 1
    existing = {}
    for r in con.execute("SELECT id, name FROM artists"):
        existing.setdefault(disco.norm_name(r["name"]), r["id"])
    added = 0
    for k, n in count.items():
        if k in existing:
            if not DRY:
                con.execute("UPDATE artists SET library_tracks=? WHERE id=?", (n, existing[k]))
        elif n >= min_tracks:
            added += 1
            if not DRY:
                con.execute("INSERT INTO artists(name, source, library_tracks, created_at) VALUES (?, 'auto', ?, ?)",
                            (spelled[k].most_common(1)[0][0], n, jdb.now()))
    return added


# Пометки, которые follow.py ставит сам и сам же перепроверяет раз в
# RECHECK_DAYS дней: фонотека растёт, Deezer отвечает по-разному. Без этого
# пометка от сбоя одного дня висела вечно — с 2026-09-28 по 2026-12-01 так
# стояли 52 исполнителя, их альбомы не дополнялись. Выбор человека в пульте
# (deezer_id) и исключённых перепроверка не трогает.
RECHECK = ("нет в Deezer", "в Deezer не нашёлся, есть похожие", "в Deezer тёзка без общих треков",
           "несколько кандидатов")
RECHECK_DAYS = 7


def resolve_ids(con, lib, only=None):
    """Опознать исполнителей в Deezer. Неоднозначных — пометить для пульта."""
    since = (datetime.datetime.now() - datetime.timedelta(days=RECHECK_DAYS)).isoformat(timespec="seconds")
    q = ("SELECT * FROM artists WHERE deezer_id IS NULL AND excluded=0 AND follow=1 AND (attention IS NULL "
         "OR (attention IN (%s) AND coalesce(attention_at, '') < ?)) "
         "ORDER BY attention IS NOT NULL, library_tracks DESC" % ",".join("?" * len(RECHECK)))
    rows = con.execute(q, RECHECK + (since,)).fetchall()
    if only:
        rows = [r for r in rows if disco.name_keys(r["name"]) & disco.name_keys(only)]
    rows = rows[:RESOLVE_PER_RUN]
    done = unclear = 0
    for a in rows:
        try:
            cands = disco.search_artists(a["name"], lib, strict=True)
        except disco.DeezerDown as e:
            # сбой — не ответ: без пометки, проверится на следующем круге
            print("   ~ %-28s Deezer не ответил (%s), повторю" % (a["name"][:28], e))
            continue
        best = disco.pick_artist(cands)
        if best is not None:
            taken = con.execute("SELECT name FROM artists WHERE deezer_id=?", (str(best["id"]),)).fetchone()
            if taken is not None:
                # «ЛСП» и «LSP» — один исполнитель, записанный в фонотеке по-разному
                attention, info = "тот же исполнитель, что и «%s»" % taken["name"], None
            else:
                print("   = %-28s -> Deezer %s «%s» (пересечение %d)"
                      % (a["name"][:28], best["id"], best["name"], best["overlap"]))
                if not DRY:
                    con.execute("UPDATE artists SET deezer_id=?, deezer_name=?, picture=?, info=NULL, "
                                "attention=NULL, attention_at=NULL WHERE id=?",
                                (str(best["id"]), best["name"], best["picture"], a["id"]))
                done += 1
                continue
        elif not cands:
            attention, info = "нет в Deezer", None
        else:
            exact = [c for c in cands if c["exact"]]
            if not exact:
                attention = "в Deezer не нашёлся, есть похожие"
            elif not any(c["overlap"] for c in exact):
                attention = "в Deezer тёзка без общих треков"
            else:
                attention = "несколько кандидатов"
            info = json.dumps(cands[:5], ensure_ascii=False)
        print("   ? %-28s %s" % (a["name"][:28], attention))
        unclear += 1
        if not DRY:
            con.execute("UPDATE artists SET attention=?, info=?, attention_at=? WHERE id=?",
                        (attention, info, datetime.datetime.now().isoformat(timespec="seconds"), a["id"]))
    return done, unclear


def check(con, a, lib, ok_t, auto):
    """Релизы одного исполнителя. Вернуть (новинок, в очередь)."""
    today = datetime.date.today().isoformat()
    # анонс с датой из будущего не записываем вовсе: иначе в день выхода он
    # был бы уже «известным» и в новинки не попал
    rels = [r for r in disco.releases_of(a["deezer_id"]) if (r.get("release_date") or "") <= today]
    if not rels:
        return 0, 0
    known = {r["provider_id"] for r in con.execute(
        "SELECT provider_id FROM releases WHERE provider='deezer' AND artist_id=?", (a["id"],))}
    fresh = [r for r in rels if str(r["id"]) not in known]
    latest = max((r.get("release_date") or "") for r in rels)
    days = int(jdb.setting(con, "follow_new_days", NEW_DAYS))
    cutoff = (datetime.date.today() - datetime.timedelta(days=days)).isoformat()
    first = a["last_checked"] is None
    # свежее (не старше follow_new_days) — в новинки и при первой проверке;
    # качается по переключателю auto_download, как любая новинка
    new = [r for r in fresh if (r.get("release_date") or "") >= cutoff]
    old = [r for r in fresh if r not in new]

    queued = 0
    if not DRY:
        disco.store(con, a["id"], [disco.release_row(r) for r in old], "known")
    if new:
        resolved = disco.resolve(a["deezer_id"], a["deezer_name"] or a["name"], lib, ok_t=ok_t, releases=new)
        for r in resolved:
            c = r["counts"]
            print("   + %-24s %-10s %-34s есть %d, версий %d, спросить %d, скачать %d"
                  % (a["name"][:24], r["release_date"], str(r["title"])[:34], c.get("have", 0) + c.get("dup", 0),
                     c.get("version", 0), c.get("ask", 0), c.get("get", 0)))
        if not DRY:
            ids = disco.store(con, a["id"], resolved,
                              lambda r: "in_library" if not r["counts"].get("get") and not r["counts"].get("ask")
                              else "new")
            if auto:
                for r in resolved:
                    if r["counts"].get("get"):
                        jdb.enqueue(con, "download", {"release_id": ids[r["provider_id"]]})
                        con.execute("UPDATE releases SET status='queued' WHERE id=?", (ids[r["provider_id"]],))
                        queued += 1
    if not DRY:
        con.execute("UPDATE artists SET last_checked=?, last_release_date=? WHERE id=?",
                    (jdb.now(), latest or None, a["id"]))
    return len(new), queued


def catch_up(con, lib, ok_t):
    """Разово: свежие релизы, которые первая проверка записала известными.

    Прежняя версия при первой проверке исполнителя запоминала всё подряд, и
    вышедшее за последние недели в новинки не попадало. Здесь такие релизы
    разбираются против фонотеки: чего нет — «ждут решения», всё есть — «в
    фонотеке». Сами не качаются. Анонсы с датой из будущего убираются, чтобы
    в день выхода прийти новинками.
    """
    today = datetime.date.today().isoformat()
    days = int(jdb.setting(con, "follow_new_days", NEW_DAYS))
    cutoff = (datetime.date.today() - datetime.timedelta(days=days)).isoformat()
    total = waiting = 0
    for a in con.execute("SELECT * FROM artists WHERE deezer_id IS NOT NULL AND follow=1 AND excluded=0").fetchall():
        rows = con.execute(
            "SELECT * FROM releases WHERE artist_id=? AND status='known' AND tracks_total IS NULL "
            "AND release_date >= ? AND release_date <= ?", (a["id"], cutoff, today)).fetchall()
        if not rows:
            continue
        rels = [{"id": r["provider_id"], "title": r["title"], "record_type": r["type"],
                 "release_date": r["release_date"], "cover_medium": r["cover"], "link": r["link"]} for r in rows]
        resolved = disco.resolve(a["deezer_id"], a["deezer_name"] or a["name"], lib, ok_t=ok_t, releases=rels)
        ids = disco.store(con, a["id"], resolved, "new")
        for r in resolved:
            c = r["counts"]
            st = "in_library" if not c.get("get") and not c.get("ask") else "new"
            con.execute("UPDATE releases SET status=? WHERE id=?", (st, ids[r["provider_id"]]))
            total += 1
            waiting += st == "new"
            print("   %s %-22s %-10s %-34s скачать %d%s" % ("+" if st == "new" else "=", a["name"][:22],
                  r["release_date"], str(r["title"])[:34], c.get("get", 0), "  фит" if r.get("feat") else ""))
    gone = con.execute("DELETE FROM releases WHERE status='known' AND release_date > ?", (today,)).rowcount
    print("свежих релизов разобрано: %d, ждут решения: %d, уже в фонотеке: %d; анонсов из будущего убрано: %d"
          % (total, waiting, total - waiting, gone))


def not_arrived(lib, rel, tracks):
    """Дорожки релиза, которых в фонотеке всё ещё нет.

    Доехавшую узнаём по id трека Spotify (downtify качает по нему, beets
    пишет его в mb_trackid) или по ISRC. Иначе — по названию и длине у того
    же исполнителя или в альбоме с тем же названием. Имя исполнителя в Spotify
    бывает другим («Endspiel» у «Эндшпиля», «Pasha Technique» у «Паши
    Техника»), его берём с дорожек, узнанных по id. Название сверяем и без
    хвоста « - …»: так Spotify пишет то, что у Deezer в скобках.
    """
    names = disco.name_keys(rel["artist"]) | disco.name_keys(rel["deezer_name"])
    rest = []
    for t in tracks:
        info = jdb.loads(t["info"], {}) or {}
        names |= disco.name_keys(info.get("artist"))
        it = lib.by_track_id.get(info.get("spotify_id") or "") or lib.by_isrc.get(t["isrc"] or "")
        if it is None:
            rest.append(t)
            continue
        for n in disco.artist_names(it["artist"]) + disco.artist_names(it["albumartist"]):
            names |= disco.name_keys(n)
    album = disco.title_keys(rel["title"])

    def by_name(t):
        for it in lib.titled(t["title"]):
            if abs(it["length"] - (t["duration"] or 0)) > disco.LEN_SAME:
                continue
            if disco.title_keys(it["album"]) & album:
                return True
            if any(disco.name_keys(n) & names for n in disco.artist_names(it["artist"]) + disco.artist_names(it["albumartist"])):
                return True
        return False

    return [t for t in rest if not by_name(t)]


# дубль из incoming, отбракованный leftovers.py: с какой разницей длины
# считать, что лежащая в фонотеке копия — та же версия (как в leftovers)
TWIN_LEN = 20


def strict_title(s):
    s = str(s or "").lower().replace("ё", "е")
    return re.sub(r"[^a-zа-я0-9]+", " ", s).strip()


def parked_twins(con, lib, rel, tracks):
    """Скачанное доехало, но оказалось дублем — leftovers.py убрал его в
    карантин, оставив копию из фонотеки. Сам релиз при этом не получает
    дорожку, и раньше это выглядело как «не доехало».

    Вернуть (есть такая же: [дорожки], YouTube дал другую версию: [дорожки]).
    Копия той же длины (до TWIN_LEN) — дорожка в фонотеке. Длина сильно
    другая — downtify взял с YouTube не ту версию (сингл вместо альбомной,
    полную вместо короткой), а она совпала с уже имеющейся.
    """
    rows = con.execute("SELECT title, artist, kept_path FROM quarantine WHERE reason='duplicate' "
                       "AND original_path LIKE '/incoming/%' AND moved_at>=?",
                       (rel["decided_at"] or "",)).fetchall()
    if not rows:
        return [], []
    names = disco.name_keys(rel["artist"]) | disco.name_keys(rel["deezer_name"])
    by_path = {it["path"]: it for it in lib.items}
    same, other = [], []
    for t in tracks:
        # название буква в букву, со скобками: downtify пишет в теги название
        # из Spotify, а по ключам без скобок «Headlong (Embryo…)» склеивался
        # с обычным «Headlong», скачанным для другого релиза
        key = strict_title(t["title"])
        for q in rows:
            if strict_title(q["title"]) != key:
                continue
            if not any(disco.name_keys(n) & names for n in disco.artist_names(q["artist"])):
                continue
            kept = by_path.get(q["kept_path"] or "")
            if kept is None:
                continue
            if abs(kept["length"] - (t["duration"] or 0)) <= TWIN_LEN:
                same.append(t)
            else:
                other.append(t)
            break
    return same, other


def not_in_spotify(t):
    """Дорожку искали в Spotify и не нашли, и на YouTube Music с SoundCloud
    тоже: её не качали и не скачают."""
    info = jdb.loads(t["info"], {}) or {}
    return "spotify_id" in info and not info["spotify_id"] and not info.get("youtube_id") \
        and not info.get("soundcloud")


def titles(tracks):
    names = ["«%s»" % t["title"] for t in tracks[:4]]
    return ", ".join(names) + (" и ещё %d" % (len(tracks) - 4) if len(tracks) > 4 else "")


ARRIVAL_PARTS = ("не доехало до фонотеки: ", "YouTube дал другую версию, такая уже есть: ")


def arrival_note(note, rest, wrong):
    """Причина у релиза, уже записанного в «не скачалось», с пересчитанными
    «не доехало» и «YouTube дал другую версию». Прочие части (ошибка downtify,
    нет в Spotify) остаются как были: их без очереди downtify не проверить.
    Прежде такой релиз навсегда оставался с первой причиной."""
    if not note or not any(p in note for p in ARRIVAL_PARTS):
        return note
    parts = [p for p in note.split("; ") if p and not p.startswith(ARRIVAL_PARTS)]
    keep = [p for p in parts if p != "повторю ночью"]
    wrong = [t for t in wrong if t in rest]
    late = [t for t in rest if t not in wrong and not not_in_spotify(t)
            and not (jdb.loads(t["info"], {}) or {}).get("fetch_error")]
    if wrong:
        keep.append(ARRIVAL_PARTS[1] + titles(wrong))
    if late:
        keep.append(ARRIVAL_PARTS[0] + titles(late))
    if "повторю ночью" in parts:
        keep.append("повторю ночью")
    return "; ".join(keep) or note


def downtify_queue():
    """Что downtify знает о песнях: {id трека Spotify: (статус, сообщение)}.

    Очередь живёт в памяти downtify до его перезапуска; у повторённой песни
    в ней несколько записей — берём последнюю. Не ответил — None.
    """
    import requests
    try:
        q = requests.get(env.DOWNTIFY_URL + "/api/queue", timeout=30).json()
    except Exception:
        return None
    out = {}
    for i in q if isinstance(q, list) else []:
        sid = (i.get("song") or {}).get("song_id")
        if sid:
            out[sid] = (str(i.get("status") or ""), str(i.get("message") or ""))
    return out


def fetch_error(message):
    """Причина из сообщения downtify: (вид, текст для пульта)."""
    if re.search(r"HTTP Error 403", message):
        return "youtube", "YouTube временно режет закачки (403)"
    if BOT.search(message):
        return "youtube", "YouTube временно не отдаёт звук (просит подтвердить, что не бот)"
    if AGE.search(message):
        return "youtube", "YouTube отдаёт эту загрузку только после входа (возрастное ограничение)"
    m = re.sub(r"^(error:\s*)+", "", message.strip(), flags=re.I)
    return "downtify", "downtify: %s" % (m[:120] or "ошибка")


def attempts(con, release_id):
    # попытка, на которой Spotify не ответил или стояла пауза YouTube, до
    # downtify не дошла — не в счёт
    return con.execute("SELECT count(*) FROM actions WHERE kind='download' "
                       "AND json_extract(payload, '$.release_id')=? "
                       "AND NOT (status='failed' AND (result LIKE ? OR result LIKE ?))",
                       (release_id, "ошибка: %s%%" % download.SPOTIFY_DOWN,
                        "ошибка: %s%%" % download.YOUTUBE_PAUSED)).fetchone()[0]


def retry_limit(kinds):
    """Сколько попыток дать релизу: блокировка YouTube и потеря очереди
    downtify к самому релизу отношения не имеют — 2026-11-20 у альбомов Кино
    все три попытки сгорели на одной волне 403."""
    kinds = {k for k in kinds if k}
    return RETRY_MAX_BLOCKED if kinds and kinds <= BLOCKED | {"spotify"} else RETRY_MAX


def youtube_hits(n):
    """Учесть n свежих отказов YouTube; набралось YT_TRIP за YT_WINDOW минут —
    включить паузу закачек. Вернуть True, если пауза включилась сейчас."""
    if not n or DRY:
        return False
    st = download.youtube_state()
    now = time.time()
    hits = [h for h in st.get("hits") or [] if now - h < YT_WINDOW * 60] + [now] * n
    st["hits"] = hits[-200:]
    tripped = False
    if len(hits) >= YT_TRIP and now >= float(st.get("until") or 0):
        st["until"] = now + YT_PAUSE_HOURS * 3600
        st["why"] = "%d отказов YouTube за %d мин" % (len(hits), YT_WINDOW)
        st["hits"] = []
        tripped = True
    download.youtube_save(st)
    return tripped


def drop_queued(con):
    """Пауза включилась: убрать из очереди downtify то, что ещё не начало
    качаться, — получит те же 403. У дорожек — вид сбоя «youtube», ночью
    после паузы они уйдут снова. Вернуть число убранных."""
    import requests
    try:
        q = requests.get(env.DOWNTIFY_URL + "/api/queue", timeout=30).json()
    except Exception:
        return 0
    waiting = {(i.get("song") or {}).get("song_id") for i in q if isinstance(i, dict) and i.get("status") == "queued"}
    waiting.discard(None)
    n = 0
    for t in con.execute("SELECT t.id, t.info FROM release_tracks t JOIN releases r ON r.id=t.release_id "
                         "WHERE r.status='downloading'").fetchall():
        info = jdb.loads(t["info"], {}) or {}
        sid = info.get("spotify_id") or info.get("youtube_id")
        if sid not in waiting:
            continue
        try:
            requests.delete(env.DOWNTIFY_URL + "/api/queue/item", params={"song_id": sid}, timeout=30)
        except Exception:
            continue
        info["fetch_error"] = "youtube"
        info["fetch_note"] = "отложено: %s" % download.YOUTUBE_PAUSED
        con.execute("UPDATE release_tracks SET info=? WHERE id=?", (json.dumps(info, ensure_ascii=False), t["id"]))
        n += 1
    return n


def retry_failed(con, limit=None, kinds_only=None):
    """Повторить скачивание, которому помешал YouTube, downtify или Spotify.

    Такие сбои проходят сами: YouTube после пачки закачек просит
    «подтвердить, что не бот», а через несколько часов отпускает; Spotify
    отвечает снова, когда у владельца приложения опять есть Premium. Пока
    предохранитель Spotify открыт, такие релизы ждут. Не больше RETRY_MAX
    попыток на релиз. То, чего нет в Spotify, и то, что скачалось, но не
    доехало до фонотеки, повтором не лечится. Вернуть число релизов.
    """
    n = 0
    paused = download.spotify_paused()
    yt_paused = download.youtube_paused()
    if kinds_only and (paused or yt_paused):
        return 0   # капля ждёт молча: иначе сотни строк «подожду» на каждом круге
    for rel in con.execute("SELECT id, title FROM releases WHERE status='failed' ORDER BY decided_at, id").fetchall():
        if limit is not None and n >= limit:
            break
        kinds = {(jdb.loads(t["info"], {}) or {}).get("fetch_error")
                 for t in con.execute("SELECT info FROM release_tracks WHERE release_id=?", (rel["id"],))}
        if kinds_only and not kinds & kinds_only:
            continue
        if not kinds & {"youtube", "downtify", "spotify", "lost"} or attempts(con, rel["id"]) >= retry_limit(kinds):
            continue
        if "spotify" in kinds and paused:
            print("   ~ Spotify на паузе (%s), подожду: %s" % (paused, rel["title"][:60]))
            continue
        if yt_paused:
            print("   ~ YouTube на паузе (%s), подожду: %s" % (yt_paused, rel["title"][:60]))
            continue
        n += 1
        print("   ~ повторю: %s" % rel["title"][:60])
        if not DRY:
            jdb.enqueue(con, "download", {"release_id": rel["id"], "retry": 1})
            con.execute("UPDATE releases SET status='queued', note=NULL WHERE id=?", (rel["id"],))
    return n


def drip(con):
    """Помешал Spotify — повтор сразу после его паузы, по капле, а не ночью разом.

    2026-11-30 Spotify забанил ключ на 4 часа; 846 заявок за секунды стали
    «не скачалось, повторю ночью» — 9 часов простоя после конца бана, а в
    05:00 все разом, той же пачкой, что и выбила бан. Здесь — на каждом круге
    сторожа не больше DRIP релизов и только пока в работе меньше DRIP_INFLIGHT;
    снова пауза Spotify или YouTube — капля сама останавливается."""
    inflight = con.execute("SELECT count(*) FROM releases WHERE status IN ('queued', 'downloading')").fetchone()[0]
    room = min(DRIP, DRIP_INFLIGHT - inflight)
    if room <= 0:
        return 0
    n = retry_failed(con, limit=room, kinds_only={"spotify"})
    if n:
        print("   капля после паузы Spotify: в очередь %d (в работе было %d)" % (n, inflight))
        if not DRY:
            open(env.WAKE, "w").close()   # сторож не ждёт конца паузы между кругами
    return n


def recheck_downloads(con, lib):
    """Скачанное доехало до фонотеки? Тогда релиз — «в фонотеке».

    Иначе — «не скачалось» с причиной, как только она ясна: downtify сообщил
    об ошибке, в Spotify нашлось не всё, скачивание упало, скачанное не
    доехало за ARRIVE_HOURS. Доедет позже — всё равно станет «в фонотеке».
    Вернуть (в фонотеку, не скачалось).
    """
    moved = failed = yt_new = 0
    now = datetime.datetime.now()
    queue = False   # ещё не спрашивали; None — downtify не ответил
    waiting = None  # названия файлов в incoming, читаются один раз

    def put(rel, status, note):
        if not DRY:
            con.execute("UPDATE releases SET status=?, note=? WHERE id=?", (status, note, rel["id"]))
            if status == "in_library":
                ARRIVED.append(rel["id"])
        print("   %s %-22s %-34s %s" % ("=" if status == "in_library" else "!", (rel["artist"] or "")[:22],
                                       rel["title"][:34], note or "в фонотеке"))

    for rel in con.execute("SELECT r.*, a.name AS artist, a.deezer_name FROM releases r "
                           "LEFT JOIN artists a ON a.id=r.artist_id "
                           "WHERE r.status IN ('queued', 'downloading', 'failed')").fetchall():
        rows = con.execute("SELECT * FROM release_tracks WHERE release_id=? ORDER BY id", (rel["id"],)).fetchall()
        # повторы без своего релиза качаются с этим (download.orphans) — их и ждём.
        # У ушедшего в downtify — только те, что ушли (пометка orphan): иначе
        # к нему приписываются повторы релизов, упавших уже после скачивания
        if rel["status"] == "queued":
            orph = download.orphans(con, rel, rows)
        else:
            orph = download.sent_orphans(con, rel, rows)
        tracks = [t for t in rows if disco.wanted(t)] + orph
        if not tracks:
            if rel["status"] == "queued":
                # скачивать было нечего, а релиз остался «в очереди» навсегда
                act = con.execute("SELECT status FROM actions WHERE kind='download' "
                                  "AND json_extract(payload, '$.release_id')=? ORDER BY id DESC LIMIT 1",
                                  (rel["id"],)).fetchone()
                if act is not None and act["status"] in ("done", "failed"):
                    put(rel, "new", "скачивать нечего: спорные дорожки ждут решения")
            continue
        rest = not_arrived(lib, rel, tracks)
        twin_same, twin_other = parked_twins(con, lib, rel, rest) if rest else ([], [])
        rest = [t for t in rest if t not in twin_same]
        if not rest:
            moved += 1
            put(rel, "in_library", None)
            continue
        if rel["status"] == "failed":
            # причина могла устареть: дубль нашёлся в карантине уже после того,
            # как релиз записали в «не скачалось»
            note = arrival_note(rel["note"], rest, twin_other)
            if note != rel["note"]:
                put(rel, "failed", note)
            continue
        if rel["status"] == "queued":
            # скачивание не состоялось: действие упало, а релиз остался в очереди
            act = con.execute("SELECT status, result FROM actions WHERE kind='download' "
                              "AND json_extract(payload, '$.release_id')=? ORDER BY id DESC LIMIT 1",
                              (rel["id"],)).fetchone()
            if act is not None and act["status"] == "failed":
                failed += 1
                put(rel, "failed", re.sub(r"^(ошибка|отклонено): ", "", act["result"] or "") or "скачивание упало")
            continue
        if rel["status"] != "downloading":
            continue
        if queue is False:
            queue = downtify_queue()
        broken = {}
        for t in rest:
            info = jdb.loads(t["info"], {}) or {}
            st = (queue or {}).get(info.get("spotify_id") or info.get("youtube_id") or "")
            if st and st[0] == "error":
                broken[t["id"]] = fetch_error(st[1])
            elif info.get("fetch_note") and not (st and st[0] in ("queued", "downloading", "done")):
                # ошибку видели раньше, а downtify с тех пор перезапускался
                broken[t["id"]] = (info.get("fetch_error") or "downtify", info["fetch_note"])
        yt_new += remember(con, rest, broken)
        lost = [t for t in rest if not_in_spotify(t)]
        late = [t for t in rest if t["id"] not in broken and not not_in_spotify(t) and t not in twin_other]
        since = parse_ts(rel["decided_at"])
        # потерю очереди видно сразу, не через ARRIVE_HOURS: после выключения
        # света 2026-11-29 21 релиз висел «качается», хотя downtify о них уже
        # не знал. LOST_GRACE_MIN — чтобы свежая заявка успела дойти до downtify
        if queue is not None and (since is None or now - since >= datetime.timedelta(minutes=LOST_GRACE_MIN)):
            # downtify ответил, но о дорожке не знает ничего: очередь живёт в
            # памяти и пропала при перезапуске (2026-11-20 так пропали 77
            # дорожек Кино). Это не «не доехало», а повод повторить
            # скачанное, но ещё не разобранное сторожем (MusicBrainz тормозит
            # импорт часами) — не потеря: файл лежит в incoming
            if waiting is None:
                waiting = incoming_titles()
            for t in late:
                info = jdb.loads(t["info"], {}) or {}
                sid = info.get("spotify_id") or info.get("youtube_id")
                if sid and not info.get("soundcloud") and sid not in queue and loose_key(t["title"]) not in waiting:
                    broken[t["id"]] = LOST
            late = [t for t in late if t["id"] not in broken]
            remember(con, rest, broken)
        if late and since is not None and now - since < datetime.timedelta(hours=ARRIVE_HOURS):
            continue
        wrong = [t for t in twin_other if t["id"] not in broken]
        failed += 1
        parts = []
        for why in sorted(set(broken.values())):
            ts = [t for t in rest if broken.get(t["id"]) == why]
            parts.append(why[1] if len(ts) == len(tracks) else "%s: %s" % (why[1], titles(ts)))
        other = [t for t in lost if (jdb.loads(t["info"], {}) or {}).get("spotify_alt")]
        lost = [t for t in lost if t not in other]
        if lost:
            parts.append("в Spotify не нашлось: " + titles(lost))
        if other:
            parts.append("в Spotify только другая версия: " + titles(other))
        if wrong:
            parts.append("YouTube дал другую версию, такая уже есть: " + titles(wrong))
        if late:
            parts.append("не доехало до фонотеки: " + titles(late))
        if broken and attempts(con, rel["id"]) < retry_limit({why[0] for why in broken.values()}):
            parts.append("повторю ночью")
        put(rel, "failed", "; ".join(parts))
    if youtube_hits(yt_new):
        n = drop_queued(con)
        print("   ! пауза закачек YouTube %s; убрано из очереди downtify: %d" % (download.youtube_paused(), n))
    return moved, failed


ARRIVED = []   # релизы, ставшие «в фонотеке» за этот запуск (recheck_downloads)


def queue_finish(con):
    """Доехавшие релизы — в очередь доводки (finish.py): она прогонит по ним
    ночную цепочку и напишет в Telegram «готово, можно слушать»."""
    if DRY or not ARRIVED:
        return
    have = jdb.loads(jdb.meta_get(con, "finish_pending"), []) or []
    jdb.meta_set(con, "finish_pending", json.dumps(list(dict.fromkeys(have + ARRIVED))))


def fill_arrived(con):
    """Доехавшему альбому сразу — копии песен, что уже лежат в других
    альбомах (fill.py, шаг 1). Раньше это делалось только ночью, и альбом,
    докачанный днём, до утра был дырявым: «CREEPSHOW 2» — 12 из 14,
    «Demon pump» и «Мои ангелы» были синглами (2026-11-29). Новых закачек
    отсюда не ставим (--no-download): их бюджет — ночной."""
    if DRY or not ARRIVED:
        return
    queue_finish(con)
    import subprocess
    con.commit()
    fill = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fill.py")
    for rid in dict.fromkeys(ARRIVED):
        try:
            r = subprocess.run([sys.executable, fill, "--release", str(rid), "--no-download"],
                               capture_output=True, text=True, timeout=900)
        except subprocess.TimeoutExpired:
            print("   !! fill.py --release %d: не уложился в 15 мин" % rid)
            continue
        for line in (r.stdout or "").splitlines():
            if line.startswith("   + "):
                print(line)
        if r.returncode:
            print("   !! fill.py --release %d: %s" % (rid, (r.stderr or "").strip().splitlines()[-1:] or "ошибка"))
    del ARRIVED[:]


def loose_key(title):
    s = (title or "").lower().replace("ё", "е")
    return re.sub(r"[\W_]+", "", s)


def incoming_titles():
    """Названия песен из файлов, ждущих разбора в incoming. downtify называет
    их «Исполнитель - Альбом - Песня», SoundCloud — «Исполнитель - Песня»:
    песня — последняя часть."""
    out = set()
    try:
        names = os.listdir(env.INCOMING_DIR)
    except OSError:
        return out
    for n in names:
        base, ext = os.path.splitext(n)
        if ext.lower() in env.AUDIO_EXT:
            out.add(loose_key(base.split(" - ")[-1]))
    return out


def remember(con, rest, broken):
    """Записать вид и текст сбоя у дорожки сразу, как он виден: очередь
    downtify живёт в памяти, и после его перезапуска причина пропала бы, а
    по виду сбоя ночью решается, повторять ли. Вернуть, сколько дорожек
    впервые получили отказ YouTube, — для паузы закачек."""
    n = 0
    for t in rest:
        why = broken.get(t["id"])
        if not why:
            continue
        row = con.execute("SELECT info FROM release_tracks WHERE id=?", (t["id"],)).fetchone()
        info = jdb.loads(row["info"] if row else None, {}) or {}
        if info.get("fetch_error") == why[0] and info.get("fetch_note") == why[1]:
            continue
        if why[0] == "youtube":
            n += 1
        info["fetch_error"], info["fetch_note"] = why
        if not DRY:
            con.execute("UPDATE release_tracks SET info=? WHERE id=?", (json.dumps(info, ensure_ascii=False), t["id"]))
    return n


FLAGS = {"--dry", "--arrivals", "--watch", "--retry", "--catch-up"}


def main():
    only = None
    args = sys.argv[1:]
    if "--artist" in args:
        i = args.index("--artist")
        if i + 1 >= len(args):
            sys.exit(__doc__)
        only = args[i + 1]
        args = args[:i] + args[i + 2:]
    # незнакомый флаг — не полный проход: 2026-11-20 «--help» поставил в
    # очередь новинку
    if any(a not in FLAGS for a in args):
        sys.exit(__doc__)
    con = jdb.connect()
    if "--arrivals" in sys.argv:
        # только отметить доехавшее: сторож зовёт это сразу после разбора
        # incoming, чтобы скачанный релиз не висел «качается» до ночи
        arrived, failed = recheck_downloads(con, disco.Library())
        print("доехало до фонотеки релизов: %d, не скачалось: %d" % (arrived, failed))
        fill_arrived(con)
        if os.environ.get("JANITOR_STATS_OUT") and not DRY:
            with open(os.environ["JANITOR_STATS_OUT"], "w", encoding="utf-8") as f:
                json.dump({"arrived": arrived, "failed": failed}, f)
        return
    if "--watch" in sys.argv:
        # то, чему помешал Spotify, — обратно в очередь по капле, как только
        # он снова отвечает (не ждать ночи)
        drip(con)
        # между разборами incoming: пока что-то качается, смотрим, не упало
        # ли оно в downtify; пишем в лог только перемены
        if con.execute("SELECT 1 FROM releases WHERE status='downloading' LIMIT 1").fetchone():
            recheck_downloads(con, disco.Library())
            fill_arrived(con)
        return
    if "--retry" in sys.argv:
        n = retry_failed(con)
        print("повторить скачивание: %d" % n)
        if n and not DRY:
            # сторож не ждёт конца паузы: скачивание уйдёт на следующем круге
            open(env.WAKE, "w").close()
        return
    if "--catch-up" in sys.argv:
        catch_up(con, disco.Library(), float(jdb.setting(con, "ref_ok")))
        return
    # сбои YouTube, downtify и Spotify проходят сами — ночью повторяем, и при
    # выключенном слежении тоже: скачивание могло прийти из «Дискографии»
    retried = 0 if only else retry_failed(con)
    if retried:
        print("повторю скачивание, которому мешал YouTube, downtify или Spotify: %d" % retried)
    if jdb.setting(con, "follow_enabled") != "1" and not only:
        print("слежение выключено в настройках")
        return
    lib = disco.Library()
    ok_t = float(jdb.setting(con, "ref_ok"))
    auto = jdb.setting(con, "auto_download") == "1"

    added = sync_artists(con, lib, int(jdb.setting(con, "follow_min_tracks")))
    print("исполнителей из фонотеки добавлено: %d" % added)
    done, unclear = resolve_ids(con, lib, only)
    print("опознано в Deezer: %d, требуют выбора в пульте: %d" % (done, unclear))

    rows = con.execute("SELECT * FROM artists WHERE deezer_id IS NOT NULL AND follow=1 AND excluded=0 "
                       "ORDER BY last_checked IS NOT NULL, last_checked").fetchall()
    if only:
        rows = [r for r in rows if disco.name_keys(r["name"]) & disco.name_keys(only)]
    new = queued = firsts = 0
    for a in rows:
        if a["last_checked"] is None:
            firsts += 1
        try:
            n, q = check(con, a, lib, ok_t, auto)
        except Exception as e:
            print("   !! %s: %s" % (a["name"], str(e)[:80]))
            continue
        new += n
        queued += q
    arrived, failed = recheck_downloads(con, lib)
    queue_finish(con)
    print("проверено исполнителей: %d (впервые: %d) | новинок: %d | в очередь на скачивание: %d | "
          "доехало до фонотеки: %d | не скачалось: %d" % (len(rows), firsts, new, queued, arrived, failed))

    stats_out = os.environ.get("JANITOR_STATS_OUT")
    if stats_out and not DRY:
        with open(stats_out, "w", encoding="utf-8") as f:
            json.dump({"artists": len(rows), "added": added, "resolved": done, "unclear": unclear,
                       "new": new, "queued": queued, "arrived": arrived, "failed": failed, "retried": retried}, f)


if __name__ == "__main__":
    main()
