#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Официальное написание исполнителей: латиница или кириллица.

В фонотеке одно имя бывает в двух алфавитах: Kino и Кино, Molchat Doma и
Молчат Дома — в тегах, в названиях папок, в пульте. postimport.py приводит
теги к кириллице всегда, но не все так пишутся: PHARAOH, t.A.T.u., kizaru
официально латиницей. Здесь у каждой такой группы спрашиваем официальное
написание: MusicBrainz (имя там — как исполнитель подписан на релизах),
потом Deezer; не нашлось нигде — остаётся правило «кириллица».

Ответы кэшируются (artist-official.json): повторный прогон в сеть не
ходит. Решение хозяина по спорному имени (--set) важнее источников.
--apply приводит к выбранному написанию теги, папки и имена в пульте и
пишет итог в artist-official-final.json — по нему postimport.py
(canonical_map) не возвращает имя обратно к «всегда кириллица». Каждый
перенос файла и правка тегов — в журнал (events), откат из пульта.

MusicBrainz через общий выход VPN часто отвечает 503 «busy» — запрос
повторяется с паузой. Запускать без sitecustomize (PYTHONPATH= ...): его
пауза хоста после 503 оборвала бы прогон на десять минут.

  artistnames.py --report
  artistnames.py --set ИМЯ [ИМЯ ...]     выбор хозяина (2026-12-01: Гуф, ППК, Молчат Дома, Нюша)
  artistnames.py --alias СТАРОЕ НОВОЕ             имя, не сводимое транслитом: Skryptonite -> Скриптонит,
                                                Agatha Christie -> Агата Кристи (2026-12-01)
  artistnames.py --apply [--dry]
