# Déploiement conteneurisé et notices tierces distribuées

[English](../DEPLOYMENT.md) · [Exploitation](OPERATIONS.md)

Ce guide documente deux contrats de distribution de Palier :

1. La sonde de disponibilité du `Dockerfile` (`PALIER_BASE_PATH` et port configuré).
2. Les notices tierces et l’inventaire par cible embarqués dans les wheels natives.

## 1. Sonde de disponibilité conteneur (`Dockerfile`)

L’image installe `/usr/local/bin/palier-entrypoint` et `/usr/local/bin/palier-healthcheck` (bibliothèque standard Python uniquement, sans `curl` ni dépendance supplémentaire).

### Configuration au lancement

- Sans arguments (`CMD []`), le point d’entrée lance :
  `palier run --host "${HOST:-0.0.0.0}" --port "${PORT:-8600}" "${APP:-app.py}"`
- En passant des arguments, ceux-ci sont transmis tels quels à `palier "$@"`, par exemple :
  `docker run -e PALIER_BASE_PATH=/reports/ <image> run --host 0.0.0.0 --port 9000 app.py`
- `HOST`, `PORT` et `APP` pilotent uniquement le lanceur du conteneur (ce ne sont pas des variables `PALIER_*`).

### Résolution de l’URL par `HEALTHCHECK`

`palier-healthcheck` interroge directement `http://<hôte>:<port><préfixe>/ready` sans passer par un proxy HTTP ambiant :

- **Préfixe** : lit `PALIER_BASE_PATH` avec la même normalisation que `palier-server` (vide ou `/` -> `/ready` ; `/reports/` ou `/reports` -> `/reports/ready`). Un préfixe invalide renvoie le code de sortie `2`.
- **Port et hôte** : utilise en priorité `--port` / `--host` lus dans `/proc/1/cmdline`, puis les valeurs par défaut de la CLI pour une commande explicite. Sans commande lisible, la sonde utilise `PORT` / `HOST`, puis les valeurs par défaut (`127.0.0.1:8600`). Les adresses génériques (`0.0.0.0`, `::`) sont sondées sur la boucle locale (`127.0.0.1`, `[::1]`).
- **Disponibilité du processus et état applicatif** : `/ready` renvoie HTTP `200` lorsque le serveur n’est pas en vidange et qu’au moins un worker Python est prêt (`503` sinon). Une erreur applicative d’un composant ne fait pas basculer `/ready`.

Remarque : vérifier `palier-healthcheck` contre un binaire `palier-server` local valide le routage et la sonde, mais ne remplace pas une construction d’image Docker lorsqu’aucun démon Docker n’est disponible.

## 2. Notices tierces et inventaire dans les wheels natives

Chaque wheel native Palier embarque le binaire `palier-server` compilé et les polices Geist (`OFL-1.1`). Pour relier les composants distribués au build verrouillé sans inclure d’outils de build ni de dépendances d’autres plateformes :

- **Fichiers de licence** (`.dist-info/licenses/`) :
  - `LICENSE` (Apache-2.0, projet Palier)
  - `server/web/fonts/OFL.txt` (SIL Open Font License 1.1, Geist et Geist Mono)
  - `python/palier/notices/THIRD_PARTY_NOTICES.txt` (attributions factuelles, texte `NOTICE.txt` d’Apache Arrow propagé, licences ISC/BSD/MIT)
- **Inventaire machine filtré par cible** (`palier/notices/third-party-inventory.json`) :
  - Produit lors de la construction de la wheel par `hatch_build.py` depuis `python/palier/notices/lock-inventory.json`, après contrôle de l’empreinte SHA-256 de `server/Cargo.lock`.
  - Recense les dépendances Rust résolues pour la cible de la wheel, sans prétendre identifier chaque symbole après optimisation (`cargo tree --edges no-build,no-dev,no-proc-macro --target <cible>`), les polices embarquées et l’empreinte SHA-256 exacte du binaire livré.
  - Exclut les scripts de build, macros procédurales, dépendances de développement et crates propres aux autres systèmes d’exploitation.

### Mise à jour et vérification de l’inventaire

```bash
python tools/native/third_party_notices.py --write
python tools/native/third_party_notices.py --check
python tools/native/third_party_notices.py --check-wheel dist/palier-*.whl
```

Ces fichiers constituent un inventaire technique factuel de provenance lié à `server/Cargo.lock` et ne constituent pas un avis juridique.
