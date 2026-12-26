// Règle des titres de commit : `type(scope): description`, 100 caractères au plus.
// Lue par la CI (lint-commits). Le hook local scripts/verifie_titre_commit.py en reprend l'essentiel.
import { readFileSync } from 'node:fs';

// Titres antérieurs à la règle, déjà dans l'historique de `beta`. Liste close : ne rien y ajouter.
const titresAnciens = new Set(
  readFileSync(new URL('./.github/titres-anterieurs-a-la-regle.txt', import.meta.url), 'utf8')
    .split('\n')
    .filter(Boolean),
);

export default {
  extends: ['@commitlint/config-conventional'],
  rules: { 'header-max-length': [2, 'always', 100] },
  ignores: [(message) => titresAnciens.has(message.trim())],
};
