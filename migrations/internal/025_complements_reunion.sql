-- 025 — Compléments rédigés après le compte-rendu (récit complet, absents).
--
-- La table est aussi créée au démarrage par init_tables : ce fichier sert de
-- référence et aux bases gérées à la main. Idempotent.

BEGIN;

CREATE TABLE IF NOT EXISTS complements_reunion (
    id          SERIAL PRIMARY KEY,
    audio_id    UUID        NOT NULL REFERENCES user_audio_files(id) ON DELETE CASCADE,
    travail     VARCHAR(20) NOT NULL,
    statut      VARCHAR(20) NOT NULL,
    essais      INTEGER     NOT NULL,
    jeton       VARCHAR(32),
    demande_le  TIMESTAMPTZ NOT NULL,
    pas_avant   TIMESTAMPTZ NOT NULL,
    maj_le      TIMESTAMPTZ NOT NULL,
    CONSTRAINT uq_complement_audio_travail UNIQUE (audio_id, travail)
);

COMMIT;
