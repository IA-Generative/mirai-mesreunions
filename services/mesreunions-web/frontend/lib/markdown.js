// Seul point de l'application qui transforme du Markdown en HTML.
//
// Le texte vient de modèles, de transcriptions ou de documents : marked laisse
// passer le HTML brut, le résultat est donc toujours nettoyé avant affichage.
// Ne pas appeler marked ailleurs.

import { marked } from 'marked';
import DOMPurify from 'dompurify';

const REGLES = {
  USE_PROFILES: { html: true },
  // Pas d'image : une adresse distante suffirait à faire sortir des données.
  FORBID_TAGS: ['style', 'form', 'button', 'textarea', 'select',
    'img', 'picture', 'source', 'audio', 'video'],
  // Les clics de l'application sont branchés sur id, class et data-*.
  FORBID_ATTR: ['style', 'id', 'class', 'name', 'background'],
  ALLOW_DATA_ATTR: false,
};

export function markdownVersHtml(texte) {
  // Sans DOM utilisable, DOMPurify rendrait le texte tel quel.
  if (!DOMPurify.isSupported) throw new Error('nettoyage HTML indisponible');
  return DOMPurify.sanitize(marked.parse(String(texte || '')), REGLES);
}
