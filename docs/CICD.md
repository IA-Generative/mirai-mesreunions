# Livraison : bêta, previews et versions

| Je veux… | Je fais | Ce qui se passe |
|---|---|---|
| livrer sur la bêta | fusionner une PR dans `beta` | l'image `beta-<sha8>` est publiée, Argo CD la déploie |
| essayer une PR | poser le label `beta-preview` sur une PR vers `beta` | un environnement jetable est créé, suivi à chaque commit, retiré à la fermeture ou au retrait du label |
| publier une version | fusionner dans `main`, puis fusionner la PR de version | tag `vX.Y.Z`, image à ce numéro, attestée |

L'image est `ghcr.io/ia-generative/mirai-mesreunions`. Elle dit son commit sur `/__version__`.

## Migrations SQL : avant la fusion

Le déploiement n'applique **pas** `migrations/`. Une PR qui ajoute une colonne demande d'appliquer
son script à la base **avant** d'être fusionnée dans `beta` : sinon les nouveaux pods échouent sur
la colonne absente.

## Ce que couvre le déploiement

Le chart [`deploy/helm/mesreunions`](../deploy/helm/mesreunions) décrit la zone interne. Bases, secrets,
Ingress, politiques réseau et autoscalers sont posés à part. La **zone externe** (dépôt mobile,
antivirus, normalisation) n'est pas suivie par Argo CD : elle se déploie toujours avec
`deploy/scripts/`.

Les valeurs de l'environnement et la configuration d'Argo CD sont dans le dépôt de déploiement,
privé : aucune adresse réelle ici.

## Ce que montre une preview

Les écrans, avec une base vide et une connexion réelle. Pas d'envoi depuis le téléphone, pas de
transcription, pas d'import vidéo, pas de modèle de langage, pas de recherche plein texte. Une PR
venue d'un fork n'a pas de preview.

## Pipeline de PR

Les workflows appellent ceux de [`dnum-mi/fabnum-cicd`](https://github.com/dnum-mi/fabnum-cicd) à un tag
exact, que Renovate monte par PR. Les scans Trivy sont des rapports : ils ne bloquent pas encore.