"""
import collections
import json
import os
import re
import sqlite3
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import discography as disco  # noqa: E402
import env  # noqa: E402

import requests  # noqa: E402

FLAGS = {"--report", "--apply", "--dry"}
DRY = "--dry" in sys.argv
CACHE = os.path.join(env.JANITOR_DIR, "artist-official.json")
FINAL = os.path.join(env.JANITOR_DIR, "artist-official-final.json")
REPORT = os.path.join(env.JANITOR_DIR, "artist-names.txt")
MB = "https://musicbrainz.org/ws/2/artist"
MB_PROXY = os.environ.get("MB_PROXY", "http://singbox:1081")
MB_SCORE = 90
UA = {"User-Agent": "beets-janitor/1.0 (artist names)"}
CYR = re.compile("[а-яё]", re.I)
LAT = re.compile("[a-z]", re.I)
LOOSE = [d.strip("/") for d in env.LOOSE_DIRS]
# Скелет совпал, а исполнители разные — не склеивать. Цунами (группа) и
# Tsunami J. (рэпер): «tsunamij» после j->i и сжатия букв = «цунами».
DIFFERENT = {"cunami": "Цунами и Tsunami J. — разные исполнители"}


def load_cache():
    try:
        with open(CACHE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_cache(c):
    tmp = CACHE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(c, f, ensure_ascii=False, indent=1)
    os.replace(tmp, CACHE)


def mb_search(name):
    """Кандидаты MusicBrainz или None, если он так и не ответил."""
    for attempt in range(5):
        try:
            r = requests.get(MB, params={"query": 'artist:"%s" OR alias:"%s"' % (name, name), "fmt": "json", "limit": 5},
                             headers=UA, timeout=20, proxies={"https": MB_PROXY, "http": MB_PROXY})
            if r.status_code == 200:
                time.sleep(1.1)
                return r.json().get("artists") or []
        except requests.RequestException:
            pass
        time.sleep(3 * (attempt + 1))
    return None


def official_mb(skel, spellings):
    """(имя, страна, id) из MusicBrainz или None; «?» — не ответил."""
    asked = False
    for s in sorted(spellings, key=lambda x: (not CYR.search(x), x))[:2]:
        res = mb_search(s)
        if res is None:
            continue
        asked = True
        for a in res:
            if int(a.get("score") or 0) < MB_SCORE:
                continue
            names = [a.get("name")] + [x.get("name") for x in a.get("aliases") or []]
            if any(disco.skeleton(n) == skel for n in names if n):
                return [a["name"], a.get("country"), a["id"]]
    return None if asked else "?"


def official_dz(skel, spellings):
    """Имя самой популярной карточки Deezer с тем же скелетом или None."""
    best = None
    for s in sorted(spellings)[:2]:
        for a in (disco.deezer("search/artist", q=s, limit=10) or {}).get("data") or []:
            if disco.skeleton(a.get("name")) == skel and (best is None or (a.get("nb_fan") or 0) > best[1]):
                best = [a["name"], a.get("nb_fan") or 0]
    return best


def sanitize(name):
    """Имя папки, как его делает beets: «t.A.T.u.» -> «t.A.T.u_»."""
    s = re.sub(r'[\\/]', "_", name)
    s = re.sub(r'^\.', "_", s)
    s = re.sub(r'[<>:"\?\*\|]', "_", s)
    s = re.sub(r'\.$', "_", s)
    return s.strip()


def clean(n):
    """«. Тимати» — обломок от «feat. Тимати», а не написание."""
    return re.sub(r"^[\W_]+|[\W_]+$", "", str(n or "")).strip()


def same(a, b):
    """Регистр не в счёт: Navidrome «ХЛЕБ» и «Хлеб» и так считает одним."""
    return a.casefold() == b.casefold()


def collect():
    """Написания: {скелет: {имя: {"tags": дорожек, "folders": {папка}, "panel": bool}}}."""
    groups = collections.defaultdict(lambda: collections.defaultdict(lambda: {"tags": 0, "folders": set(), "panel": False}))
    con = sqlite3.connect("file:%s?mode=ro" % env.LIBRARY_DB, uri=True)
    for artist, aartist, path in con.execute("SELECT artist, albumartist, path FROM items"):
        path = path.decode("utf-8", "replace") if isinstance(path, bytes) else str(path)
        names = set(disco.artist_names(artist or "")) | set(disco.artist_names(aartist or ""))
        for n in map(clean, names):
            k = disco.skeleton(n)
            if k:
                groups[k][n]["tags"] += 1
        rel = os.path.relpath(path, env.MUSIC_DIR) if path.startswith("/") else path
        parts = rel.split("/")
        if len(parts) >= 3 and parts[0] in LOOSE:
            folder = "%s/%s" % (parts[0], parts[1])
            fname = parts[1]
        elif len(parts) >= 3:
            folder = fname = parts[0]
        else:
            continue
        for n in map(clean, disco.artist_names(fname)):
            k = disco.skeleton(n)
            if k:
                groups[k][n]["folders"].add(folder)
    con.close()
    from janitordb import connect
    jc = connect()
    for r in jc.execute("SELECT name, deezer_name FROM artists"):
        for n in (clean(r["name"]), clean(r["deezer_name"])):
            if n:
                k = disco.skeleton(n)
                if k:
                    groups[k][n]["panel"] = True
    return groups


def mixed(spellings):
    """Есть и кириллица, и чисто латинское написание."""
    return any(CYR.search(s) for s in spellings) and any(LAT.search(s) and not CYR.search(s) for s in spellings)


def set_picks(names):
    cache = load_cache()
    for n in names:
        k = disco.skeleton(n)
        cache.setdefault(k, {})["pick"] = n
        print("выбор хозяина: %s (%s)" % (n, k))
    save_cache(cache)


def set_alias(old, new):
    cache = load_cache()
    cache.setdefault("_alias", {})[old] = new
    save_cache(cache)
    print("псевдоним: %s -> %s" % (old, new))


def main():
    if len(sys.argv) > 2 and sys.argv[1] == "--set":
        return set_picks(sys.argv[2:])
    if len(sys.argv) == 4 and sys.argv[1] == "--alias":
        return set_alias(sys.argv[2], sys.argv[3])
    if any(a not in FLAGS for a in sys.argv[1:]) or not ({"--report", "--apply"} & set(sys.argv)):
        sys.exit(__doc__)
    groups = collect()
    cache = load_cache()
    todo = {k: v for k, v in groups.items() if mixed(v) and k not in DIFFERENT and not k.startswith("_")}
    print("групп с двумя алфавитами: %d" % len(todo), flush=True)
    rows = []
    for i, (k, sp) in enumerate(sorted(todo.items())):
        if k not in cache or cache[k].get("mb") == "?":
            cache[k] = {"mb": official_mb(k, list(sp)), "dz": official_dz(k, list(sp))}
            if i % 10 == 0:
                save_cache(cache)
                print("  %d/%d" % (i + 1, len(todo)), flush=True)
        c = cache[k]
        mb, dz = c.get("mb"), c.get("dz")
        cyr_best = max((s for s in sp if CYR.search(s)), key=lambda s: (sp[s]["tags"], s))
        disagree = bool(isinstance(mb, list) and dz and bool(CYR.search(mb[0])) != bool(CYR.search(dz[0])))
        pick = c.get("pick")
        if pick:
            target, src = pick, "выбор хозяина"
        elif disagree:
            # источники спорят — прежнее правило хозяина: кириллица (GUF/Гуф, 2026-11-26)
            target, src = cyr_best, "MusicBrainz «%s» и Deezer «%s» расходятся — оставляю кириллицу" % (mb[0], dz[0])
        elif isinstance(mb, list):
            target, src = mb[0], "MusicBrainz%s" % (" (%s)" % mb[1] if mb[1] else "")
        elif dz:
            target, src = dz[0], "Deezer"
        else:
            target, src = cyr_best, "не найден — правило «кириллица»"
        # регистр — как уже записано в фонотеке, если отличается только он
        # (выбор хозяина — буква в букву: «ГУФ», а не «Гуф»)
        if not pick:
            target = max((s for s in sp if same(s, target)), key=lambda s: (sp[s]["tags"], s), default=target)
        tags = sum(v["tags"] for s, v in sp.items() if s != target)
        folders = sorted({f for s, v in sp.items() for f in v["folders"] if not same(sanitize(s), sanitize(target))})
        rows.append((tags + len(folders), target, src, sp, tags, folders, mb, dz, disagree and not pick))
    save_cache(cache)
    if "--apply" in sys.argv:
        return apply(rows)

    out = []
    w = out.append
    lat = [r for r in rows if not CYR.search(r[1])]
    w("Групп с двумя алфавитами: %d. Официально латиницей: %d, кириллицей: %d." % (len(rows), len(lat), len(rows) - len(lat)))
    w("Без изменений (уже как надо): %d." % sum(1 for r in rows if not r[0]))
    w("")
    for _, target, src, sp, tags, folders, mb, dz, disagree in sorted(rows, key=lambda r: (-r[0], r[1].lower())):
        if not tags and not folders:
            continue
        w("%s   ← %s" % (target, ", ".join("%s (тегов %d%s)" % (s, v["tags"], ", в пульте" if v["panel"] else "")
                                              for s, v in sorted(sp.items(), key=lambda x: -x[1]["tags"]) if s != target)))
        w("    источник: %s%s" % (src, "; Deezer: %s" % dz[0] if dz and src.startswith("Music") and dz[0] != target else ""))
        if disagree:
            w("    !! MusicBrainz и Deezer расходятся в алфавите — проверить руками")
        if tags:
            w("    теги: %d дорожек" % tags)
        for f in folders:
            w("    папка: %s" % f)
        w("")
    with open(REPORT, "w", encoding="utf-8") as f:
        f.write("\n".join(out) + "\n")
    print("\n".join(out[:3]))
    print("отчёт: %s" % REPORT)


def rename(s, cmap):
    """Заменить в строке исполнителей имена из словаря — и после «feat.»,
    где разбор оставляет «. Немига» (postimport.rename_in там промахивается)."""
    s = str(s or "")
    for n in disco.artist_names(s):
        key = clean(n)
        new = cmap.get(key)
        if new:
            s = re.sub(r"(?<!\w)%s(?!\w)" % re.escape(key), lambda _m, v=new: v, s, count=1)
    return s


def apply(rows):
    """Теги, папки, пульт — к выбранному написанию."""
    import shutil
    from beets import util
    import janitordb as jdb
    import retry
    final = {disco.skeleton(r[1]): r[1] for r in rows}
    # только регистр не меняем: «Хлеб» и «ХЛЕБ» плеер считает одним, а
    # переносить из-за этого сотни файлов незачем
    cmap = {s: r[1] for r in rows for s in r[3] if not same(s, r[1])}
    fmap = {sanitize(s): sanitize(r[1]) for r in rows for s in r[3] if not same(sanitize(s), sanitize(r[1]))}
    # псевдонимы: имена, которые транслитом не сводятся (Skryptonite/Скриптонит)
    aliases = load_cache().get("_alias", {})
    for old, new in aliases.items():
        cmap[old], fmap[sanitize(old)], final[disco.skeleton(old)] = new, sanitize(new), new
    lib = retry.open_library()
    con = jdb.connect()
    fields = ("artist", "albumartist")
    tagged = moved = 0
    emptied = set()      # папки, откуда уехали файлы: опустевшие — удалить
    for it in lib.items():
        before = {f: it.get(f) for f in fields + ("artists", "albumartists")}
        after = {f: rename(it.get(f), cmap) for f in fields}
        for f in ("artists", "albumartists"):
            after[f] = [rename(v, cmap) for v in (it.get(f) or [])]
        changed = {f: v for f, v in after.items() if v != (list(before[f] or []) if f.endswith("s") else str(before[f] or ""))}
        if changed:
            tagged += 1
            print("   теги  %-40s -> %s" % (str(before["artist"])[:40], after["artist"]))
            if not DRY:
                for f, v in changed.items():
                    it[f] = v
                it.store()
                it.try_write()
                jdb.log_event(con, "artistnames", "artist", {f: before[f] for f in changed},
                              dict(changed, why="официальное написание исполнителя"), item_id=it.id)
        # папка: Non-Album/<исполнитель>/… или <исполнитель альбома>/<альбом>/…
        path = util.displayable_path(it.path)
        rel = os.path.relpath(path, env.MUSIC_DIR)
        parts = rel.split("/")
        if len(parts) < 3:      # файл прямо в корне или в «Non-Album/» без папки
            continue
        i = 1 if parts[0] in LOOSE else 0
        new_f = rename(parts[i], fmap)
        if new_f == parts[i]:
            continue
        dst = os.path.join(env.MUSIC_DIR, *(parts[:i] + [new_f] + parts[i + 1:]))
        if os.path.exists(dst):
            stem, ext = os.path.splitext(dst)
            n = 1
            while os.path.exists("%s.%d%s" % (stem, n, ext)):
                n += 1
            dst = "%s.%d%s" % (stem, n, ext)
        moved += 1
        print("   папка %s -> %s" % (rel, os.path.relpath(dst, env.MUSIC_DIR)))
        if DRY:
            continue
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.move(path, dst)
        emptied.add(os.path.dirname(path))
        it.path = util.bytestring_path(dst)
        it.store()
        jdb.log_event(con, "artistnames", "move", {"path": path}, {"path": dst, "why": "папка исполнителя"},
                      item_id=it.id, path=path)
    # обложки альбомов и прочее, что лежало в старых папках
    left = 0
    if not DRY:
        for a in lib.albums():
            art = util.displayable_path(a.artpath) if a.artpath else ""
            if not art or os.path.exists(art):
                continue
            items = list(a.items())
            if items:
                new_dir = os.path.dirname(util.displayable_path(items[0].path))
                cand = os.path.join(new_dir, os.path.basename(art))
                if os.path.exists(cand):
                    a.artpath = util.bytestring_path(cand)
                    a.store()
        for old_f in fmap:
            for base in [""] + LOOSE:
                d = os.path.join(env.MUSIC_DIR, base, old_f)
                if not os.path.isdir(d):
                    continue
                new_d = os.path.join(env.MUSIC_DIR, base, rename(old_f, fmap))
                for root, dirs, files in os.walk(d, topdown=False):
                    for fn in files:
                        src = os.path.join(root, fn)
                        tgt = os.path.join(new_d, os.path.relpath(src, d))
                        if not os.path.exists(tgt):
                            os.makedirs(os.path.dirname(tgt), exist_ok=True)
                            shutil.move(src, tgt)
                        else:
                            left += 1
                    try:
                        os.rmdir(root)
                    except OSError:
                        pass
        # опустевшие старые папки («Non-Album/PPK, Вера») — вверх до корня фонотеки
        stop = {env.MUSIC_DIR} | {os.path.join(env.MUSIC_DIR, b) for b in LOOSE}
        for d in sorted(emptied, key=len, reverse=True):
            while d not in stop and d.startswith(env.MUSIC_DIR + "/"):
                try:
                    os.rmdir(d)
                except OSError:
                    break
                d = os.path.dirname(d)
        # пульт: исполнитель под старым написанием -> новое, если такого ещё
        # нет; есть оба — старый вливается в новый (релизы, «следить»)
        for old, new in cmap.items():
            o = con.execute("SELECT * FROM artists WHERE name=?", (old,)).fetchone()
            n = con.execute("SELECT * FROM artists WHERE name=?", (new,)).fetchone()
            if o is None:
                continue
            if n is None:
                con.execute("UPDATE artists SET name=? WHERE id=?", (new, o["id"]))
                continue
            con.execute("UPDATE releases SET artist_id=? WHERE artist_id=? AND provider_id NOT IN "
                        "(SELECT provider_id FROM releases WHERE artist_id=?)", (n["id"], o["id"], n["id"]))
            con.execute("UPDATE artists SET follow=max(follow, ?) WHERE id=?", (o["follow"], n["id"]))
            con.execute("DELETE FROM artists WHERE id=?", (o["id"],))
            jdb.log_event(con, "artistnames", "merge_artist", {"id": o["id"], "name": old, "follow": o["follow"]},
                          {"id": n["id"], "name": new, "why": "одно имя в двух написаниях"})
            print("   пульт: «%s» влит в «%s»" % (old, new))
        tmp = FINAL + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(final, f, ensure_ascii=False, indent=1)
        os.replace(tmp, FINAL)
        con.commit()
    print("теги поправлены у %d дорожек, файлов перенесено: %d, лишних файлов в старых папках: %d%s"
          % (tagged, moved, left, "   [СУХОЙ ПРОГОН]" if DRY else ""))


if __name__ == "__main__":
    main()
