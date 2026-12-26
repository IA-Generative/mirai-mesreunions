"""Construction des adresses des services internes.

Un identifiant venu d'un client ne doit désigner qu'un segment de chemin. Les
paramètres passent toujours par ``params=`` ou ``json=``, jamais dans le chemin.
"""

from __future__ import annotations

import re

_SEGMENT = re.compile(r"[A-Za-z0-9_.\-]+")
_PATH = re.compile(r"/[A-Za-z0-9_.\-/]*")


class InvalidInternalPath(ValueError):
    """Chemin ou identifiant refusé avant tout appel réseau."""


def is_safe_segment(value) -> bool:
    text = str(value)
    return bool(_SEGMENT.fullmatch(text)) and text not in {".", ".."}


def path_segment(value) -> str:
    """Rend ``value`` s'il tient dans un seul segment de chemin, sinon lève."""
    if not is_safe_segment(value):
        raise InvalidInternalPath("identifiant invalide")
    return str(value)


def internal_url(base: str, path: str) -> str:
    """Assemble l'adresse d'un appel interne après contrôle du chemin."""
    if not _PATH.fullmatch(path) or any(s in {".", ".."} for s in path.split("/")):
        raise InvalidInternalPath("chemin interne invalide")
    return f"{base.rstrip('/')}{path}"


def reject_unsafe_route_ids(app) -> None:
    """Répond 404 quand un identifiant de route n'est pas un segment simple.

    Les fichiers statiques sont exclus : leur paramètre est un vrai chemin.
    """
    from flask import jsonify, request

    @app.before_request
    def _check_route_ids():
        if (request.endpoint or "").rsplit(".", 1)[-1] == "static":
            return None
        for value in (request.view_args or {}).values():
            if not is_safe_segment(value):
                return jsonify({"error": "not_found"}), 404
        return None
