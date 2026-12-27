"""Compléments d'une réunion, rédigés après le compte-rendu.

La réunion est « Prête » dès que son compte-rendu l'est. Deux textes peuvent
suivre, sans jamais la retarder ni la faire passer en échec :

  - ``absents`` : le résumé pour les absents. Il est rédigé en même temps que
    le compte-rendu. S'il n'est pas fini quand la réunion est prête, sa
    rédaction continue et son texte est enregistré à son arrivée ;
  - ``recit`` : le récit complet, au discours indirect. C'est le texte le plus
    long à produire et le moins lu : il passe en dernier, et laisse d'abord
    passer les réunions qui attendent encore leur compte-rendu.

Le travail à faire est inscrit en base dans la MÊME transaction que le
compte-rendu : un pod qui meurt ne fait rien perdre, un autre reprend le
complément seul.
"""

from __future__ import annotations

import logging
import os
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Callable, Iterable, Optional

logger = logging.getLogger("complements")

ABSENTS = "absents"
RECIT = "recit"
COLONNES = {ABSENTS: "absentee_summary", RECIT: "reformulated_text"}

INTERVALLE_S = float(os.environ.get("COMPLEMENTS_INTERVAL_S", "30"))
ESSAIS_MAX = int(os.environ.get("COMPLEMENTS_MAX_ATTEMPTS", "3"))
DELAI_ENTRE_ESSAIS = timedelta(minutes=10)
# Sans signe de vie depuis ce délai, celui qui rédigeait est tenu pour mort.
ABANDON = timedelta(minutes=5)
BATTEMENT_S = 60.0
# Un service toujours occupé ne doit pas repousser un récit indéfiniment.
PATIENCE = timedelta(hours=2)

_PRETE = ("kevent_completed", "kevent_partially_completed")
_EN_TRAITEMENT = ("kevent_queued", "kevent_transcribing",
                  "kevent_processing", "kevent_reprocessing")


def _maintenant() -> datetime:
    return datetime.now(timezone.utc)


def programmer(db, audio_id, travaux: Iterable[str],
               deja_lances: Iterable[str] = ()) -> dict:
    """Inscrit (ou réinscrit à neuf) des compléments. Ne valide pas la
    transaction : c'est à l'appelant, avec le compte-rendu.

    Ceux de ``deja_lances`` sont réservés à l'appelant, qui les rédige déjà :
    rend ``{travail: réservation}``, à confier à ``suivre`` une fois validé."""
    from sqlalchemy.exc import IntegrityError
    from libs.shared.app.models import ComplementReunion

    reserves = {}
    for travail in travaux:
        if travail not in COLONNES:
            raise ValueError(f"complément inconnu : {travail}")
        now = _maintenant()
        a_neuf = {"statut": "attente", "essais": 0, "jeton": None,
                  "demande_le": now, "pas_avant": now, "maj_le": now}
        if travail in deja_lances:
            jeton = uuid.uuid4().hex
            a_neuf.update(statut="en_cours", essais=1, jeton=jeton)
            reserves[travail] = {"travail": travail, "audio_id": audio_id,
                                 "jeton": jeton, "essai": 1}
        demande = db.query(ComplementReunion).filter(
            ComplementReunion.audio_id == audio_id,
            ComplementReunion.travail == travail)
        if demande.update(a_neuf, synchronize_session=False):
            continue
        try:
            with db.begin_nested():
                db.add(ComplementReunion(audio_id=audio_id, travail=travail, **a_neuf))
        except IntegrityError:
            # Inscrit au même instant par un autre : une seule demande suffit,
            # et le compte-rendu enregistré avec elle ne doit pas échouer.
            demande.update(a_neuf, synchronize_session=False)
    return reserves


def etats(db, audio_id) -> dict:
    """``{travail: "attente" | "en_cours" | "echec"}`` ; un complément rédigé
    n'y figure plus, son texte suffit."""
    from libs.shared.app.models import ComplementReunion

    return {c.travail: c.statut for c in
            db.query(ComplementReunion).filter(ComplementReunion.audio_id == audio_id)}


