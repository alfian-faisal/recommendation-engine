#!/usr/bin/env bash
# Reset stack lokal ke kondisi kosong, lalu naikkan dan verifikasi lagi.
#
# Jalankan dari WSL (host), BUKAN dari dalam devcontainer (di sana tidak ada docker):
#     scripts/reset.sh
#
# Yang dihapus (SEMUA data lokal, setelah konfirmasi):
#   - kafka-data            : topic, pesan, offset consumer group
#   - floci-data            : semua bucket & objek S3
#   - iceberg-catalog-data  : catalog Iceberg (namespace & tabel)
# Yang TIDAK dihapus: claude-config (login Claude Code), volume VS Code, image Docker.
#
# Catatan: container "app" ikut dibuat ulang -> jendela VS Code yang terhubung ke
# devcontainer akan terputus; pilih "Reopen in Container" setelah script selesai.
set -euo pipefail

cd "$(dirname "$0")/.."

PROJECT="recommendation-engine"   # sama dengan "name:" di docker-compose.yml
DATA_VOLUMES=(kafka-data floci-data iceberg-catalog-data)
TOPICS_FILE="infra/kafka/topics.txt"

info() { printf '\n==> %s\n' "$*"; }
fail() { printf '\nGAGAL: %s\n' "$*" >&2; exit 1; }

command -v docker > /dev/null || fail "perintah docker tidak ada. Jalankan script ini dari WSL, bukan dari devcontainer."
docker info > /dev/null 2>&1 || fail "Docker daemon tidak menjawab. Nyalakan Docker Desktop dulu."
[ -f docker-compose.yml ] || fail "docker-compose.yml tidak ditemukan (jalankan dari repo recommendation-engine)."

# --- 1) Konfirmasi ----------------------------------------------------------------------
info "Volume berikut akan DIHAPUS PERMANEN:"
for v in "${DATA_VOLUMES[@]}"; do
  full="${PROJECT}_${v}"
  if docker volume inspect "$full" > /dev/null 2>&1; then
    echo "   - $full"
  else
    echo "   - $full (belum ada, dilewati)"
  fi
done
echo "   (claude-config & volume VS Code TIDAK dihapus)"
if [ ! -t 0 ]; then
  fail "butuh terminal interaktif untuk konfirmasi."
fi
read -r -p "Ketik 'reset' untuk melanjutkan: " answer
[ "$answer" = "reset" ] || fail "dibatalkan (tidak ada yang diubah)."

# --- 2) Turunkan stack & hapus volume data ----------------------------------------------
info "Menurunkan stack ..."
docker compose down --remove-orphans

info "Menghapus volume data ..."
for v in "${DATA_VOLUMES[@]}"; do
  full="${PROJECT}_${v}"
  if docker volume inspect "$full" > /dev/null 2>&1; then
    docker volume rm "$full" > /dev/null
    echo "   dihapus: $full"
  fi
done

# --- 3) Naikkan lagi --------------------------------------------------------------------
# "up -d" baru mengembalikan sukses jika semua depends_on terpenuhi: kafka/floci/iceberg-rest
# healthy dan init-kafka, init-s3, init-catalog-volume, init-iceberg selesai dengan exit 0.
info "Menaikkan stack (build image app jika belum ada) ..."
docker compose up -d || {
  docker compose ps -a
  fail "stack gagal naik. Cek log: docker compose logs <service>"
}

# --- 4) Verifikasi ----------------------------------------------------------------------
info "Verifikasi topic Kafka vs $TOPICS_FILE ..."
expected="$(sed -e 's/#.*//' -e '/^[[:space:]]*$/d' "$TOPICS_FILE" | awk '{print $1}' | sort)"
actual="$(docker compose exec -T kafka /opt/kafka/bin/kafka-topics.sh \
  --bootstrap-server localhost:9092 --list --exclude-internal 2> /dev/null | sort)"
missing="$(comm -23 <(printf '%s\n' "$expected") <(printf '%s\n' "$actual"))"
[ -z "$missing" ] || fail "topic belum ada: $missing"
echo "   OK: $(printf '%s\n' "$expected" | wc -l | tr -d ' ') topic"

info "Verifikasi catalog Iceberg (namespace) ..."
namespaces="$(docker compose exec -T app python -c "
from recsys.iceberg import load_catalog_from_env
print(' '.join(sorted('.'.join(n) for n in load_catalog_from_env().list_namespaces())))
")"
for ns in silver gold datamart; do
  [[ " $namespaces " == *" $ns "* ]] || fail "namespace Iceberg '$ns' tidak ada (ada: $namespaces)"
done
echo "   OK: $namespaces"

info "Smoke test end-to-end (topic, bucket, namespace, Kafka -> S3 -> Iceberg -> DuckDB) ..."
docker compose exec -T app python src/smoke_test.py || fail "smoke test gagal."

info "Reset selesai: stack bersih dan lulus smoke test."
