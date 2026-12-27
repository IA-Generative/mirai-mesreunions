"""
Orchestration of the LLM-driven post-transcription steps used by the
``kevent`` backend. Each step is independent and best-effort: a failure
just leaves the corresponding output column NULL — the raw transcription
still ships.

The steps, in pipeline order:

  1. ``extract_speaker_names(text, llm, model_small)`` — small model parses
     introductions in the dialogue ("Bonjour je suis Jean") and returns a
     mapping ``{SPEAKER_NN: real_name}``. Used by the merger to substitute
     anonymous speaker tags with real names before the next steps.

  2. ``clean_oob(text, llm, model_medium)`` — medium model removes
     out-of-band content (parasitic noises transcribed as words, false
     starts, repeated greetings) without changing the meaning.

  3. ``reformulate(text, llm, model_medium)`` — medium model turns the
     verbatim into indirect-speech narrative ("Jean a dit que…, Marie
     a répondu que…").

  4. ``analyse_meeting(text, llm, model_large)`` — large model produces
     the 5-section structured JSON: actors / themes / decisions /
     gaps / recommendations.

  5. ``summarise_for_absentee(text, llm, model_medium)`` — medium model
     produces a 150-300 words self-contained debrief that someone who
     missed the meeting can read alone to be back up to speed.

Prompts live in the sibling ``prompts/`` directory so they can be edited
without touching the orchestration logic.
"""

from __future__ import annotations

import json
import logging
import os
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, Optional

from app.llm_client import LLMAuthError, LLMClient, LLMError

logger = logging.getLogger(__name__)


_PROMPTS_DIR = os.path.join(os.path.dirname(__file__), "prompts")


def _load_prompt(name: str) -> str:
    """Load a prompt template from prompts/{name}.txt. Caller substitutes {TRANSCRIPT}."""
    path = os.path.join(_PROMPTS_DIR, f"{name}.txt")
    with open(path, "r", encoding="utf-8") as f:
        return f.read()


def _render(template: str, transcript: str) -> str:
    return template.replace("{TRANSCRIPT}", transcript)


# Au-delà d'un seuil, les réécritures (glossaire, nettoyage, récit) se font par
# morceaux. Réglages :
#   LLM_REWRITE_CHUNK_THRESHOLD : longueur au-dessus de laquelle on découpe (chars)
#   LLM_REWRITE_CHUNK_SIZE       : longueur maximale d'un morceau (chars)
#   LLM_REWRITE_PARALLEL         : chunks envoyés en même temps (1 = l'un après l'autre)
#   LLM_REWRITE_TIMEOUT_S        : délai d'une demande (s)
#   LLM_REWRITE_ATTEMPTS         : demandes par chunk avant de l'abandonner
#
# Les réécritures se font SANS réflexion du modèle : mesuré le 2026-12-27 sur
# 25k chars, elle prend de 3 min à plus de 10 min (le modèle réfléchit sans
# écrire, jusqu'au délai), contre 34 s sans elle.
#
# Mesuré sur 2 h 26 de réunion (132k chars, deux étapes) : 49 s avec 12 morceaux
# de 12k, 90 s avec 6 morceaux de 25k.
_CHUNK_THRESHOLD = int(os.getenv("LLM_REWRITE_CHUNK_THRESHOLD", "15000"))
_CHUNK_SIZE      = int(os.getenv("LLM_REWRITE_CHUNK_SIZE",      "12000"))
_PARALLEL        = max(1, int(os.getenv("LLM_REWRITE_PARALLEL", "12")))
_REWRITE_TIMEOUT_S = float(os.getenv("LLM_REWRITE_TIMEOUT_S", "180"))
_REWRITE_ATTEMPTS  = max(1, int(os.getenv("LLM_REWRITE_ATTEMPTS", "2")))


def _chunk_text(text: str, size: int = _CHUNK_SIZE) -> list[str]:
    """Découpe le texte en morceaux d'au plus ``size`` chars, sans rien répéter
    ni perdre : mis bout à bout, ils redonnent le texte.

    Coupe de préférence entre deux interventions, sinon entre deux lignes, deux
    phrases ou deux mots, dans le dernier tiers du morceau. Pas de recouvrement :
    les morceaux réécrits sont mis bout à bout, il s'y retrouverait en double.
    """
    chunks: list[str] = []
    pos = 0
    while len(text) - pos > size:
        limite, plancher = pos + size, pos + size - size // 3
        fin = limite
        for seps in (("\n\n",), ("\n",), (". ", "? ", "! "), (" ",)):
            coupe = max(text.rfind(s, plancher, limite) + len(s)
                        if text.rfind(s, plancher, limite) >= 0 else -1 for s in seps)
            if coupe > 0:
                fin = coupe
                break
        chunks.append(text[pos:fin])
        pos = fin
    chunks.append(text[pos:])
    return chunks


