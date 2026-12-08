#!/bin/sh
# Жанры, шаг 2, с хоста (нужен docker): дорожки без жанра слушает модель.
#   1. genres.py --report в beets-watch пишет список дорожек без данных;
#   2. genres_audio.py в образе genre-lab:local их слушает (CPUS ядер, по умолчанию 4);
#   3. genres.py --report сводит услышанное в жанры, --write --missing пишет их
#      только туда, где жанра нет или он не из нашего списка.
# Ежедневно из cron хозяина; список пуст — модель даже не загружается.
set -e
exec 9>/tmp/genres-audio.lock
flock -n 9 || { echo "$(date '+%F %T') уже идёт"; exit 0; }
J=/opt/beets/config/janitor
echo "=== $(date '+%F %T') жанры по звуку"
docker exec beets-watch python3 /janitor/scripts/genres.py --report --quiet
n=$(python3 -c "import json; print(len(json.load(open('$J/genres-audio-todo.json'))))")
echo "к прослушиванию: $n"
[ "$n" -gt 0 ] || exit 0
docker run --rm --name genres-audio --cpus "${CPUS:-4}" -u 1000:1000 -e TF_CPP_MIN_LOG_LEVEL=3 \
  -v /mnt/500GbHDD/music:/music:ro -v "$J":/out \
  -v /opt/beets/janitor-src/scripts/genres_audio.py:/lab/genres_audio.py:ro \
  -v /opt/beets/genre-lab/models:/lab/models:ro \
  genre-lab:local python3 /lab/genres_audio.py 2>&1 | grep -v -E "^\\[|tensorflow|oneDNN|cpu_feature_guard|^$" || true
docker exec beets-watch python3 /janitor/scripts/genres.py --report --quiet
[ "${WRITE:-1}" = 1 ] && docker exec beets-watch python3 /janitor/scripts/genres.py --write --missing
echo "=== $(date '+%F %T') готово"