def _prendre(db) -> Optional[dict]:
    """Réserve le prochain complément à rédiger, ou ``None``."""
    from sqlalchemy import and_, or_
    from libs.shared.app.models import ComplementReunion as C, UserAudioFile as U

    now = _maintenant()
    libre = or_(and_(C.statut == "attente", C.pas_avant <= now),
                and_(C.statut == "en_cours", C.maj_le < now - ABANDON))
    candidats = (db.query(C).join(U, U.id == C.audio_id)
                 .filter(libre, U.transcription_status.in_(_PRETE))
                 .order_by(C.travail, C.demande_le)   # « absents » avant « recit »
                 .limit(20).all())
    if not candidats:
        return None
    occupe = (
        db.query(U.id).filter(U.transcription_status.in_(_EN_TRAITEMENT),
                              U.last_activity_at > now - ABANDON).first() is not None
        or db.query(C.id).filter(C.travail == RECIT, C.statut == "en_cours",
                                 C.maj_le >= now - ABANDON).first() is not None)
    for c in candidats:
        demande = c.demande_le if c.demande_le.tzinfo else c.demande_le.replace(tzinfo=timezone.utc)
        if c.travail == RECIT and occupe and now - demande < PATIENCE:
            continue
        if c.essais >= ESSAIS_MAX:
            # Chaque essai a tué ou perdu son exécutant : on s'arrête là.
            db.query(C).filter(C.id == c.id, C.maj_le == c.maj_le).update(
                {"statut": "echec", "jeton": None, "maj_le": now}, synchronize_session=False)
            db.commit()
            continue
        jeton = uuid.uuid4().hex
        pris = (db.query(C)
                .filter(C.id == c.id, libre, C.essais == c.essais)
                .update({"statut": "en_cours", "jeton": jeton, "maj_le": now,
                         "essais": c.essais + 1}, synchronize_session=False))
        audio = db.query(U).filter(U.id == c.audio_id).first() if pris else None
        travail, audio_id, essai = c.travail, c.audio_id, c.essais + 1
        texte = audio and (audio.cleaned_text or audio.glossary_corrected_text
                           or audio.speaker_tagged_text or audio.transcription_text)
        db.commit()
        if pris:
            return {"travail": travail, "audio_id": audio_id, "jeton": jeton,
                    "essai": essai, "texte": texte or ""}
    return None


def _rendre(db, pris: dict, texte: Optional[str]) -> bool:
    """Enregistre le résultat. ``False`` si le travail ne nous appartient plus
    (réunion régénérée ou supprimée entre-temps) : le texte est alors jeté."""
    from libs.shared.app.models import ComplementReunion as C, UserAudioFile as U

    a_nous = db.query(C).filter(C.jeton == pris["jeton"])
    if texte:
        # Supprimer la demande d'abord : la ligne verrouillée garantit que
        # personne ne la réinscrit entre la vérification et l'écriture.
        ok = a_nous.delete(synchronize_session=False)
        if ok:
            db.query(U).filter(U.id == pris["audio_id"]).update(
                {COLONNES[pris["travail"]]: texte}, synchronize_session=False)
    else:
        now = _maintenant()
        fini = pris["essai"] >= ESSAIS_MAX
        ok = a_nous.update({"statut": "echec" if fini else "attente", "jeton": None,
                            "maj_le": now, "pas_avant": now + DELAI_ENTRE_ESSAIS},
                           synchronize_session=False)
    db.commit()
    return bool(ok)


def traiter_un(session_factory, rediger: Callable[[str, str], Optional[str]]) -> bool:
    """Rédige au plus un complément. ``True`` s'il y avait du travail."""
    db = session_factory()
    try:
        pris = _prendre(db)
    finally:
        db.close()
    if pris is None:
        return False
    _mener(session_factory, pris,
           lambda: rediger(pris["travail"], pris["texte"]) if pris["texte"].strip() else None)
    return True


def suivre(session_factory, pris: dict, futur) -> threading.Thread:
    """Attend, sans bloquer l'appelant, un texte dont la rédaction est déjà
    lancée (``futur``), puis l'enregistre."""
    fil = threading.Thread(target=_mener, args=(session_factory, pris, futur.result),
                           name=f"complement-{pris['travail']}", daemon=True)
    fil.start()
    return fil


def _mener(session_factory, pris: dict, produire: Callable[[], Optional[str]]) -> None:
    """Tient la réservation le temps de ``produire``, puis rend le résultat."""
    from libs.shared.app.models import ComplementReunion as C

    fini = threading.Event()

    def _battre():
        while not fini.wait(BATTEMENT_S):
            try:
                s = session_factory()
                try:
                    s.query(C).filter(C.jeton == pris["jeton"]).update(
                        {"maj_le": _maintenant()}, synchronize_session=False)
                    s.commit()
                finally:
                    s.close()
            except Exception:
                logger.exception("complément: signe de vie impossible")

    threading.Thread(target=_battre, name="complement-signe-de-vie", daemon=True).start()
    texte = None
    try:
        texte = produire()
    except Exception:
        logger.exception("complément %s: rédaction en échec pour %s",
                         pris["travail"], pris["audio_id"])
    finally:
        fini.set()
    db = session_factory()
    try:
        garde = _rendre(db, pris, texte)
    finally:
        db.close()
    logger.info("complément %s: audio=%s essai=%d %s", pris["travail"], pris["audio_id"],
                pris["essai"], "périmé" if not garde else ("rédigé" if texte else "échec"))


_demarre = False


def demarrer(session_factory, rediger) -> None:
    """Lance la boucle, une fois par processus."""
    global _demarre
    if _demarre or os.environ.get("COMPLEMENTS_DISABLED") == "1":
        return
    _demarre = True

    def _boucle():
        while True:
            try:
                while traiter_un(session_factory, rediger):
                    pass
            except Exception:
                logger.exception("compléments: tour en échec (on continue)")
            time.sleep(INTERVALLE_S)

    threading.Thread(target=_boucle, name="complements", daemon=True).start()
    logger.info("compléments: boucle démarrée (toutes les %.0fs)", INTERVALLE_S)
