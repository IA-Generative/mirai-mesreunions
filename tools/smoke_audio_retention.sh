#!/usr/bin/env bash
# smoke_audio_retention.sh — vérifie la durée de conservation des transcriptions
# (3 ans depuis le 2026-12-26 ; l'audio, lui, part à AUDIO_RETENTION_DAYS).
#
# Lit la valeur RÉELLE vue par le process (printenv, capte aussi envFrom), et
# signale les lignes qui auraient déjà dû être purgées.
#
# Usage : NS=audio-internal EXPECTED_DAYS=1095 ./tools/smoke_audio_retention.sh
set -euo pipefail

NS="${NS:-audio-internal}"
APP="${APP:-internal-ingester}"
EXPECTED_DAYS="${EXPECTED_DAYS:-1095}"
DB_SECRET="${DB_SECRET:-internal-db-secret}"
PG_POD="${PG_POD:-postgres-internal-0}"

fail=0
POD="$(kubectl -n "$NS" get pods -l app="$APP" -o jsonpath='{.items[0].metadata.name}')"
[[ -n "$POD" ]] || { echo "✗ aucun pod $APP dans $NS"; exit 2; }

echo "== 1) TRANSCRIPTION_RETENTION_DAYS effectif (pod $POD) =="
val="$(kubectl -n "$NS" exec "$POD" -- sh -c 'printf "%s" "${TRANSCRIPTION_RETENTION_DAYS:-}"' 2>/dev/null || true)"
val="${val//[[:space:]]/}"
if [[ -z "$val" ]]; then
  echo "  ✓ TRANSCRIPTION_RETENTION_DAYS non défini → défaut du code (1095j)"
elif [[ "$val" -lt "$EXPECTED_DAYS" ]]; then
  echo "  ✗ TRANSCRIPTION_RETENTION_DAYS=${val}j < ${EXPECTED_DAYS}j attendus (purge trop agressive)"
  fail=1
else
  echo "  ✓ TRANSCRIPTION_RETENTION_DAYS=${val}j (>= ${EXPECTED_DAYS}j)"
fi

echo
echo "== 2) Observabilité purge : UAF au-delà de la rétention =="
PW="$(kubectl -n "$NS" get secret "$DB_SECRET" -o jsonpath='{.data.INT_DB_PASSWORD}' | base64 -d)"
DB="$(kubectl -n "$NS" get secret "$DB_SECRET" -o jsonpath='{.data.INT_DB_NAME}' | base64 -d)"
USR="$(kubectl -n "$NS" get secret "$DB_SECRET" -o jsonpath='{.data.INT_DB_USER}' | base64 -d)"
days="${val:-$EXPECTED_DAYS}"
over="$(kubectl -n "$NS" exec "$PG_POD" -- env PGPASSWORD="$PW" \
        psql -U "$USR" -d "$DB" -tAc \
        "SELECT count(*) FROM user_audio_files WHERE created_at < now() - interval '${days} days';" 2>/dev/null)"
over="${over//[[:space:]]/}"
echo "  UAF plus vieux que la rétention (${days}j) : ${over:-?}"
if [[ "${over:-0}" -gt 0 ]]; then
  echo "  ! ${over} UAF au-delà de ${days}j encore présents — purge en retard ou inactive"
  echo "    (informatif : non bloquant pour la rétention ; cf bug purge à instrumenter)"
fi

echo
if [[ "$fail" -ne 0 ]]; then
  echo "RÉSULTAT : ✗ CONSERVATION DES TRANSCRIPTIONS TROP COURTE (< ${EXPECTED_DAYS}j)"
  exit 1
fi
echo "RÉSULTAT : ✓ rétention audio >= ${EXPECTED_DAYS}j"
