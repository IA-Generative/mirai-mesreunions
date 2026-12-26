"""Durées de conservation et purges, communes aux deux zones.

Deux durées distinctes (décision du 2026-12-26) :

- **l'audio** : 3 mois. L'objet S3 est effacé, la ligne en base reste ;
- **la transcription** (et la ligne externe qui la fait apparaître dans la
  liste) : 3 ans.

La copie de transit de la zone externe garde sa propre durée, plus courte :
elle ne sert plus une fois l'audio arrivé en zone interne.

Ces purges ne suffisent pas seules pour l'audio : un objet dont la ligne est
partie n'est plus désigné par rien. L'espace de stockage doit porter une règle
d'expiration de même durée (cf. docs/ARCHITECTURE.md, « Conservation »).

Une suppression demandée par l'utilisateur n'attend jamais ces durées : elle
suit la corbeille (30 jours), transcription comprise.
"""
from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Callable

logger = logging.getLogger("retention")

AUDIO_RETENTION_DAYS = max(1, int(os.getenv("AUDIO_RETENTION_DAYS", "90")))
TRANSCRIPTION_RETENTION_DAYS = max(1, int(os.getenv("TRANSCRIPTION_RETENTION_DAYS", "1095")))
TRANSIT_AUDIO_MAX_AGE_HOURS = max(1, int(os.getenv("EXTERNAL_PURGE_MAX_AGE_HOURS", "720")))

if TRANSCRIPTION_RETENTION_DAYS < AUDIO_RETENTION_DAYS:
    raise RuntimeError("TRANSCRIPTION_RETENTION_DAYS doit être ≥ AUDIO_RETENTION_DAYS")


def older_than(created_at: datetime | None, age: timedelta, now: datetime | None = None) -> bool:
    if created_at is None:
        return False
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=timezone.utc)
    return created_at < (now or datetime.now(timezone.utc)) - age


def _delete_keys(delete: Callable[[str], None], keys) -> int:
    """Efface chaque clé ; rend le nombre d'échecs. Effacer deux fois est sans effet."""
    failed = 0
    first_error = None
    for key in keys:
        if not key:
            continue
        try:
            delete(key)
        except Exception as exc:
            failed += 1
            first_error = first_error or exc
    if failed:
        logger.warning("Purge : %d audio(s) non effacé(s), première erreur : %s", failed, first_error)
    return failed


def purge_internal_audio_files(db, delete_audio: Callable[[str], None], now: datetime | None = None) -> dict:
    """Zone interne. Ne fait pas le commit.

    Les objets déjà effacés sont redemandés à chaque passage : c'est sans effet
    côté S3, et cela rattrape les échecs sans colonne ni migration.
    """
    from libs.shared.app.models import TranscriptionEvent, UserAudioFile

    now = now or datetime.now(timezone.utc)
    row_cutoff = now - timedelta(days=TRANSCRIPTION_RETENTION_DAYS)
    keys = [
        key for (key,) in db.query(UserAudioFile.stored_filename).filter(
            UserAudioFile.created_at < now - timedelta(days=AUDIO_RETENTION_DAYS),
            UserAudioFile.stored_filename.isnot(None),
        )
    ]
    failed = _delete_keys(delete_audio, keys)

    rows = db.query(UserAudioFile).filter(UserAudioFile.created_at < row_cutoff).all()
    for row in rows:
        db.query(TranscriptionEvent).filter(
            TranscriptionEvent.audio_file_id == row.id
        ).delete(synchronize_session=False)
        db.delete(row)
    return {"audio": len(keys), "rows": len(rows), "s3_failed": failed}


def purge_external_uploads(
    db,
    delete_upload: Callable[[str], None],
    delete_processed: Callable[[str], None],
    now: datetime | None = None,
) -> dict:
    """Zone externe. Ne fait pas le commit.

    La ligne ``uploaded_files`` survit à la copie de transit : c'est elle qui
    fait apparaître la réunion dans la liste et dans la recherche.
    """
    from libs.shared.app.models import UploadedFile

    now = now or datetime.now(timezone.utc)
    stale = db.query(UploadedFile).filter(
        UploadedFile.created_at < now - timedelta(hours=TRANSIT_AUDIO_MAX_AGE_HOURS)
    ).all()
    failed = _delete_keys(delete_processed, [row.transcoded_filename for row in stale])
    failed += _delete_keys(delete_upload, [row.stored_filename for row in stale])

    expired = [row for row in stale
               if older_than(row.created_at, timedelta(days=TRANSCRIPTION_RETENTION_DAYS), now)]
    for row in expired:
        db.delete(row)
    return {"audio": len(stale), "rows": len(expired), "s3_failed": failed}


def delete_import_transcriptions(db, meeting) -> list[str]:
    """Supprime une réunion importée (YouTube, MCR) avec sa transcription.

    Ne touche pas aux uploads : leur suppression passe par la zone externe.
    Garde la transcription si une autre réunion s'en sert encore (ré-import).
    Rend les clés S3 à effacer. Ne fait pas le commit.
    """
    from sqlalchemy import or_

    from libs.shared.app.models import Meeting, TranscriptionEvent, UserAudioFile

    links = [UserAudioFile.meeting_id == meeting.id]
    if meeting.user_audio_file_id is not None:
        links.append(UserAudioFile.id == meeting.user_audio_file_id)
    rows = db.query(UserAudioFile).filter(
        UserAudioFile.user_sub == meeting.user_sub,
        or_(*links),
        or_(UserAudioFile.source_type != "upload", UserAudioFile.origin == "mcr_import"),
    ).all()
    db.delete(meeting)
    db.flush()

    keys = []
    for row in rows:
        still_used = [Meeting.user_audio_file_id == row.id]
        if row.meeting_id is not None:
            still_used.append(Meeting.id == row.meeting_id)
        if db.query(Meeting.id).filter(or_(*still_used)).first():
            continue
        db.query(TranscriptionEvent).filter(
            TranscriptionEvent.audio_file_id == row.id
        ).delete(synchronize_session=False)
        if row.stored_filename:
            keys.append(row.stored_filename)
        db.delete(row)
    db.flush()
    return keys
