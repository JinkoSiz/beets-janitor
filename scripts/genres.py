#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Жанры фонотеки, шаг 1: жанр релиза из API и отчёт «было → стало».

Договорено с хозяином 2026-11-30 (лаборатория на 280 треках, Server/Лог):
- жанр берётся у релиза (альбома или сингла), а не у исполнителя: разные
  альбомы одного исполнителя расходятся, если они из разных миров;
- источники по порядку: Discogs (стили ставят люди, со звуком совпал на 91%,
  есть Phonk, Cloud Rap, Post-Punk), Deezer (жанр альбома, крупный, 89%),
  теги альбома на Last.fm (71%) — только когда первые два молчат;
- всё сводится к короткому списку MID (около 24 жанров), на дорожке один-два;
  крупные (Hip-Hop, Rock, Metal, Electronic) уточняются поджанрами SUBS из
  стилей Discogs, они пишутся рядом: «Metal; Thrash Metal» (2026-12-06);
- API молчит — переводим уже стоящий тег («Rap/Hip Hop» -> Hip-Hop);
- модель по звуку (effnet) — шаг 2, только для того, что API не нашёл и
  старый тег не переводится (genres_audio.py, запуск — genres-audio.sh);
  выбор из услышанного подсказывают жанры других релизов исполнителя;
- в файлы и в базу beets ничего не пишется, пока хозяин не скажет OK;
- в названиях жанров нет «/»: Navidrome режет жанр по «/», «;» и «,», и
  «Alternative/Indie» стал бы двумя жанрами — поэтому «Alternative & Indie».

--api и --report только читают: library.db — на чтение, ответы API — в кэш
JANITOR_DIR/genres-api.db (прогон можно прервать и продолжить), итог:
  JANITOR_DIR/genres-report.txt     отчёт «было → стало»
  JANITOR_DIR/genres-proposed.json  по дорожке: предложенные жанры и откуда

  genres.py --api [--limit N]   пройти API по релизам, которых нет в кэше
  genres.py --report [--quiet]  только собрать отчёт из кэша (и список для модели)
  genres.py --write [--dry]     записать genres-proposed.json в базу и в файлы;
                                до записи прежние жанры — в genres-backup-*.json
  genres.py --write --missing   то же, но только где жанра нет или он не из списка
  genres.py --undo ФАЙЛ         вернуть жанры из такой копии
  genres.py --fresh [ДНЕЙ]      новинки (добавлены за ДНЕЙ, по умолчанию 3): API,
                                отчёт, запись — шаг nightly.sh после postimport