def _recoller(morceaux: list[str], origines: list[str]) -> str:
    """Remet les morceaux bout à bout avec le séparateur du texte d'origine :
    une coupe au milieu d'une intervention ne doit pas en faire deux blocs."""
    sortie = []
    for texte, origine in zip(morceaux, origines):
        blancs = origine[len(origine.rstrip()):]
        sortie.append(texte.strip() + (blancs or " "))
    return "".join(sortie).strip()


def _run_llm_rewrite(
    transcript: str,
    llm: LLMClient,
    model: str,
    prompt_template: str,
    *,
    step_name: str,
    extra_subs: Optional[Dict[str, str]] = None,
    parallele: Optional[int] = None,
    tout_ou_rien: bool = False,
) -> Optional[str]:
    """Exécute un LLM-rewrite (glossary / oob_cleaning / reformulation)
    avec chunking automatique si le transcript dépasse le seuil.

    Pour chaque chunk : appelle llm.chat, une seconde fois s'il échoue ; puis
    garde le texte brut du chunk plutôt que de tout perdre. Renvoie la
    concaténation des sorties, dans l'ordre du texte ; None si le transcript
    est vide ou si rien n'a abouti.

    ``tout_ou_rien`` : None dès qu'un chunk manque. Pour un texte dont le brut
    n'est pas une version acceptable (le récit), pas une simple correction.
    """
    if not transcript.strip():
        return None
    extra_subs = extra_subs or {}

    def _demander(texte: str, quoi: str) -> Optional[str]:
        prompt = prompt_template.replace("{TRANSCRIPT}", texte)
        for k, v in extra_subs.items():
            prompt = prompt.replace(k, v)
        for essai in range(1, _REWRITE_ATTEMPTS + 1):
            try:
                out = llm.chat(model, [{"role": "user", "content": prompt}],
                               sans_reflexion=True, timeout=_REWRITE_TIMEOUT_S,
                               nouvel_essai=essai > 1)
                if out and out.strip():
                    return out
                cause = "réponse vide"
            except LLMAuthError as exc:
                logger.warning("%s: %s refusé : %s", step_name, quoi, exc)
                return None
            except LLMError as exc:
                cause = str(exc)
            logger.warning("%s: %s, essai %d/%d en échec : %s",
                           step_name, quoi, essai, _REWRITE_ATTEMPTS, cause)
        return None

    if len(transcript) <= _CHUNK_THRESHOLD:
        return _demander(transcript, "texte entier")

    chunks = _chunk_text(transcript)
    logger.info(
        "%s: transcript %d chars → %d chunks (size~%d)",
        step_name, len(transcript), len(chunks), _CHUNK_SIZE,
    )

    def _reecrire(i: int, ch: str) -> Optional[str]:
        return _demander(ch, f"chunk {i}/{len(chunks)}")

    # ``map`` rend les morceaux dans l'ordre du texte, quel que soit l'ordre
    # d'arrivée des réponses.
    with ThreadPoolExecutor(max_workers=min(parallele or _PARALLEL, len(chunks))) as pool:
        resultats = list(pool.map(_reecrire, range(1, len(chunks) + 1), chunks))
    manquants = [i for i, texte in enumerate(resultats, 1) if texte is None]
    if manquants:
        logger.warning("%s: %d/%d chunks manquants %s, %s", step_name,
                       len(manquants), len(chunks), manquants,
                       "résultat rejeté" if tout_ou_rien else "texte d'origine gardé")
        if tout_ou_rien or len(manquants) == len(chunks):
            return None
    return _recoller([ch if texte is None else texte
                      for texte, ch in zip(resultats, chunks)], chunks)


def extract_speaker_names(transcript: str, llm: LLMClient, model: str) -> Dict[str, str]:
    """
    Ask the LLM to map ``SPEAKER_NN`` labels to real names found in the
    transcript. Returns the mapping (possibly empty when the LLM couldn't
    detect any name with confidence). Never raises — on failure returns
    ``{}`` and the caller falls back to keeping anonymous labels.
    """
    if not transcript.strip():
        return {}
    prompt = _render(_load_prompt("speaker_names"), transcript)
    messages = [{"role": "user", "content": prompt}]
    try:
        # Avec réflexion, malgré ses 30 s à 2 min : sans elle, deux noms sur neuf
        # manquent (mesuré sur trois enregistrements le 2026-12-27).
        mapping = llm.chat_json(model, messages)
    except LLMError:
        logger.warning("speaker_names: LLM call failed, keeping anonymous labels", exc_info=True)
        return {}
    if not isinstance(mapping, dict):
        logger.warning("speaker_names: LLM did not return an object, got %r", type(mapping))
        return {}
    # Filter out garbage entries: keys must be a generic intervenant label
    # (``Intervenant_NN`` is the public form the LLM sees in the transcript,
    # ``SPEAKER_NN`` is the legacy/internal form). Values must be non-empty
    # strings. Keys are normalised to the internal ``SPEAKER_NN`` form so
    # the merger's lookup (which sees raw pyannote labels) keeps working.
    cleaned = {}
    for k, v in mapping.items():
        if not isinstance(k, str):
            continue
        if k.startswith("Intervenant_"):
            internal_key = "SPEAKER_" + k.split("_", 1)[1]
        elif k.startswith("SPEAKER_"):
            internal_key = k
        else:
            continue
        if not isinstance(v, str) or not v.strip():
            continue
        if v.strip() in (k, internal_key):
            # Model couldn't determine the name — keep the anonymous tag.
            continue
        cleaned[internal_key] = v.strip()
    logger.info("speaker_names: %d/%d labels resolved", len(cleaned), len(mapping))
    return cleaned


