#!/usr/bin/env python3
"""Hook commit-msg : refuse tôt un titre que la CI refuserait.

Contrôle les erreurs courantes, sans dépendance. La règle complète est dans
commitlint.config.mjs, appliquée par le job lint-commits.
"""
import re
import sys

LONGUEUR_MAX = 100
TYPES = "feat|fix|docs|style|refactor|perf|test|build|ci|chore|revert"
FORME = re.compile(rf"(?:{TYPES})(?:\([^()]+\))?!?: \S.*")
# Titres écrits par git lui-même, ignorés aussi par commitlint.
AUTOMATIQUES = re.compile(r"(?:Merge |Revert |(?:fixup|squash|amend)! )")


def defauts(titre: str) -> list[str]:
    if AUTOMATIQUES.match(titre):
        return []
    trouves = []
    if not FORME.fullmatch(titre):
        trouves.append(f"forme attendue : type(scope): description — types : {TYPES.replace('|', ', ')}")
    if len(titre) > LONGUEUR_MAX:
        trouves.append(f"{len(titre)} caractères, {LONGUEUR_MAX} au plus : mettre le détail dans le corps")
    if titre.endswith("."):
        trouves.append("pas de point final")
    return trouves


def main() -> int:
    with open(sys.argv[1], encoding="utf-8") as message:
        lignes = [ligne.strip() for ligne in message if not ligne.startswith("#")]
    titre = next((ligne for ligne in lignes if ligne), "")
    trouves = defauts(titre) if titre else []  # message vide : git refuse lui-même
    for defaut in trouves:
        print(f"Titre de commit refusé — {defaut}", file=sys.stderr)
    return 1 if trouves else 0


if __name__ == "__main__":
    sys.exit(main())
