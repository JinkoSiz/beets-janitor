#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Дыры в альбомах и медленный повтор скачивания.

Альбом из пульта считается скачанным, когда доехало всё, что решено качать.
А песня, которая уже лежит в фонотеке в другом альбоме, не качается второй
раз (повтор, «то же название и длина», тот же ISRC). Для фонотеки это
правильно, а в плеере альбом выглядит дырявым: «Последний герой» Кино —
7 дорожек из 10, «Ностальгия» Агаты Кристи — 5 из 35 (2026-11-27).

Решение хозяина (2026-11-27): альбом должен быть полным, а дубль файла в
другом альбоме — не беда. Поэтому каждую ночь:

1. копии. Дорожка релиза «в фонотеке», которой нет в её альбоме, но та же
   запись (ISRC или название и длина ±LEN_SAME, та же пометка версии) лежит
   в другом альбоме, — копируется в этот альбом с его тегами, номером
   дорожки из Deezer и его обложкой. YouTube не нужен. dedup.py и
   consolidate.py копию в другом альбоме не трогают («разные релизы»);
2. скачивание. Дорожка, которой в фонотеке нет вообще (live, демо, ремастер
   из deluxe-изданий — разбор помечал их «другая версия» и не качал),
   получает решение «качать», и релиз уходит в очередь;
3. медленный повтор. Релиз «не скачалось», у которого кончились ночные
   повторы follow.py (RETRY_MAX), а мешал YouTube или downtify, — раз в
   SLOW_DAYS дней пробуется снова, до SLOW_MAX попыток.

Шаги 2 и 3 делят ночной бюджет SLOW_TRACKS дорожек: 480 дорожек разом —
это волна 403 от YouTube (2026-11-20). Пока стоит пауза YouTube или
Spotify, в очередь ничего не идёт. Сначала маленькие альбомы; большой
уходит порциями по бюджету, а не целиком.

Бонусы изданий не дополняются (решение хозяина 2026-12-05): у deluxe,
box set и т.п. дополняются только дорожки основного альбома — без пометки
версии, кроме ремастера и приглашённых. Боксы Metallica по 100–150
концертников, демо и черновых миксов съедали весь ночной бюджет, а
YouTube их почти не находит. Уже поставленные в очередь бонусы снимаются
(решение «skip», пометка filled=bonus).

В конце — сводка для Telegram (строки «-- »): сколько дорожек реально нет
в фонотеке, сверкой с самой фонотекой, а не по пометкам пульта (на
2026-11-27 пульт насчитывал 294, на деле не хватало 95).

  fill.py [--dry] [--release ID] [--no-copy] [--no-download]