def apply_glossary_correction(
    transcript: str,
    llm: LLMClient,
    model: str,
    glossary_terms: list[str],
    max_terms_per_call: int = 200,
) -> Optional[str]:
    """
    Ask the LLM to fix acronyms / specialised terms in the transcript using a
    static glossary. Whisper often spells out unknown sigles phonetically
    ("deux M L F D I" instead of "2MLFDI") — this step rewrites those.

    The glossary is filtered by relevance (see `glossary_loader.filter_relevant`)
    before being embedded in the prompt so we don't burn context with
    hundreds of unrelated entries.

    Returns the corrected transcript, or None when the LLM call failed
    or there was nothing to correct (caller keeps the original).
    """
    if not transcript.strip() or not glossary_terms:
        return None
    # Deferred import so unit tests can stub out the loader independently.
    from app.glossary_loader import filter_relevant

    relevant = filter_relevant(glossary_terms, transcript, max_terms_per_call)
    if not relevant:
        logger.info("glossary_correction: no relevant terms detected, skipping LLM call")
        return None

    logger.info("glossary_correction: %d relevant terms passed to LLM", len(relevant))
    return _run_llm_rewrite(
        transcript, llm, model, _load_prompt("glossary_correction"),
        step_name="glossary_correction",
        extra_subs={"{GLOSSARY_TERMS}": "\n".join(f"- {t}" for t in relevant)},
    )


def clean_oob(transcript: str, llm: LLMClient, model: str) -> Optional[str]:
    """Retire les contenus hors-bande. Chunké automatiquement sur les
    transcriptions longues (cf _run_llm_rewrite)."""
    return _run_llm_rewrite(
        transcript, llm, model, _load_prompt("oob_cleaning"),
        step_name="oob_cleaning",
    )


def reformulate(transcript: str, llm: LLMClient, model: str,
                parallele: Optional[int] = None) -> Optional[str]:
    """Reformule en discours indirect. Chunké automatiquement sur les
    transcriptions longues (cf _run_llm_rewrite). Complet, ou None."""
    return _run_llm_rewrite(
        transcript, llm, model, _load_prompt("reformulation"),
        step_name="reformulation", parallele=parallele, tout_ou_rien=True,
    )


_SPEAKER_LABEL_RE = __import__("re").compile(r"\b(?:SPEAKER|Intervenant)_\d+\b|^\s*\*\*\s*([^*:]+?)\s*\*\*\s*:", __import__("re").MULTILINE)


def _extract_speaker_labels(speaker_tagged_text: Optional[str]) -> list[str]:
    """Extrait la liste de labels locuteurs distincts du transcript tagué.

    Renvoie [] si rien trouvé. Capture les patterns "SPEAKER_NN" (output
    pyannote brut) ET les noms après *_naming_ via le formatage Markdown
    "**Nom**: " utilisé par diarization_merger.
    """
    if not speaker_tagged_text:
        return []
    labels = set()
    for m in _SPEAKER_LABEL_RE.finditer(speaker_tagged_text):
        # Group 0 = whole match (SPEAKER_NN), group 1 = name from **X**:
        token = (m.group(1) or m.group(0)).strip()
        if token:
            labels.add(token)
    # Tri stable : noms réels d'abord, labels génériques (SPEAKER_NN /
    # Intervenant_NN) ensuite, par index numérique
    def _key(s: str):
        if s.startswith("SPEAKER_") or s.startswith("Intervenant_"):
            try: return (1, int(s.split("_", 1)[1]))
            except ValueError: return (1, 999)
        return (0, s.lower())
    return sorted(labels, key=_key)


