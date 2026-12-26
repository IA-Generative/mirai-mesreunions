# Contribuer

Installer une fois les contrôles locaux : `pre-commit install`. Ils refusent un secret ou un titre de commit que la CI refuserait.

## Commits
- Titre : `type(scope): description`, **100 caractères au plus**, préfixe compris. Viser 72.
- Types : `feat`, `fix`, `docs`, `style`, `refactor`, `perf`, `test`, `build`, `ci`, `chore`, `revert`.
- Le détail va dans le corps du message, pas dans le titre.

## Pull requests
- Le titre suit la même règle que celui d'un commit.
- Une PR porte un seul sujet et vise `beta`. Si sa description demande plusieurs titres sans rapport, la découper.
- `beta` rejoint `main` souvent, par une PR fusionnée avec « Create a merge commit » : ni squash, ni rebase.