"""
import collections
import datetime
import json
import os
import re
import shutil
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import discography as disco  # noqa: E402
import download  # noqa: E402
import follow  # noqa: E402
import janitordb as jdb  # noqa: E402

DRY = "--dry" in sys.argv
SLOW_DAYS = 3          # медленный повтор не чаще, чем раз в столько дней
SLOW_MAX = 12          # всего попыток на релиз, считая ночные повторы follow
SLOW_TRACKS = 40       # дорожек в очередь за ночь (медленный повтор + дыры)
LEN_IN_ALBUM = 6       # секунд: дорожка уже есть в альбоме (кодирование гуляет)
FILL_TYPES = ("album", "ep", "compile")
# издание с бонусами: дополняем только основной альбом
DELUXE = re.compile(r"\bdeluxe\b|\bbox\s*set\b|\bexpanded\b|\banniversary\b|\bedition\b|"
                    r"\bbonus\b|\bиздани[ея]\b|\bюбилейн", re.I)
FLAGS = {"--dry", "--release", "--no-copy", "--no-download"}


def arg(name):
    if name in sys.argv:
        i = sys.argv.index(name)
        if i + 1 < len(sys.argv):
            return sys.argv[i + 1]
    return None


def fs(p):
    return os.fsdecode(p) if isinstance(p, bytes) else str(p)


def bitrank(it):
    """Чем лучше копия-источник: без потерь, потом битрейт."""
    lossless = 1 if str(it.format or "").upper() in ("FLAC", "ALAC", "WAV", "APE") else 0
    return (lossless, int(it.bitrate or 0))


class Lib:
    """Фонотека через beets: пишем в неё только здесь, под сторожем."""

    def __init__(self):
        import retry
        self.lib = retry.open_library()
        self.items = [it for it in self.lib.items("") if os.path.isfile(fs(it.path))]
        self.by_album = collections.defaultdict(list)
        self.by_title = collections.defaultdict(list)
        self.by_isrc = collections.defaultdict(list)
        for it in self.items:
            self.by_album[disco.norm_title(it.album)].append(it)
            for k in disco.title_keys(it.title):
                self.by_title[k].append(it)
            for code in disco.ISRC_SPLIT.split(str(getattr(it, "isrc", "") or "").upper()):
                if code:
                    self.by_isrc[code].append(it)

    def album_of(self, rel, rows):
        """Дорожки фонотеки, которые плеер покажет как альбом этого релиза.

        Альбом ищем по названию без скобок (consolidate сводит издания в
        одно), среди групп «исполнитель альбома + название» берём ту, где
        больше всего песен релиза. Вернуть список дорожек или []."""
        keys = disco.title_keys(rel["title"])
        cands = [it for k in keys for it in self.by_album.get(k, [])]
        if not cands:
            return []
        groups = collections.defaultdict(list)
        for it in disco.unique(cands):
            groups[disco.norm_name(it.albumartist)].append(it)
        want = set()
        for t in rows:
            want |= disco.title_keys(t["title"])
        names = disco.name_keys(rel["artist"]) | disco.name_keys(rel["deezer_name"])

        def score(its):
            overlap = sum(1 for it in its if disco.title_keys(it.title) & want)
            same = any(disco.name_keys(n) & names for it in its for n in disco.artist_names(it.albumartist))
            return (same, overlap)

        best = max(groups.values(), key=score)
        same, overlap = score(best)
        if overlap and not same:
            # альбом записан не на исполнителя релиза: у сборника каверов
            # «The Metallica Blacklist» было 16 «исполнителей альбома» по
            # дорожке, и 26 копий легли к Cage The Elephant (2026-11-28).
            # Такой альбом сначала собрать, а не дополнять
            print("   ? «%s»: в фонотеке альбом записан на «%s», не на «%s» — не дополняю"
                  % (rel["title"][:40], best[0].albumartist[:30], rel["artist"][:30]))
            return []
        return best if overlap else []

    def source(self, t, names, album_ids, album_keys):
        """Та же запись в другом альбоме. Вернуть лучшую копию или None.

        Тот же ISRC — или название и длина ±LEN_SAME у того же исполнителя
        (names) с той же пометкой версии. Без исполнителя «Enter Sandman» из
        «The Metallica Blacklist» (каверы других артистов) брался у самой
        Metallica, а без пометки «(Live At The Hollywood Palladium)» — живая
        запись с другого концерта (сухой прогон 2026-11-27)."""
        isrc = str(t["isrc"] or "").upper()
        dur = t["duration"] or 0
        found = [it for it in self.by_isrc.get(isrc, []) if abs(it.length - dur) <= disco.LEN_SAME] if isrc else []
        if not found:
            ver = version_key(t["title"])
            for k in disco.title_keys(t["title"]):
                for it in self.by_title.get(k, []):
                    if abs(it.length - dur) > disco.LEN_SAME or version_key(it.title) != ver:
                        continue
                    if any(disco.name_keys(n) & names for n in disco.artist_names(it.artist)):
                        found.append(it)
        # тот же альбом под другим исполнителем альбома — это развалившийся
        # альбом (его собирает consolidate), а не другая пластинка
        found = [it for it in disco.unique(found)
                 if it.id not in album_ids and not (disco.title_keys(it.album) & album_keys)]
        return max(found, key=bitrank) if found else None


# что в скобках не меняет запись: ремастер (так и в разборе), приглашённые,
# пометки площадки
SAME_REC = re.compile(r"\b(?:\d{4}\s+)?remaster(?:ed)?(?:\s+\d{4})?(?:\s+version)?\b|\bremaster\b|"
                      r"\b(?:feat|ft|featuring|with)\b.*$|\bexplicit\b|\bclean\b|\balbum version\b|"
                      r"\bремастер\w*", re.I)


def version_key(title):
    """Пометка версии в скобках и хвосте « - …» целиком, без ремастера и
    приглашённых. «Blitzkrieg (Rhythm Track Rough Mix)», «Fuel (Take 2)»,
    «Enter Sandman (Unreleased Overseer Mix)» — другие записи, хотя разбор
    их версиями не помечал: без этого копировалась студийная запись
    (сухой прогон 2026-11-28). «So What (Remastered 2021)» = «So What»."""
    parts = re.findall(r"[\(\[](.*?)[\)\]]", str(title or ""))
    tail = disco.DASH_TAIL.search(str(title or ""))
    if tail:
        parts.append(tail.group(0))
    keys = []
    for p in parts:
        k = disco.norm_name(SAME_REC.sub(" ", p))
        if k:
            keys.append(k)
    return " | ".join(sorted(keys))


def bonus(rel, t):
    """Дорожка из бонусной части издания: релиз deluxe/box set, а у дорожки
    есть пометка версии (Live, Demo, Rough Mix…)."""
    return bool(DELUXE.search(str(rel["title"] or ""))) and bool(version_key(t["title"]))


def drop_bonus(con, lib, only, stats):
    """Снять с очереди бонусы, которые fill поставил качать раньше правила."""
    q = ("SELECT r.*, a.name AS artist, a.deezer_name FROM releases r JOIN artists a ON a.id = r.artist_id "
         "WHERE r.status IN ('in_library', 'failed', 'queued', 'downloading')")
    for rel in con.execute(q + (" AND r.id=%d" % int(only) if only else "")).fetchall():
        if not DELUXE.search(str(rel["title"] or "")):
            continue
        rows = [t for t in con.execute("SELECT * FROM release_tracks WHERE release_id=? AND decision='get'",
                                       (rel["id"],)).fetchall()
                if (jdb.loads(t["info"], {}) or {}).get("filled") == "download" and bonus(rel, t)]
        rest = {t["id"] for t in follow.not_arrived(lib, rel, rows)} if rows else set()
        rows = [t for t in rows if t["id"] in rest]
        if not rows:
            continue
        print("   - бонусы «%s»: снято %d дорожек" % (rel["title"][:50], len(rows)))
        stats["bonus_dropped"] += len(rows)
        if DRY:
            continue
        for t in rows:
            con.execute("UPDATE release_tracks SET decision='skip' WHERE id=?", (t["id"],))
            note_track(con, t, filled="bonus")


def track_names(rel, t):
    """Кто исполняет дорожку: исполнитель из Deezer, а если его нет — релиза.
    У сборников и каверов (Blacklist) это не исполнитель релиза."""
    info = jdb.loads(t["info"], {}) or {}
    if info.get("artist"):
        names = set()
        for n in disco.artist_names(info["artist"]):
            names |= disco.name_keys(n)
        own = disco.name_keys(rel["artist"]) | disco.name_keys(rel["deezer_name"])
        # «Endspiel» у Deezer и «Эндшпиль» в фонотеке: свой исполнитель
        # узнаётся и по имени релиза
        return names | own if names & own else names
    return disco.name_keys(rel["artist"]) | disco.name_keys(rel["deezer_name"])


def in_album(t, album):
    dur = t["duration"] or 0
    keys = disco.title_keys(t["title"])
    isrc = str(t["isrc"] or "").upper()
    for it in album:
        if isrc and isrc in str(getattr(it, "isrc", "") or "").upper():
            return True
        if disco.title_keys(it.title) & keys and abs(it.length - dur) <= LEN_IN_ALBUM \
                and version_key(it.title) == version_key(t["title"]):
            return True
    return False


def positions(rel):
    """Номер диска и дорожки у Deezer: id дорожки -> (диск, номер)."""
    if rel["provider"] != "deezer":
        return {}
    try:
        return {str(x.get("id")): (int(x.get("disk_number") or 1), int(x.get("track_position") or 0))
                for x in disco.tracks_of(rel["provider_id"])}
    except Exception as e:
        print("   ! Deezer не ответил про «%s»: %s" % (rel["title"][:40], str(e)[:80]))
        return {}


def copy_art(dst, sib, album_obj):
    """Обложка копии — как у альбома: из соседней дорожки или файла альбома.
    Иначе у копии осталась бы обложка чужого альбома."""
    import mediafile
    imgs = []
    try:
        imgs = mediafile.MediaFile(fs(sib.path)).images or []
    except Exception:
        pass
    if not imgs and album_obj is not None and album_obj.artpath and os.path.isfile(fs(album_obj.artpath)):
        with open(fs(album_obj.artpath), "rb") as f:
            imgs = [mediafile.Image(data=f.read(), type=mediafile.ImageType.front)]
    m = mediafile.MediaFile(dst)
    m.images = imgs
    m.save()


def make_copy(L, src, sib, disc, track):
    """Копия src в альбом дорожки sib. Вернуть новый объект beets.

    Путь строим сами и копируем файл сами: путь копии не должен совпасть с
    путём источника, иначе запись тегов испортила бы сам источник."""
    from beets import util
    from beets.library import Album, Item
    album_obj = sib.get_album()
    new = Item.from_path(src.path)
    for k in Album.item_keys - {"added"}:
        try:
            new[k] = sib[k]
        except (KeyError, AttributeError):
            pass
    new.disc, new.track = disc, track
    if sib.tracktotal and track > sib.tracktotal:
        new.tracktotal = track
    new.album_id = album_obj.id if album_obj is not None else None
    # путь строит только записанная в базу дорожка (иначе «Item has no id»);
    # до копирования она смотрит на несуществующий файл, а не на источник
    # расширение beets берёт из текущего пути: без него копия легла бы
    # файлом без .mp3, и Navidrome её не увидел бы (2026-11-28)
    ext = os.path.splitext(fs(src.path))[1]
    new.path = util.bytestring_path(os.path.join(fs(L.lib.directory), ".fill-pending", "%s%s" % (os.getpid(), ext)))
    L.lib.add(new)
    dest = None
    try:
        dest = new.destination()
        if os.path.exists(fs(dest)):
            dest = util.unique_path(dest)
        if os.path.realpath(fs(dest)) == os.path.realpath(fs(src.path)):
            raise RuntimeError("путь копии совпал с источником: %s" % fs(dest))
        util.mkdirall(dest)
        shutil.copy2(fs(src.path), fs(dest))
        new.path = dest
        new.store()
        new.write()
        copy_art(fs(dest), sib, album_obj)
    except Exception:
        new.remove(delete=False)
        if dest is not None and os.path.exists(fs(dest)) \
                and os.path.realpath(fs(dest)) != os.path.realpath(fs(src.path)):
            os.remove(fs(dest))
        raise
    return new


def note_track(con, t, **kw):
    row = con.execute("SELECT info FROM release_tracks WHERE id=?", (t["id"],)).fetchone()
    info = jdb.loads(row["info"] if row else None, {}) or {}
    info.update(kw)
    con.execute("UPDATE release_tracks SET info=? WHERE id=?", (json.dumps(info, ensure_ascii=False), t["id"]))


def fill_albums(con, L, only, copy, stats):
    """Шаги 1 и 2 для релизов «в фонотеке» (у «не скачалось» — только копии).
    Вернуть [(релиз, дорожки качать)]."""
    q = ("SELECT r.*, a.name AS artist, a.deezer_name FROM releases r JOIN artists a ON a.id = r.artist_id "
         "WHERE r.status IN ('in_library', 'failed') AND r.type IN (%s)" % ",".join("?" * len(FILL_TYPES)))
    params = list(FILL_TYPES)
    if only:
        q += " AND r.id=?"
        params.append(only)
    to_get = []
    for rel in con.execute(q + " ORDER BY r.id", params).fetchall():
        rows = con.execute("SELECT * FROM release_tracks WHERE release_id=? ORDER BY id", (rel["id"],)).fetchall()
        if not rows:
            continue
        album = L.album_of(rel, rows)
        if not album:
            stats["no_album"] += 1
            continue
        missing = [t for t in rows if (t["decision"] or "") != "skip" and not in_album(t, album)]
        extra = [t for t in missing if bonus(rel, t)]
        if extra:
            stats["bonus"] += len(extra)
            missing = [t for t in missing if not bonus(rel, t)]
        if not missing:
            continue
        stats["holed"] += 1
        pos = positions(rel)
        taken = {(it.disc or 1, it.track) for it in album}
        last = max([it.track or 0 for it in album] + [0])
        ids = {it.id for it in album}
        sib = max(album, key=lambda it: (it.album_id is not None, bitrank(it)))
        need = []
        for t in missing:
            src = L.source(t, track_names(rel, t), ids, disco.title_keys(rel["title"]))
            if src is None:
                need.append(t)
                continue
            disc, track = pos.get(str(t["provider_id"]), (1, 0))
            if not track or (disc, track) in taken:
                last += 1
                disc, track = (sib.disc or 1), last
            taken.add((disc, track))
            print("   + копия «%s» -> «%s» (из «%s», %s/%s)"
                  % (t["title"][:40], rel["title"][:40], src.album[:30], disc, track))
            stats["copies"] += 1
            if DRY or not copy:
                continue
            try:
                new = make_copy(L, src, sib, disc, track)
            except Exception as e:
                print("   !! копия «%s» не вышла: %s" % (t["title"][:40], str(e)[:120]))
                stats["copy_errors"] += 1
                continue
            album.append(new)
            ids.add(new.id)
            note_track(con, t, filled="copy", copy_of=fs(src.path))
            jdb.log_event(con, "fill", "copy", {"path": fs(src.path)},
                          {"path": fs(new.path), "release": rel["title"], "title": t["title"]}, item_id=new.id)
        # у «не скачалось» недостающее качает медленный повтор, а копии —
        # здесь: «Последний герой» висел 7 из 10, хотя все три песни лежали
        # в других альбомах (2026-11-28)
        if need and rel["status"] == "in_library":
            stats["need_tracks"] += len(need)
            stats["need_albums"] += 1
            to_get.append((rel, need))
    return to_get


def last_attempt(con, release_id):
    r = con.execute("SELECT max(created_at) FROM actions WHERE kind='download' "
                    "AND json_extract(payload, '$.release_id')=?", (release_id,)).fetchone()[0]
    return follow.parse_ts(r) if r else None


def due(con, rel_id, now):
    last = last_attempt(con, rel_id)
    return last is None or (now - last).days >= SLOW_DAYS


def kinds_of(con, release_id):
    return {(jdb.loads(t["info"], {}) or {}).get("fetch_error")
            for t in con.execute("SELECT info FROM release_tracks WHERE release_id=?", (release_id,))} - {None}


def lacking(con, lib, rel):
    """Дорожки релиза, которые решено качать и которых в фонотеке нет."""
    rows = con.execute("SELECT * FROM release_tracks WHERE release_id=? ORDER BY id", (rel["id"],)).fetchall()
    want = [t for t in rows if disco.wanted(t)] + download.orphans(con, rel, rows)
    return follow.not_arrived(lib, rel, want) if want else []


def queue(con, to_get, lib, only, stats):
    """Шаги 2 и 3 в пределах ночного бюджета."""
    paused = download.youtube_paused() or download.spotify_paused()
    now = datetime.datetime.now()
    plan = []   # (релиз, дорожек, для шага 2 — дорожки, которым поставить «качать»)
    q = ("SELECT r.*, a.name AS artist, a.deezer_name FROM releases r JOIN artists a ON a.id = r.artist_id "
         "WHERE r.status='failed'")
    for rel in con.execute(q + (" AND r.id=%d" % int(only) if only else "") + " ORDER BY r.id").fetchall():
        kinds = kinds_of(con, rel["id"])
        if not kinds & {"youtube", "downtify", "lost", "spotify"}:
            continue
        n = follow.attempts(con, rel["id"])
        if n < follow.retry_limit(kinds):
            continue   # это ещё ночные повторы follow.py
        if n >= SLOW_MAX:
            stats["gave_up"] += 1
            continue
        if not due(con, rel["id"], now):
            continue
        rest = lacking(con, lib, rel)
        if rest:
            plan.append((last_attempt(con, rel["id"]) or now, rel, len(rest), None))
    for rel, need in to_get:
        tries = [(jdb.loads(t["info"], {}) or {}).get("fill_tries", 0) for t in need]
        if max(tries) >= SLOW_MAX or not due(con, rel["id"], now):
            continue
        plan.append((last_attempt(con, rel["id"]) or datetime.datetime.min, rel, len(need), need))
    # сначала давно не пробованное, при равенстве — маленькое
    plan.sort(key=lambda p: (p[0], p[2]))
    if plan and paused:
        print("   ~ закачки на паузе (%s): медленный повтор ждёт" % paused)
        stats["waiting"] = len(plan)
        return
    budget = SLOW_TRACKS
    for _, rel, n, need in plan:
        if need and n > budget:
            # дыры большого альбома — порцией: уже решённые «качать» идут в
            # любом случае (их возьмёт загрузка), новые — сколько влезет
            have = [t for t in need if (t["decision"] or "") == "get"]
            new = [t for t in need if (t["decision"] or "") != "get"]
            part = have + new[:max(0, budget - len(have))]
            if len(part) < n:
                stats["waiting"] += 1
            need, n = part, len(part)
            if not n:
                continue
        # релиз «не скачалось» больше бюджета уходит один, иначе не ушёл бы никогда
        elif n > budget and budget < SLOW_TRACKS:
            stats["waiting"] += 1
            continue
        budget -= n
        what = "дыры альбома" if need else "медленный повтор"
        print("   ~ %s: «%s» — %d дорожек" % (what, rel["title"][:50], n))
        stats["queued_releases"] += 1
        stats["queued_tracks"] += n
        if not DRY:
            for t in need or []:
                con.execute("UPDATE release_tracks SET decision='get' WHERE id=?", (t["id"],))
                tries = (jdb.loads(t["info"], {}) or {}).get("fill_tries", 0)
                note_track(con, t, filled="download", fill_tries=tries + 1)
            jdb.enqueue(con, "download", {"release_id": rel["id"], "retry": 1})
            con.execute("UPDATE releases SET status='queued', note=NULL WHERE id=?", (rel["id"],))
        if budget <= 0:
            break


def report(con, stats):
    """Сколько реально не хватает: сверка с фонотекой, а не пометки пульта."""
    lib = disco.Library()
    gaps, rels, why = 0, 0, collections.Counter()
    worst = []
    for rel in con.execute("SELECT r.*, a.name AS artist, a.deezer_name FROM releases r "
                           "JOIN artists a ON a.id = r.artist_id "
                           "WHERE r.status IN ('failed', 'queued', 'downloading')").fetchall():
        rest = lacking(con, lib, rel)
        if not rest:
            continue
        gaps += len(rest)
        rels += 1
        worst.append((len(rest), "%s — %s" % (rel["artist"], rel["title"])))
        for t in rest:
            k = (jdb.loads(t["info"], {}) or {}).get("fetch_error")
            why[{"youtube": "YouTube", "lost": "YouTube", "downtify": "downtify", "spotify": "Spotify"}
                .get(k, "нет в Spotify или другое")] += 1
    worst.sort(reverse=True)
    print("-- альбомы: копий %d в %d альбомах%s; качать ещё %d дорожек в %d альбомах; бонусов изданий не качаю: %d%s"
          % (stats["copies"], stats["holed"], " (ошибок %d)" % stats["copy_errors"] if stats["copy_errors"] else "",
             stats["need_tracks"], stats["need_albums"], stats["bonus"],
             " (снято с очереди %d)" % stats["bonus_dropped"] if stats["bonus_dropped"] else ""))
    print("-- нет в фонотеке: %d дорожек в %d релизах (%s); в очередь сегодня: %d релизов, %d дорожек%s"
          % (gaps, rels, ", ".join("%s %d" % kv for kv in why.most_common()) or "—",
             stats["queued_releases"], stats["queued_tracks"],
             "; ждут: %d" % stats["waiting"] if stats["waiting"] else ""))
    if worst:
        print("-- больше всего нет: " + "; ".join("%s (%d)" % (w, n) for n, w in worst[:3]))


def main():
    if any(a.startswith("--") and a not in FLAGS for a in sys.argv[1:]):
        sys.exit(__doc__)
    only = arg("--release")
    con = jdb.connect()
    stats = collections.Counter()
    L = Lib()
    print("дорожек в фонотеке: %d%s" % (len(L.items), "   [СУХОЙ ПРОГОН]" if DRY else ""))
    drop_bonus(con, disco.Library(), only, stats)
    to_get = fill_albums(con, L, only, "--no-copy" not in sys.argv, stats)
    if not DRY:
        con.commit()
    if "--no-download" not in sys.argv:
        queue(con, to_get, disco.Library(), only, stats)
        if not DRY:
            con.commit()
    report(con, stats)


if __name__ == "__main__":
    main()
