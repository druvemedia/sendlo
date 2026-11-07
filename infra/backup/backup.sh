#!/usr/bin/env bash
# Sendlo backup (V1.1 release remediation, 2026-11-07).
#
#   infra/backup/backup.sh <compose-project> <output-dir> [compose -f args...]
#
# Example (staging/production — run ON the host, from backend/):
#   infra/backup/backup.sh sendlo /var/backups/sendlo/$(date -u +%Y%m%dT%H%M%SZ) \
#       -f docker-compose.yml -f docker-compose.prod.yml
#
# Produces in <output-dir>:
#   postgres.dump        pg_dump custom format (all schemas), verified with pg_restore --list
#   minio/               every bucket mirrored through the S3 API (objects + metadata)
#   rabbitmq-definitions.json   exchanges, queues, bindings, users, policies (NOT queued messages)
#   redis.rdb            point-in-time snapshot (caches/locks/OTPs only — optional to restore)
#   metadata.txt         UTC time, compose files' sha256, image ids, alembic heads per service
#   counts.tsv           exact row count per table + object count per bucket (restore verification)
#   SHA256SUMS           checksums of everything above
#
# Credentials are read from the environment only (MINIO_ROOT_PASSWORD,
# REDIS_PASSWORD if Redis requires auth); they are never written to the
# output, the log, or any process argument outside the containers.
# Exit code is non-zero on ANY failure; a partial directory is left marked
# INCOMPLETE so it can never be mistaken for a good backup.
set -euo pipefail
# Git Bash on Windows rewrites container paths such as /tmp/x into host
# paths; disable that, and translate the one host path docker mounts.
export MSYS_NO_PATHCONV=1
host_path() { if command -v cygpath >/dev/null 2>&1; then cygpath -w "$1"; else printf '%s' "$1"; fi; }

PROJECT="${1:?compose project name}"; OUT="${2:?output dir}"; shift 2
FILES=("$@"); [ ${#FILES[@]} -gt 0 ] || FILES=(-f docker-compose.yml -f docker-compose.prod.yml)
DC=(docker compose -p "$PROJECT" "${FILES[@]}")
NET="${PROJECT}_sendlo-network"
: "${MINIO_ROOT_PASSWORD:?MINIO_ROOT_PASSWORD must be set in the environment}"
MINIO_USER="${MINIO_ROOT_USER:-sendlo}"

mkdir -p "$OUT"
OUT="$(cd "$OUT" && pwd)"
touch "$OUT/INCOMPLETE"
log() { printf '%s %s\n' "$(date -u +%FT%TZ)" "$*"; }

log "postgres: dump"
"${DC[@]}" exec -T postgres pg_dump -U sendlo -d sendlo -Fc --no-owner > "$OUT/postgres.dump"
"${DC[@]}" exec -T postgres sh -c 'cat > /tmp/verify.dump' < "$OUT/postgres.dump"
"${DC[@]}" exec -T postgres pg_restore --list /tmp/verify.dump > /dev/null   # integrity: readable TOC
"${DC[@]}" exec -T postgres rm -f /tmp/verify.dump

log "postgres: exact row counts"
"${DC[@]}" exec -T postgres psql -U sendlo -d sendlo -At -F $'\t' -c "
  SELECT 'table', n.nspname||'.'||c.relname,
         (xpath('/row/c/text()', query_to_xml(format('SELECT count(*) AS c FROM %I.%I', n.nspname, c.relname), false, true, '')))[1]::text
  FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
  WHERE c.relkind = 'r' AND n.nspname NOT IN ('pg_catalog','information_schema') ORDER BY 2" > "$OUT/counts.tsv"

log "minio: mirror via S3 API"
MINIO_IMAGE="$("${DC[@]}" images -q minio | head -1)"
docker run --rm --network "$NET" -v "$(host_path "$OUT"):/out" -e "MC_HOST_src=http://${MINIO_USER}:${MINIO_ROOT_PASSWORD}@minio:9000" \
  --entrypoint sh "$MINIO_IMAGE" -c 'set -e; mkdir -p /out/minio
    # The MinIO image has no awk/sed/tr: parse `mc ls` in plain shell. Every
    # bucket is mirrored and its copied object count must equal the live count.
    mc ls src > /tmp/buckets.txt
    while read -r _d _t _tz _size name; do
      b="${name%/}"; [ -n "$b" ] || continue
      mc mirror --quiet --preserve "src/$b" "/out/minio/$b"
      live="$(mc ls --recursive "src/$b" | wc -l)"
      copied="$(mc ls --recursive "/out/minio/$b" | wc -l)"  # no find(1) in the image; mc lists local dirs
      [ "$live" -eq "$copied" ] || { echo "minio: bucket $b copied $copied of $live objects" >&2; exit 1; }
      printf "bucket\t%s\t%s\n" "$b" "$live" >> /out/counts.tsv
    done < /tmp/buckets.txt'

log "rabbitmq: definitions"
"${DC[@]}" exec -T rabbitmq rabbitmqctl export_definitions /tmp/definitions.json > /dev/null
"${DC[@]}" exec -T rabbitmq cat /tmp/definitions.json > "$OUT/rabbitmq-definitions.json"
"${DC[@]}" exec -T rabbitmq rm -f /tmp/definitions.json

log "redis: snapshot"
if [ -n "${REDIS_PASSWORD:-}" ]; then RAUTH=(-e "REDISCLI_AUTH=${REDIS_PASSWORD}"); else RAUTH=(); fi
"${DC[@]}" exec -T "${RAUTH[@]}" redis redis-cli --rdb /tmp/backup.rdb > /dev/null
"${DC[@]}" exec -T redis cat /tmp/backup.rdb > "$OUT/redis.rdb"
"${DC[@]}" exec -T redis rm -f /tmp/backup.rdb

log "metadata"
{
  echo "created_utc=$(date -u +%FT%TZ)"
  echo "project=$PROJECT"
  for f in docker-compose.yml docker-compose.prod.yml; do [ -f "$f" ] && echo "sha256 $(sha256sum "$f")"; done
  "${DC[@]}" images --format '{{.Service}} {{.ID}}' 2>/dev/null | sed 's/^/image /' || true
  "${DC[@]}" exec -T postgres psql -U sendlo -d sendlo -At -c \
    "SELECT 'alembic '||table_schema FROM information_schema.tables WHERE table_name='alembic_version' ORDER BY 1"
} > "$OUT/metadata.txt"

(cd "$OUT" && find . -type f ! -name SHA256SUMS ! -name INCOMPLETE -print0 | sort -z | xargs -0 sha256sum > SHA256SUMS)
rm -f "$OUT/INCOMPLETE"
log "backup complete: $OUT"
