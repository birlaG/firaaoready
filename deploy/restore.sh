#!/usr/bin/env bash
set -Eeuo pipefail
cd "$(dirname "$0")/.."

DUMP="${1:-}"
[[ -f "$DUMP" ]] || { echo "Usage: $0 backups/db-DATE.dump [backups/media-DATE.tgz]" >&2; exit 2; }
MEDIA_ARCHIVE="${2:-}"
PROOF_ARCHIVE="${3:-}"
if [[ -n "$MEDIA_ARCHIVE" && ! -f "$MEDIA_ARCHIVE" ]]; then
  echo "Media archive not found: $MEDIA_ARCHIVE" >&2
  exit 2
fi
if [[ -n "$PROOF_ARCHIVE" && ! -f "$PROOF_ARCHIVE" ]]; then
  echo "Proof archive not found: $PROOF_ARCHIVE" >&2
  exit 2
fi

set -a
. ./.env
set +a
: "${POSTGRES_DB:?Missing POSTGRES_DB in .env}"
: "${POSTGRES_USER:?Missing POSTGRES_USER in .env}"
: "${POSTGRES_PASSWORD:?Missing POSTGRES_PASSWORD in .env}"
pg_restore --list "$DUMP" >/dev/null
if [[ -n "$MEDIA_ARCHIVE" ]]; then
  tar -tzf "$MEDIA_ARCHIVE" >/dev/null
fi
if [[ -n "$PROOF_ARCHIVE" ]]; then
  tar -tzf "$PROOF_ARCHIVE" >/dev/null
fi

read -r -p "This replaces the live OFFLet database. Type RESTORE to continue: " answer
[[ "$answer" == RESTORE ]] || exit 1

service_stopped=0
restart_offlet() {
  if [[ "$service_stopped" -eq 1 ]]; then
    sudo systemctl start offlet || echo "Could not restart offlet; check systemd status." >&2
  fi
}
trap restart_offlet EXIT
sudo systemctl stop offlet
service_stopped=1
export PGPASSWORD="$POSTGRES_PASSWORD"
pg_restore -h "${POSTGRES_HOST:-127.0.0.1}" -p "${POSTGRES_PORT:-5432}" \
  -U "$POSTGRES_USER" -d "$POSTGRES_DB" --clean --if-exists --no-owner --role="$POSTGRES_USER" < "$DUMP"
unset PGPASSWORD
if [[ -n "$MEDIA_ARCHIVE" ]]; then
  sudo mkdir -p "${MEDIA_ROOT:-$PWD/media}"
  sudo tar -xzf "$MEDIA_ARCHIVE" -C "${MEDIA_ROOT:-$PWD/media}"
fi
if [[ -n "$PROOF_ARCHIVE" ]]; then
  sudo install -d -m 2750 -o offlet -g www-data "$PWD/private-media"
  sudo tar -xzf "$PROOF_ARCHIVE" -C "$PWD/private-media"
  sudo chown -R offlet:www-data "$PWD/private-media"
fi
sudo systemctl start offlet
service_stopped=0
trap - EXIT
echo "Restore completed. Review logs and test the site before reopening traffic."
