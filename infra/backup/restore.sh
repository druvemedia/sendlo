#!/usr/bin/env bash
# Sendlo restore into a SEPARATE, CLEAN compose project (V1.1 remediation).
#
#   infra/backup/restore.sh <backup-dir> <target-compose-project> [compose -f args...]
#
# Refuses to run if the backup is INCOMPLETE or a checksum does not match,
# and refuses a target whose Postgres already holds application tables
# (it never overwrites a live database). Never point this at production
# without a separately approved recovery plan.
#
# Steps: start target infra -> restore Postgres -> mirror MinIO back ->
# import RabbitMQ definitions -> verify exact row and object counts against
# counts.tsv (exit 1 on any mismatch).
set -euo pipefail
# Git Bash on Windows rewrites container paths such as /tmp/x into host
# paths; disable that, and translate the one host path docker mounts.
export MSYS_NO_PATHCONV=1
host_path() { if command -v cygpath >/dev/null 2>&1; then cygpath -w "$1"; else printf '%s' "$1"; fi; }

BK="${1:?backup dir}"; PROJECT="${2:?target compose project}"; shift 2
FILES=("$@"); [ ${#FILES[@]} -gt 0 ] || FILES=(-f docker-compose.yml -f docker-compose.prod.yml)
DC=(docker compose -p "$PROJECT" "${FILES[@]}")
NET="${PROJECT}_sendlo-network"
: "${MINIO_ROOT_PASSWORD:?MINIO_ROOT_PASSWORD must be set in the environment}"
MINIO_USER="${MINIO_ROOT_USER:-sendlo}"
BK="$(cd "$BK" && pwd)"
log() { printf '%s %s\n' "$(date -u +%FT%TZ)" "$*"; }

[ ! -e "$BK/INCOMPLETE" ] || { echo "refusing: backup is marked INCOMPLETE" >&2; exit 2; }
(cd "$BK" && sha256sum --quiet -c SHA256SUMS) || { echo "refusing: checksum mismatch" >&2; exit 2; }

log "target infra"
"${DC[@]}" up -d --wait postgres redis rabbitmq minio
existing="$("${DC[@]}" exec -T postgres psql -U sendlo -d sendlo -At -c \
  "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE c.relkind='r' AND n.nspname NOT IN ('pg_catalog','information_schema','public')")"
[ "$existing" = "0" ] || { echo "refusing: target database already has $existing application tables" >&2; exit 2; }

log "postgres: restore"
"${DC[@]}" exec -T postgres sh -c 'cat > /tmp/restore.dump' < "$BK/postgres.dump"
"${DC[@]}" exec -T postgres pg_restore -U sendlo -d sendlo --no-owner --clean --if-exists --exit-on-error /tmp/restore.dump  # target verified empty above; --clean only replaces the init script's empty schemas
"${DC[@]}" exec -T postgres rm -f /tmp/restore.dump

log "minio: restore"
MINIO_IMAGE="$("${DC[@]}" images -q minio | head -1)"
docker run --rm --network "$NET" -v "$(host_path "$BK"):/in:ro" -e "MC_HOST_dst=http://${MINIO_USER}:${MINIO_ROOT_PASSWORD}@minio:9000" \
  --entrypoint sh "$MINIO_IMAGE" -c 'set -e; [ -d /in/minio ] || exit 0
    for dir in /in/minio/*/; do
      [ -d "$dir" ] || continue; b="${dir%/}"; b="${b##*/}"
      mc mb --ignore-existing "dst/$b" >/dev/null; mc mirror --quiet --preserve "/in/minio/$b" "dst/$b"
    done'

log "rabbitmq: definitions"
"${DC[@]}" exec -T rabbitmq sh -c 'cat > /tmp/definitions.json' < "$BK/rabbitmq-definitions.json"
"${DC[@]}" exec -T rabbitmq rabbitmqctl import_definitions /tmp/definitions.json > /dev/null
"${DC[@]}" exec -T rabbitmq rm -f /tmp/definitions.json

log "verify: exact counts"
fail=0
while IFS=$'\t' read -r kind name expected; do
  if [ "$kind" = table ]; then
    schema="${name%%.*}"; table="${name#*.}"
    actual="$("${DC[@]}" exec -T postgres psql -U sendlo -d sendlo -At -c "SELECT count(*) FROM \"$schema\".\"$table\"")"
  else
    actual="$(docker run --rm --network "$NET" -e "MC_HOST_dst=http://${MINIO_USER}:${MINIO_ROOT_PASSWORD}@minio:9000" \
      --entrypoint sh "$MINIO_IMAGE" -c "mc ls --recursive dst/$name | wc -l")"
  fi
  if [ "$actual" != "$expected" ]; then echo "MISMATCH $kind $name expected=$expected actual=$actual"; fail=1; fi
done < "$BK/counts.tsv"
[ "$fail" = 0 ] || { echo "restore verification FAILED" >&2; exit 1; }
log "restore verified: every table row count and bucket object count matches"