def analyse_meeting(transcript: str, llm: LLMClient, model: str,
                    speaker_tagged_text: Optional[str] = None) -> Optional[dict]:
    """
    Ask the (large) LLM for the structured 5-section meeting analysis.

    ``speaker_tagged_text`` (optionnel) permet au LLM de distinguer
    participants_presents (ceux qui ont parlé) vs participants_cites
    (mentions textuelles). Si None ou vide, on indique au LLM que la
    diarization est indisponible — le tableau participants_presents sera
    vide et seul participants_cites sera peuplé.

    Returns the parsed dict, or None on failure (so the caller leaves the
    column NULL rather than store invalid JSON).
    """
    if not transcript.strip():
        return None
    speakers = _extract_speaker_labels(speaker_tagged_text)
    if speakers:
        hint = (
            "- Locuteurs ayant pris la parole dans cet enregistrement "
            "(diarization pyannote) : " + ", ".join(speakers) + ". "
            "Toute personne ne figurant PAS dans cette liste mais nommée "
            "dans le texte doit aller dans participants_cites, pas dans "
            "participants_presents.\n"
        )
    else:
        hint = (
            "- ⚠ Diarization indisponible pour ce transcript. Ne renvoie "
            "PAS de participants_presents (tableau vide). Liste les "
            "personnes nommées dans participants_cites uniquement, sans "
            "deviner qui a pris la parole.\n"
        )
    raw = _load_prompt("meeting_analysis").replace("{SPEAKER_HINT}", hint)
    prompt = _render(raw, transcript)
    messages = [{"role": "user", "content": prompt}]
    try:
        return llm.chat_json(model, messages)
    except LLMError:
        logger.warning("meeting_analysis: LLM call failed", exc_info=True)
        return None


# Jusqu'à 195 s mesurées sur une réunion de 2 h 26.
_ABSENTS_TIMEOUT_S = 300.0


def summarise_for_absentee(transcript: str, llm: LLMClient, model: str) -> Optional[str]:
    """
    Produce a self-contained 150-300 words debrief written for someone who
    missed the meeting. Operates on the cleanest available transcript
    (caller's choice — typically ``cleaned_text`` if available). Returns
    None on empty input or LLM failure so the caller leaves the column NULL.
    """
    if not transcript.strip():
        return None
    prompt = _render(_load_prompt("absentee_summary"), transcript)
    messages = [{"role": "user", "content": prompt}]
    try:
        # Réflexion conservée : sans elle, le résumé est prêt en quelques
        # secondes mais prête à des personnes des engagements qu'elles n'ont
        # pas pris (comparaison du 2026-12-27). Rien ne l'attend.
        return llm.chat(model, messages, timeout=_ABSENTS_TIMEOUT_S)
    except LLMError:
        logger.warning("absentee_summary: LLM call failed", exc_info=True)
        return None


_FORBIDDEN_FILENAME_CHARS_RE = __import__("re").compile(r'[\\/:<>|?*"]')


def suggest_metadata(transcript: str, llm: LLMClient, model: str) -> Optional[dict]:
    """Ask a small LLM to produce a short title + 3-5 key points in one JSON call.

    Returns ``{"title": "...", "key_points": ["...", ...]}`` on success, or
    None on any failure / unparseable response. Best-effort like the other
    steps. Single chat_json call against the small model — cheapest LLM step
    in the kevent pipeline.
    """
    if not transcript.strip():
        return None
    prompt = _render(_load_prompt("suggest_metadata"), transcript)
    try:
        out = llm.chat_json(model, [{"role": "user", "content": prompt}])
    except LLMError:
        logger.warning("suggest_metadata: LLM call failed", exc_info=True)
        return None
    if not isinstance(out, dict):
        logger.warning("suggest_metadata: LLM returned %r, expected dict", type(out))
        return None
    title = (out.get("title") or "").strip()
    # Sanitize : strip forbidden chars + length cap. Empty → "Compte-rendu"
    title = _FORBIDDEN_FILENAME_CHARS_RE.sub(" ", title)
    title = " ".join(title.split())[:80]  # collapse whitespace + cap to 80 chars
    if not title:
        title = "Compte-rendu"
    key_points = out.get("key_points") or []
    if not isinstance(key_points, list):
        key_points = []
    cleaned_points = [
        str(kp).strip() for kp in key_points
        if isinstance(kp, str) and kp.strip()
    ][:5]  # cap at 5 points to control downstream rendering
    return {"title": title, "key_points": cleaned_points}


def serialize_key_points(key_points: list[str] | None) -> Optional[str]:
    """Render the key_points list as a Markdown bullet list for DB storage.

    Returns None for empty/None input so the column stays NULL.
    """
    if not key_points:
        return None
    return "\n".join(f"- {p}" for p in key_points)


def serialize_analysis(analysis: Optional[dict]) -> Optional[str]:
    """Convert the analysis dict to a JSON string suitable for DB storage."""
    if analysis is None:
        return None
    try:
        return json.dumps(analysis, ensure_ascii=False)
    except (TypeError, ValueError):
        logger.warning("meeting_analysis: dict has non-JSON-serializable values, dropping")
        return None