Discogs: нужен DISCOGS_TOKEN в окружении, не чаще 60 запросов в минуту.
"""
import collections
import json
import os
import re
import sqlite3
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import requests  # noqa: E402

import discography as disco  # noqa: E402
import env  # noqa: E402

FLAGS = {"--api", "--report", "--limit", "--write", "--dry", "--undo", "--missing", "--quiet", "--fresh"}
LASTFM_KEY = "2dc3914abf35f0d9c92d97d8f8e42b43"   # ключ приложения beets (beets.plugins.LASTFM_KEY)
DG_TOKEN = os.environ.get("DISCOGS_TOKEN", "")
DG_PAUSE = 1.05       # Discogs: 60 запросов в минуту с токеном
LF_PAUSE = 0.25       # Last.fm: не чаще 5 в секунду
LF_MIN = 10           # тег альбома слабее (из 100) — шум
CACHE = os.path.join(env.JANITOR_DIR, "genres-api.db")
REPORT = os.path.join(env.JANITOR_DIR, "genres-report.txt")
PROPOSED = os.path.join(env.JANITOR_DIR, "genres-proposed.json")
AUDIO = os.path.join(env.JANITOR_DIR, "genres-audio.json")            # что услышала модель
AUDIO_TODO = os.path.join(env.JANITOR_DIR, "genres-audio-todo.json")  # что ей слушать
AUTO_BACKUP = os.path.join(env.JANITOR_DIR, "genres-backup-auto.jsonl")
PRIOR_MIN = 0.15      # жанр исполнителя в подсказку модели — от этой доли его дорожек
VA = {"various artists", "various", "va", "сборник", "разные исполнители", "v a"}
UA = {"User-Agent": "beets-janitor/1.0 +https://github.com/JinkoSiz/beets-janitor"}

# Список жанров, которые увидит Navidrome (из лаборатории; правится по отчёту)
MID = ["Hip-Hop", "Cloud Rap", "Trap", "Phonk", "Horrorcore", "Drill", "Electronic", "House", "Techno",
       "Drum & Bass", "Dubstep", "Synthwave", "Rock", "Alternative & Indie", "Punk", "Post-Punk", "Metal", "Pop",
       "R&B", "Reggae", "Jazz & Blues", "Chanson & Folk", "Classical", "Soundtrack"]
GENERIC = {"Hip-Hop", "Electronic", "Rock", "Pop"}   # общие: уточнённый стиль идёт первым
# семья жанра: из одной семьи берём уточнённый, второй жанр — из другой семьи
FAMILY = {"Cloud Rap": "Hip-Hop", "Trap": "Hip-Hop", "Phonk": "Hip-Hop", "Horrorcore": "Hip-Hop", "Drill": "Hip-Hop",
          "House": "Electronic", "Techno": "Electronic", "Drum & Bass": "Electronic", "Dubstep": "Electronic",
          "Synthwave": "Electronic", "Alternative & Indie": "Rock", "Punk": "Rock", "Post-Punk": "Rock",
          "Metal": "Rock"}

# Поджанры (договорено 2026-12-06): пишутся рядом с жанром, «Metal; Thrash Metal» —
# в Navidrome «Metal» остаётся целиком, «Thrash Metal» — его часть. Только из стилей
# Discogs: Deezer и старые теги поджанров не знают.
SUBS = ["Pop Rap", "Conscious", "Gangsta", "Boom Bap", "Grime", "Emo Rap", "Vaporwave",
        "Hard Rock", "Classic Rock", "Pop Rock", "New Wave", "Art & Prog Rock",
        "Thrash Metal", "Power Metal", "Heavy Metal", "Synth-pop", "Eurodance", "Electro", "Trance"]
# стиль Discogs -> (наш жанр, поджанр)
STYLE_SUB = {
    "pop rap": ("Hip-Hop", "Pop Rap"), "conscious": ("Hip-Hop", "Conscious"), "thug rap": ("Hip-Hop", "Gangsta"),
    "gangsta": ("Hip-Hop", "Gangsta"), "boom bap": ("Hip-Hop", "Boom Bap"), "jazzy hip-hop": ("Hip-Hop", "Boom Bap"),
    "grime": ("Hip-Hop", "Grime"), "hard rock": ("Rock", "Hard Rock"), "classic rock": ("Rock", "Classic Rock"),
    "arena rock": ("Rock", "Classic Rock"), "glam": ("Rock", "Classic Rock"), "pop rock": ("Rock", "Pop Rock"),
    "new wave": ("Rock", "New Wave"), "art rock": ("Rock", "Art & Prog Rock"), "prog rock": ("Rock", "Art & Prog Rock"),
    "symphonic rock": ("Rock", "Art & Prog Rock"), "thrash": ("Metal", "Thrash Metal"),
    "speed metal": ("Metal", "Thrash Metal"), "power metal": ("Metal", "Power Metal"),
    "heavy metal": ("Metal", "Heavy Metal"), "synth-pop": ("Electronic", "Synth-pop"),
    "euro house": ("House", "Eurodance"), "eurodance": ("Electronic", "Eurodance"), "dance-pop": ("Pop", "Eurodance"),
    "electro": ("Electronic", "Electro"), "trance": ("Electronic", "Trance"),
    "progressive trance": ("Electronic", "Trance"), "psy-trance": ("Electronic", "Trance"),
}
HIPHOP_WORDS = {"hip", "hop", "rap", "trap", "grime"}
VOCAB = set(MID) | set(SUBS)      # всё, что мы пишем в теги
SUB_MID = {sub: mid for mid, sub in STYLE_SUB.values()}   # поджанр без жанра: Boom Bap -> Hip-Hop

# стиль Discogs (и тег Last.fm) -> наш жанр
STYLE_MID = {
    "cloud rap": "Cloud Rap", "emo rap": "Cloud Rap", "trap": "Trap", "phonk": "Phonk", "drift phonk": "Phonk",
    "horrorcore": "Horrorcore", "drill": "Drill", "uk drill": "Drill",
    "house": "House", "deep house": "House", "tech house": "House", "euro house": "House",
    "progressive house": "House", "acid house": "House", "electro house": "House", "hip-house": "House",
    "techno": "Techno", "minimal techno": "Techno", "hard techno": "Techno", "tech trance": "Techno",
    "drum n bass": "Drum & Bass", "drum and bass": "Drum & Bass", "jungle": "Drum & Bass", "halftime": "Drum & Bass",
    "dubstep": "Dubstep", "bass music": "Dubstep", "synthwave": "Synthwave",
    "post-punk": "Post-Punk", "coldwave": "Post-Punk", "darkwave": "Post-Punk",
    "goth rock": "Post-Punk", "indie rock": "Alternative & Indie", "alternative rock": "Alternative & Indie",
    "indie pop": "Alternative & Indie", "lo-fi": "Alternative & Indie", "shoegaze": "Alternative & Indie",
    "dream pop": "Alternative & Indie", "chanson": "Chanson & Folk", "folk": "Chanson & Folk",
    # теги Last.fm
    "hip-hop": "Hip-Hop", "hip hop": "Hip-Hop", "rap": "Hip-Hop", "russian rap": "Hip-Hop", "rusrap": "Hip-Hop",
    "русский рэп": "Hip-Hop", "electronic": "Electronic", "electronica": "Electronic", "rock": "Rock",
    "russian rock": "Rock", "русский рок": "Rock", "metal": "Metal", "heavy metal": "Metal", "punk": "Punk",
    "punk rock": "Punk", "pop": "Pop", "russian pop": "Pop", "rnb": "R&B", "r&b": "R&B", "soul": "R&B",
    "reggae": "Reggae", "jazz": "Jazz & Blues", "blues": "Jazz & Blues", "classical": "Classical",
    "soundtrack": "Soundtrack", "indie": "Alternative & Indie", "alternative": "Alternative & Indie",
    "шансон": "Chanson & Folk", "russian chanson": "Chanson & Folk",
    # стили Discogs, не легшие в список в первом отчёте (2026-12-06)
    "hardcore hip-hop": "Hip-Hop", "ragga hiphop": "Hip-Hop", "g-funk": "Hip-Hop", "instrumental": None,
    "ambient": "Electronic", "downtempo": "Electronic", "breakbeat": "Electronic", "idm": "Electronic",
    "ebm": "Electronic", "uk garage": "Electronic", "europop": "Pop", "ballad": "Pop", "grunge": "Alternative & Indie",
    "rnb/swing": "R&B", "contemporary r&b": "R&B",
}
METAL = ("metal", "thrash", "doom", "grindcore", "sludge", "deathcore", "speed", "power", "stoner", "djent")
PUNK = ("punk", "hardcore", "oi", "emo", "crust", "ska")
PARENT = {"Hip Hop": "Hip-Hop", "Electronic": "Electronic", "Rock": "Rock", "Pop": "Pop", "Latin": "Pop",
          "Funk / Soul": "R&B", "Jazz": "Jazz & Blues", "Blues": "Jazz & Blues", "Reggae": "Reggae",
          "Folk, World, & Country": "Chanson & Folk", "Classical": "Classical", "Stage & Screen": "Soundtrack"}
# редкие старые теги, оставшиеся после записи 2026-12-08; мусор вроде «Другое»,
# «Comedy», «Christian» не переводится — такие дорожки слушает модель
TAG_MID = {"games": "Soundtrack", "original score": "Soundtrack", "score": "Soundtrack",
           "video game music": "Soundtrack", "alt. rock": "Alternative & Indie", "alt rock": "Alternative & Indie",
           "indie folk": "Alternative & Indie", "midwest emo": "Punk", "industrial metal": "Metal",
           "neo-soul": "R&B", "funk": "R&B", "baile funk": "Phonk", "country": "Chanson & Folk",
           "singer": "Chanson & Folk", "songwriter": "Chanson & Folk", "latin": "Pop", "worldwide": "Pop",
           "psychedelic": "Rock"}
DEEZER = {"rap/hip hop": "Hip-Hop", "rap": "Hip-Hop", "hip hop": "Hip-Hop", "electro": "Electronic",
          "dance": "Electronic", "techno/house": "Electronic", "dubstep": "Dubstep", "alternative": "Alternative & Indie",
          "rock": "Rock", "metal": "Metal", "pop": "Pop", "r&b": "R&B", "soul & funk": "R&B", "reggae": "Reggae",
          "jazz": "Jazz & Blues", "blues": "Jazz & Blues", "folk": "Chanson & Folk", "chanson": "Chanson & Folk",
          "films/games": "Soundtrack", "classical": "Classical", "latin music": "Pop", "indie pop": "Alternative & Indie",
          "indie rock": "Alternative & Indie"}
# тег целиком -> наш жанр: таблицы выше и сами наши жанры
TAG_KNOWN = {k: v for t in (STYLE_MID, DEEZER, TAG_MID) for k, v in t.items() if v}
TAG_KNOWN.update({g.casefold(): g for g in MID})


def style_mid(genre, style, rap=False):
    """Стиль Discogs -> (наш жанр, поджанр); rap — у релиза есть Hip Hop."""
    s = (style or "").lower()
    if s == "emo":                                # BONES и т. п. — эмо-рэп, у рок-групп — панк
        return ("Cloud Rap", "Emo Rap") if rap else ("Punk", None)
    if s == "vaporwave":
        return (None, "Vaporwave") if rap else ("Synthwave", "Vaporwave")
    if s in STYLE_SUB:
        return STYLE_SUB[s]
    if s in STYLE_MID:
        return STYLE_MID[s], None
    words = set(re.findall(r"[a-z]+", s))
    if words & HIPHOP_WORDS:                      # «Hardcore Hip-Hop» — не панк
        return "Hip-Hop", None
    if genre == "Rock" and words & set(METAL) or "metal" in words:
        return "Metal", None
    if genre == "Rock" and words & set(PUNK):     # словами: «Noise» — не «oi»
        return "Punk", None
    return None, None


def pick(mids, parents=()):
    """Два жанра без повторов. Семья (хип-хоп, электроника, рок), за которую
    больше стилей, идёт первой; из семьи — уточнённый жанр, а не общий. Второй —
    из другой семьи, если за неё есть хоть один стиль, иначе ещё один жанр той же
    семьи (Trap / Cloud Rap). parents — общие жанры Discogs: весят вдвое меньше
    стиля, чтобы «Rock» в шапке релиза BONES не делал его роком."""
    seq = [(m, 1.0) for m in mids if m] + [(m, 0.5) for m in parents if m]
    if not seq:
        return []
    order = [m for m, _ in seq]
    cnt, fam, styled = collections.Counter(), collections.Counter(), set()
    for m, wt in seq:
        f = FAMILY.get(m, m)
        cnt[m] += wt
        fam[f] += wt
        if wt == 1.0:
            styled.add(f)
    first = {}
    for i, m in enumerate(order):
        first.setdefault(FAMILY.get(m, m), i)
    fams = sorted(fam, key=lambda f: (-fam[f], first[f]))

    def members(f):
        return sorted({m for m in order if FAMILY.get(m, m) == f},
                      key=lambda m: (m in GENERIC, -cnt[m], order.index(m)))
    out = [members(fams[0])[0]]
    own = members(fams[0])[1:]
    styled_other = [f for f in fams[1:] if f in styled]
    if styled_other:                              # другая семья со своим стилем
        out.append(members(styled_other[0])[0])
    elif own:                                     # ещё жанр той же семьи
        out.append(own[0])
    elif len(fams) > 1:                           # только общий жанр Discogs
        out.append(members(fams[1])[0])
    return out


def from_discogs(d):
    """(жанры, поджанры) релиза по стилям и жанрам Discogs."""
    genres, styles = d.get("genre") or [], d.get("style") or []
    rap = "Hip Hop" in genres
    pairs = [style_mid(g, s, rap) for s in styles for g in (genres or [""])]
    # стиль считаем один раз, даже если жанров у релиза несколько
    seen, mids = set(), []
    for s, (m, _) in zip([s for s in styles for _ in (genres or [""])], pairs):
        if m and (s, m) not in seen:
            seen.add((s, m))
            mids.append(m)
    main = pick(mids, [PARENT.get(g) for g in genres])
    fams = {FAMILY.get(m, m) for m in main}
    subs = []
    for m, sub in pairs:                          # поджанр — только к выбранной семье
        if sub and sub not in subs and (m is None or FAMILY.get(m, m) in fams):
            subs.append(sub)
    if "Heavy Metal" in subs and len(subs) > 1 and any(x in subs for x in ("Thrash Metal", "Power Metal")):
        subs.remove("Heavy Metal")                # Heavy Metal — только когда точнее нечего
    return main, subs[:2]


def from_deezer(names):
    return pick([DEEZER.get(n.casefold()) for n in names])


def from_lastfm(tags):
    return pick([STYLE_MID.get(n.casefold()) for n, w in tags if w >= LF_MIN])


def _tag_known(p):
    return TAG_KNOWN.get(p.strip().casefold())


def _tag_guess(p):
    w = set(re.findall(r"[a-zа-яё]+", p.casefold()))
    return ("Hip-Hop" if w & {"rap", "hip", "hop", "rusrap", "рэп", "хип"} else
            "Metal" if "metal" in w else "Punk" if "punk" in w else "Rock" if w & {"rock", "рок"} else
            "Electronic" if w & {"electro", "electronic", "dance", "edm"} else "Pop" if "pop" in w else None)


def from_tags(old):
    """Нет ответа API: переводим уже стоящий тег («Rap/Hip Hop» -> Hip-Hop).
    old — строка из базы beets: значения через «\\␀» (как и «;» и «,» — разные
    жанры). Часть ищется в таблицах целиком («Rap/Hip Hop», «R&B»), и только
    незнакомая делится по «/», а затем по «&» («Electro & Dance»)."""
    mids = []
    for part in split_old(old):
        for p in ([part] if _tag_known(part) else re.split(r"\s*/\s*", part)):
            if not p.strip() or p.strip().casefold() == "horror punk":   # «Horrorcore / Horror Punk» — рэп
                continue
            m = _tag_known(p)
            if m:
                mids.append(m)
                continue
            bits = [_tag_known(b) for b in re.split(r"\s*&\s*", p)]
            mids += [b for b in bits if b] or [_tag_guess(p)]
    return pick(mids)


def tag_genres(old):
    """(жанры, поджанры) из стоящего тега: уже наш список — как есть (это мы
    записали раньше или хозяин руками), иначе перевод from_tags."""
    parts = split_old(old)
    if parts and all(g in VOCAB for g in parts):
        main = [g for g in parts if g in MID]
        sub = [g for g in parts if g in SUBS]
        return (main or pick([SUB_MID.get(g) for g in sub])), sub
    return from_tags(old), []


def audio_scores(top):
    """Стили, услышанные моделью ([«Hip Hop---Cloud Rap», 0.4], …) -> {наш жанр:
    оценка}; перевод тот же, что для стилей Discogs."""
    rap = any(l.startswith("Hip Hop---") for l, _ in top[:3])
    sc = collections.defaultdict(float)
    for label, a in top:
        parent, _, style = label.partition("---")
        m = style_mid(parent, style, rap or parent == "Hip Hop")[0] or PARENT.get(parent)
        if m:
            sc[m] = max(sc[m], a)
    return sc


def from_audio(sc, prior):
    """Жанры дорожки по звуку. prior — Counter жанров других релизов того же
    исполнителя: если они есть, выбираем среди них (модель промахивается в
    тонких жанрах примерно через раз, а исполнитель редко меняет мир), звук лишь
    решает, какой из его жанров ближе. Нет подсказки — только звук."""
    if not sc:
        return [], None
    top = max(sc.values())
    tot = sum(prior.values()) if prior else 0
    cand = {g: k / tot for g, k in prior.items() if k / tot >= PRIOR_MIN} if tot else {}
    if cand:
        comb = {g: share + sc.get(g, 0) / top for g, share in cand.items()}
        return pick(sorted(comb, key=lambda g: -comb[g])[:2]), "звук+исполнитель"
    return pick([g for g in sorted(sc, key=lambda g: -sc[g]) if sc[g] >= 0.5 * top][:3]), "звук"


# ---------------------------------------------------------------- кэш
def cache_db():
    con = sqlite3.connect(CACHE, timeout=30, isolation_level=None)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("CREATE TABLE IF NOT EXISTS api (src TEXT, key TEXT, value TEXT, at REAL, PRIMARY KEY (src, key))")
    return con


def cached(con, src, key, fn):
    row = con.execute("SELECT value FROM api WHERE src=? AND key=?", (src, key)).fetchone()
    if row is not None:
        return json.loads(row[0])
    v = fn()
    if v is not None:   # None — сбой сети: не кэшируем, спросим в следующий раз
        con.execute("INSERT OR REPLACE INTO api VALUES (?,?,?,?)", (src, key, json.dumps(v, ensure_ascii=False),
                                                                     time.time()))
    return v


# ---------------------------------------------------------------- источники
_s = requests.Session()
_last = {"dg": 0.0, "lf": 0.0}
# Last.fm с 2026-12 отвечает из РФ 403 «Access Denied», через прокси виснет.
# Отказ или 3 сбоя подряд — выключаем его до конца прохода, а не ждём минуту на релиз.
_dead = set()
_fails = {"dg": 0, "lf": 0}
CAN_DIE = {"lf"}


def _kill(pace_key, why):
    if pace_key in CAN_DIE and pace_key not in _dead:
        _dead.add(pace_key)
        print("%s выключен до конца прохода: %s" % (pace_key, why), flush=True)


def _get(url, params, pace_key, pace, tries=4):
    if pace_key in _dead:
        return None
    for i in range(tries):
        wait = _last[pace_key] + pace - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        _last[pace_key] = time.monotonic()
        try:
            r = _s.get(url, params=params, timeout=(5, 20), headers=UA)
        except Exception:
            if pace_key in CAN_DIE and i >= 1:
                break             # второй таймаут подряд — дальше не ждём
            time.sleep(3 * (i + 1))
            continue
        if r.status_code == 200:
            _fails[pace_key] = 0
            try:
                return r.json()
            except Exception:
                return None
        if r.status_code == 429:
            time.sleep(60)            # Discogs: окно минутное
            continue
        if r.status_code in (400, 404):
            _fails[pace_key] = 0
            return {}
        if r.status_code in (401, 403) and pace_key in CAN_DIE:
            _kill(pace_key, "HTTP %d" % r.status_code)
            return None
        time.sleep(3 * (i + 1))
    _fails[pace_key] += 1
    if _fails[pace_key] >= 3:
        _kill(pace_key, "3 сбоя подряд")
    return None


def same_artist(ours, theirs):
    """Тот же исполнитель в ответе Discogs («Кровосток - Река» / «Krovostok»)? Защита от тёзок."""
    a = disco.skeleton(ours)
    for name in re.split(r"\s*(?:,|&|\+|/| feat\.? | ft\.? | x )\s*", theirs or "", flags=re.I):
        b = disco.skeleton(re.sub(r"\s*\(\d+\)$", "", name))   # «Face (12)» — номер тёзки в Discogs
        if a and b and (a == b or (len(a) >= 5 and (a in b or b in a))):
            return True
    return False


def discogs(con, artist, release):
    """Жанры и стили релиза: мастер, релиз, затем свободный поиск (синглы, расхождения названий)."""
    def f():
        tries = [{"artist": artist, "release_title": release, "type": "master"},
                 {"artist": artist, "release_title": release, "type": "release"},
                 {"q": "%s %s" % (artist, release), "type": "release"}]
        for p in tries:
            p.update(per_page=5, token=DG_TOKEN)
            js = _get("https://api.discogs.com/database/search", p, "dg", DG_PAUSE)
            if js is None:
                return None
            for res in js.get("results") or []:
                who, _, title = str(res.get("title") or "").partition(" - ")
                if not same_artist(artist, who):
                    continue
                a, b = disco.skeleton(release), disco.skeleton(title)
                if "q" in p and a[:12] not in b:
                    continue       # свободный поиск — только с похожим названием
                if a and b and a[:6] not in b and b[:6] not in a:
                    continue       # и в обычном названия хоть началом сходятся
                return {"genre": res.get("genre") or [], "style": res.get("style") or [],
                        "title": res.get("title"), "id": res.get("id"), "type": res.get("type"),
                        "how": "q" if "q" in p else p["type"]}
        return {}
    return cached(con, "discogs", "%s|%s" % (artist, release), f)


def deezer(con, artist, release):
    def f():
        js = disco.deezer("search/album", q='artist:"%s" album:"%s"' % (artist, release), limit=5)
        if js is None:
            return None
        for a in js.get("data") or []:
            if same_artist(artist, (a.get("artist") or {}).get("name")):
                full = disco.deezer("album/%s" % a["id"]) or {}
                return [g["name"] for g in ((full.get("genres") or {}).get("data") or [])]
        return []
    return cached(con, "deezer", "%s|%s" % (artist, release), f)


def lastfm(con, artist, release):
    def f():
        js = _get("https://ws.audioscrobbler.com/2.0/", {"method": "album.gettoptags", "artist": artist,
                  "album": release, "autocorrect": 1, "api_key": LASTFM_KEY, "format": "json"}, "lf", LF_PAUSE)
        if js is None:
            return None
        t = ((js or {}).get("toptags") or {}).get("tag") or []
        t = [t] if isinstance(t, dict) else t
        return [(x["name"], int(x.get("count") or 0)) for x in t][:10]
    return cached(con, "lastfm", "%s|%s" % (artist, release), f)


# ---------------------------------------------------------------- фонотека
def lead(albumartist, artist):
    """Чей релиз: исполнитель альбома, у сборника — дорожки; без фитов."""
    n = albumartist if albumartist and disco.norm_name(albumartist) not in VA else artist
    return disco.primary_artist(n) or n or ""


def releases():
    """{(исполнитель, релиз): [дорожки]} — альбомы beets и одиночные дорожки."""
    con = sqlite3.connect("file:%s?mode=ro" % env.LIBRARY_DB, uri=True, timeout=30)
    con.row_factory = sqlite3.Row
    out = collections.defaultdict(list)
    for r in con.execute("SELECT i.id, i.artist, i.albumartist, i.title, i.album, i.genres, i.album_id, "
                         "i.path, i.added, a.albumartist AS a_artist, a.album AS a_album FROM items i "
                         "LEFT JOIN albums a ON a.id = i.album_id"):
        va = False
        if r["album_id"] is not None:
            who, rel = lead(r["a_artist"] or r["albumartist"], r["artist"]), r["a_album"] or r["album"]
            va = disco.norm_name(r["a_artist"] or r["albumartist"] or "") in VA
        else:
            who, rel = lead(r["albumartist"], r["artist"]), r["album"] or r["title"]
        # хвост версии мешает поиску: «Альбом (Deluxe Edition)», «Трек - Remix»
        rel = re.sub(r"\s*[\(\[][^\)\]]*(?:edition|deluxe|remaster|version|издание)[^\)\]]*[\)\]]", "",
                     str(rel or ""), flags=re.I).strip()
        p = r["path"].decode("utf-8", "surrogateescape") if isinstance(r["path"], bytes) else str(r["path"] or "")
        out[(str(who).strip(), rel)].append({"id": r["id"], "artist": r["artist"], "title": r["title"],
                                             "genres": r["genres"] or "", "added": r["added"] or 0, "va": va,
                                             "path": p if os.path.isabs(p) else os.path.join(env.MUSIC_DIR, p)})
    con.close()
    return out


def lookup(con, artist, release, net=True):
    """(жанры, поджанры, источник, сырое) по релизу; net=False — только из кэша."""
    def get(fn, src):
        if net:
            return fn(con, artist, release)
        row = con.execute("SELECT value FROM api WHERE src=? AND key=?", (src, "%s|%s" % (artist, release))).fetchone()
        return json.loads(row[0]) if row else None
    if not artist or not release:
        return [], [], None, None
    dg = get(discogs, "discogs")
    if dg:
        main, subs = from_discogs(dg)
        if main:
            return main, subs, "discogs", (dg.get("style") or dg.get("genre"))
    dz = get(deezer, "deezer")
    if dz and from_deezer(dz):
        return from_deezer(dz), [], "deezer", dz
    lf = get(lastfm, "lastfm")
    if lf and from_lastfm(lf):
        return from_lastfm(lf), [], "lastfm", [n for n, w in lf if w >= LF_MIN][:5]
    return [], [], None, None


def api_pass(limit=None):
    if not DG_TOKEN:
        sys.exit("нет DISCOGS_TOKEN")
    con = cache_db()
    rels = releases()
    keys = sorted(rels, key=lambda k: -len(rels[k]))     # сначала большие релизы
    todo = [k for k in keys if con.execute("SELECT 1 FROM api WHERE src='discogs' AND key=?",
                                           ("%s|%s" % k,)).fetchone() is None]
    print("релизов %d, дорожек %d; без ответа Discogs в кэше: %d" % (len(rels), sum(map(len, rels.values())),
                                                                    len(todo)), flush=True)
    t0, found = time.time(), collections.Counter()
    for n, (artist, release) in enumerate(todo[:limit] if limit else todo, 1):
        _, _, src, _ = lookup(con, artist, release)
        found[src or "—"] += 1
        if n % 50 == 0:
            el = time.time() - t0
            print("%s %d/%d, %.1f с на релиз, осталось ~%d мин; %s" % (
                time.strftime("%H:%M"), n, len(todo), el / n, el / n * (len(todo) - n) / 60,
                dict(found)), flush=True)
    print("готово за %d мин: %s" % ((time.time() - t0) / 60, dict(found)), flush=True)


# ---------------------------------------------------------------- отчёт
def split_old(v):
    return [p.strip() for p in re.split(r"\s*(?:\\␀|\x00|;|,)\s*", str(v or "")) if p.strip()]


def report(quiet=False):
    con = cache_db()
    rels = releases()
    prop, out = {}, []
    w = out.append
    by_src, by_genre, by_sub, change, unmapped = collections.Counter(), collections.Counter(), collections.Counter(), \
        collections.Counter(), collections.Counter()
    sub_who = collections.defaultdict(collections.Counter)
    artists = collections.defaultdict(lambda: {"n": 0, "old": collections.Counter(), "new": collections.Counter()})
    total = 0
    rows, prior = [], collections.defaultdict(collections.Counter)
    for (artist, release), items in rels.items():
        main, subs, src, raw = lookup(con, artist, release, net=False)
        dg = con.execute("SELECT value FROM api WHERE src='discogs' AND key=?", ("%s|%s" % (artist, release),)
                         ).fetchone()
        if dg:
            d = json.loads(dg[0])
            rap = "Hip Hop" in (d.get("genre") or [])
            for s in (d.get("style") or []):
                if style_mid((d.get("genre") or [""])[0], s, rap) == (None, None):
                    unmapped[s] += len(items)
        for it in items:
            m, sb, sr, rw = main, subs, src, raw
            # API молчит — стоящий тег (наш список — как есть). Кроме сборников:
            # у них в базе один жанр на весь альбом, и «Get Low» в саундтреке NFS
            # был «Electronic» — такие дорожки слушает модель (2026-12-08)
            if not m and not it["va"]:
                m, sb = tag_genres(it["genres"])
                sr, rw = ("тег" if m else None), None
            for g in m:
                prior[artist][g] += 1
            rows.append((artist, it, m, sb, sr, rw))
    # ни API, ни тег: что услышала модель (шаг 2), с подсказкой от исполнителя
    audio = json.load(open(AUDIO, encoding="utf-8")) if os.path.exists(AUDIO) else {}
    todo = []
    for i, (artist, it, m, sb, sr, rw) in enumerate(rows):
        if m:
            continue
        a = audio.get(str(it["id"]))
        if a is None:
            todo.append({"id": it["id"], "path": it["path"]})
        elif a.get("top"):
            m, sr = from_audio(audio_scores(a["top"]), prior.get(artist))
            if m:
                rows[i] = (artist, it, m, [], sr, [x[0] for x in a["top"][:3]])
    json.dump(todo, open(AUDIO_TODO, "w", encoding="utf-8"), ensure_ascii=False)
    for artist, it, m, sb, sr, rw in rows:
        total += 1
        new = m + sb
        by_src[sr or "нет данных"] += 1
        old = split_old(it["genres"])
        for g in m:
            by_genre[g] += 1
        for g in sb:
            by_sub[g] += 1
            sub_who[g][artist] += 1
        label = " / ".join(m) + (" + " + ", ".join(sb) if sb else "")
        change[(" / ".join(old[:2]) or "—", label or "нет данных → модель")] += 1
        a = artists[artist]
        a["n"] += 1
        a["old"][" / ".join(old[:2]) or "—"] += 1
        a["new"][label or "?"] += 1
        if new:
            prop[it["id"]] = {"genres": new, "main": m, "sub": sb, "src": sr, "raw": rw}
    json.dump(prop, open(PROPOSED, "w", encoding="utf-8"), ensure_ascii=False)
    asked = con.execute("SELECT count(*) FROM api WHERE src='discogs'").fetchone()[0]

    w("Жанры: отчёт %s (API, перевод старого тега, звук). Записывает только --write." % time.strftime("%Y-%m-%d %H:%M"))
    w("Релизов %d (спрошено в Discogs: %d), дорожек %d; модели ещё слушать: %d." % (len(rels), asked, total, len(todo)))
    w("")
    w("== Откуда жанр (дорожек)")
    for s, k in by_src.most_common():
        w("  %-14s %6d  %3d%%" % (s, k, 100 * k // max(1, total)))
    w("")
    w("== Сколько дорожек получит жанр (жанр может стоять вторым)")
    for g in MID:
        w("  %-18s %6d" % (g, by_genre[g]))
    w("")
    w("== Поджанры: пишутся рядом с жанром (дорожек; кто больше всех)")
    for g in SUBS:
        w("  %-14s %6d  %s" % (g, by_sub[g], ", ".join("%s %d" % kv for kv in sub_who[g].most_common(4))))
    w("")
    w("== Было → стало: самые частые переходы (дорожек; «+» — поджанры)")
    for (a, b), k in change.most_common(60):
        w("  %5d  %-34s → %s" % (k, a[:34], b))
    w("")
    w("== Исполнители (60 самых больших): было → стало")
    for name, a in sorted(artists.items(), key=lambda x: -x[1]["n"])[:60]:
        w("  %-24s %4d  было: %-40s стало: %s" % (
            name[:24], a["n"], ", ".join("%s×%d" % kv for kv in a["old"].most_common(2))[:40],
            ", ".join("%s×%d" % kv for kv in a["new"].most_common(3))))
    w("")
    w("== Стили Discogs, которые не легли в список (дорожек) — кандидаты в синонимы или новые жанры")
    for s, k in unmapped.most_common(40):
        w("  %5d  %s" % (k, s))
    open(REPORT, "w", encoding="utf-8").write("\n".join(out) + "\n")
    if not quiet:
        print("\n".join(out[:45]))

# ---------------------------------------------------------------- запись
def _set_genres(lib, plan, why):
    """plan: {id: список жанров}. База и файл вместе: файл не записался —
    базу не трогаем, чтобы они не разошлись. Альбому — самый частый набор
    его дорожек (inherit=False: дорожки уже записаны поштучно)."""
    import janitordb as jdb
    done, fails, albums = 0, [], collections.defaultdict(collections.Counter)
    t0 = time.time()
    for n, (iid, new) in enumerate(plan.items(), 1):
        it = lib.get_item(int(iid))
        if it is None:
            continue
        it.genres = list(new)
        if it.try_write():
            it.store()
            done += 1
            if it.album_id:
                albums[it.album_id][tuple(new)] += 1
        else:
            fails.append(util_path(it))
        if n % 500 == 0:
            el = time.time() - t0
            print("%s %d/%d, осталось ~%d мин" % (time.strftime("%H:%M"), n, len(plan),
                                                  el / n * (len(plan) - n) / 60), flush=True)
    for aid, c in albums.items():
        a = lib.get_album(aid)
        if a is not None:
            a.genres = list(c.most_common(1)[0][0])
            a.store(inherit=False)
    con = jdb.connect()
    jdb.log_event(con, "genres", "genres", None, {"items": done, "albums": len(albums), "fails": len(fails),
                                                    "why": why})
    con.commit()
    con.close()
    return done, fails


def util_path(it):
    from beets import util
    return util.displayable_path(it.path)


def write(dry, missing=False, since=None):
    """missing — только дорожки без жанра или с жанром не из списка (жанр,
    который хозяин поставил руками из списка, не перетирается); since — только
    добавленные позже этого времени (новинки)."""
    import retry
    prop = json.load(open(PROPOSED, encoding="utf-8"))
    lib = retry.open_library()
    plan, backup, same, gone = {}, {}, 0, 0
    kinds = collections.Counter()
    for iid, p in prop.items():
        it = lib.get_item(int(iid))
        if it is None:
            gone += 1
            continue
        old = list(it.get("genres") or [])
        if old == p["genres"]:
            same += 1
            continue
        if since and (it.added or 0) < since:
            continue
        if missing and old and all(g in VOCAB for g in old):
            continue
        plan[iid] = p["genres"]
        backup[iid] = {"genres": old, "path": util_path(it)}
        kinds["был пустой" if not old else "был другой"] += 1
    auto = bool(missing or since)
    if plan or not auto:
        print("в предложении %d дорожек: менять %d (%s), уже так %d, удалены из базы %d" % (
            len(prop), len(plan), ", ".join("%s %d" % kv for kv in kinds.items()), same, gone), flush=True)
    if dry or not plan:
        return
    if auto:      # ночные и ежедневные записи — одной строкой в общий файл
        bk = AUTO_BACKUP
        with open(bk, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"at": time.strftime("%F %T"), "items": backup}, ensure_ascii=False) + "\n")
        why = "жанры %s; прежние — строкой в %s" % ("новинок" if since else "дорожек без жанра",
                                                   os.path.basename(bk))
    else:
        bk = os.path.join(env.JANITOR_DIR, "genres-backup-%s.json" % time.strftime("%Y%m%d-%H%M"))
        json.dump(backup, open(bk, "w", encoding="utf-8"), ensure_ascii=False)
        why = "жанры из genres-proposed.json; откат: genres.py --undo %s" % os.path.basename(bk)
    print("прежние жанры: %s" % bk, flush=True)
    done, fails = _set_genres(lib, plan, why)
    print("записано %d, файл не записался %d" % (done, len(fails)), flush=True)
    for f in fails[:20]:
        print("   не записан: %s" % f)


def fresh(days):
    """Новинки: спросить API про их релизы, пересобрать предложение, записать
    только им. Без токена Discogs — что есть в кэше, Deezer и перевод тега."""
    since = time.time() - days * 86400
    rels = releases()
    keys = [k for k, items in rels.items() if any(it["added"] >= since for it in items)]
    if keys and DG_TOKEN:
        con = cache_db()
        for artist, release in keys:
            lookup(con, artist, release)
    elif keys:
        print("нет DISCOGS_TOKEN: новинки только по кэшу и тегам", flush=True)
    report(quiet=True)
    write(False, since=since)


def undo(path):
    import retry
    path = path if os.path.isabs(path) else os.path.join(env.JANITOR_DIR, path)
    backup = json.load(open(path, encoding="utf-8"))
    done, fails = _set_genres(retry.open_library(), {k: v["genres"] for k, v in backup.items()},
                              "откат жанров из %s" % os.path.basename(path))
    print("возвращено %d, файл не записался %d" % (done, len(fails)), flush=True)


def main():
    args = sys.argv[1:]
    if "--undo" in args:
        return undo(args[args.index("--undo") + 1])
    if not args or any(a not in FLAGS and not a.isdigit() for a in args):
        sys.exit(__doc__)
    if "--write" in args:
        return write("--dry" in args, missing="--missing" in args)
    if "--fresh" in args:
        i = args.index("--fresh")
        return fresh(int(args[i + 1]) if i + 1 < len(args) and args[i + 1].isdigit() else 3)
    if "--api" in args:
        lim = int(args[args.index("--limit") + 1]) if "--limit" in args else None
        api_pass(lim)
    report(quiet="--quiet" in args)


if __name__ == "__main__":
    main()
