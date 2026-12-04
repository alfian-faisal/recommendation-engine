#!/bin/sh
# Membuat/menyelaraskan topic Kafka dari topics.txt. Idempoten: aman dijalankan berulang.
# Dipakai oleh service "init-kafka" di docker-compose.yml.
#
# - Topic belum ada          -> dibuat (partisi + retention.ms + cleanup.policy=delete)
# - Partisi kurang           -> ditambah (Kafka tidak bisa MENGURANGI partisi -> gagal jelas)
# - retention.ms berbeda     -> diubah
# Setiap pemanggilan CLI Kafka = 1 JVM baru (±2 detik), jadi state semua topic diambil
# sekali di awal dan perintah lain hanya dijalankan jika memang ada yang harus diubah.
set -eu

BOOTSTRAP="${KAFKA_BOOTSTRAP_SERVERS:-kafka:9092}"
TOPICS_FILE="${TOPICS_FILE:-/infra/kafka/topics.txt}"
BIN=/opt/kafka/bin

[ -r "$TOPICS_FILE" ] || { echo "GAGAL: $TOPICS_FILE tidak bisa dibaca" >&2; exit 1; }

# Semua baris ringkasan topic: "Topic: <nama>\tTopicId: ..\tPartitionCount: N\t...\tConfigs: k=v,.."
describe="$("$BIN/kafka-topics.sh" --bootstrap-server "$BOOTSTRAP" --describe --exclude-internal \
  | awk -F'\t' '$1 ~ /^Topic: / && $2 ~ /^TopicId: /')"

field() {  # field <nama-topic> <PartitionCount|retention.ms>
  printf '%s\n' "$describe" | awk -F'\t' -v t="Topic: $1" -v k="$2" '
    $1 == t {
      for (i = 2; i <= NF; i++) {
        if (k == "PartitionCount" && $i ~ /^PartitionCount: /) { sub(/^PartitionCount: /, "", $i); print $i }
        if (k == "retention.ms" && $i ~ /^Configs: /) {
          n = split(substr($i, 10), kv, ",")
          for (j = 1; j <= n; j++) if (kv[j] ~ /^retention\.ms=/) { sub(/^retention\.ms=/, "", kv[j]); print kv[j] }
        }
      }
    }'
}

failed=0
# sed: buang komentar (# ...) dan baris kosong
sed -e 's/#.*//' -e '/^[[:space:]]*$/d' "$TOPICS_FILE" | {
  while read -r name partitions retention extra; do
    if [ -z "$retention" ] || [ -n "${extra:-}" ]; then
      echo "GAGAL: baris tidak valid di $TOPICS_FILE: '$name $partitions $retention ${extra:-}'" >&2
      failed=1; continue
    fi
    current_parts="$(field "$name" PartitionCount)"
    if [ -z "$current_parts" ]; then
      "$BIN/kafka-topics.sh" --bootstrap-server "$BOOTSTRAP" --create --if-not-exists \
        --topic "$name" --partitions "$partitions" --replication-factor 1 \
        --config "retention.ms=$retention" --config cleanup.policy=delete > /dev/null
      echo "Dibuat      : $name (partisi=$partitions, retention.ms=$retention)"
      continue
    fi
    changed=0
    if [ "$current_parts" -lt "$partitions" ]; then
      "$BIN/kafka-topics.sh" --bootstrap-server "$BOOTSTRAP" --alter --topic "$name" \
        --partitions "$partitions" > /dev/null
      echo "Partisi naik: $name ($current_parts -> $partitions)"; changed=1
    elif [ "$current_parts" -gt "$partitions" ]; then
      echo "GAGAL: $name punya $current_parts partisi (> $partitions); Kafka tidak bisa mengurangi." >&2
      echo "       Hapus topic lalu jalankan ulang, atau sesuaikan topics.txt." >&2
      failed=1; changed=1
    fi
    if [ "$(field "$name" retention.ms)" != "$retention" ]; then
      "$BIN/kafka-configs.sh" --bootstrap-server "$BOOTSTRAP" --alter --entity-type topics \
        --entity-name "$name" --add-config "retention.ms=$retention" > /dev/null
      echo "Retention   : $name -> retention.ms=$retention"; changed=1
    fi
    [ "$changed" = 1 ] || echo "Sudah sesuai: $name"
  done
  exit "$failed"
}
echo "Topic siap."
