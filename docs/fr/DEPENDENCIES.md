# Choisir un environnement Python

[English](../DEPENDENCIES.md) · [Configuration](CONFIGURATION.md)

Palier exige Python 3.11 ou plus récent. Le serveur précompilé cible macOS sur Apple Silicon, Linux (manylinux x86-64 et ARM64/aarch64) et Windows sur x86-64. Les autres cibles exigent une compilation locale et ne font pas partie de cette matrice de tests.

## Ce qui est vérifié

- Les tâches principales de la CI exécutent les suites Python et Rust sur Python 3.11 pour Ubuntu x86-64, macOS Apple Silicon et Windows x86-64, ainsi que les parcours Chromium et WebKit sous Linux. L’installation de la wheel est vérifiée séparément sur les quatre cibles binaires (dont Linux ARM64).
- Deux tâches Linux exercent une sélection de parcours de données, de SDK et d’export HTML : dépendances directes minimales sur Python 3.11, versions courantes sur Python 3.13. Les deux doivent réussir pour qualifier une version.
- Le résolveur vérifie la disponibilité de wheels binaires pour le minimum de PyArrow de Python 3.11 à 3.15 sur les quatre cibles, et pour le profil minimal complet sur 3.11. Ce n’est pas un test d’exécution natif. Un interpréteur plus récent peut nécessiter des versions plus récentes des dépendances optionnelles.

## Mettre à niveau un environnement existant

- Base et scripts autonomes : utilisez au moins PyArrow 26.0.1 pour exclure les versions visées par [GHSA-9v8h-qqgm-4m35](https://github.com/advisories/GHSA-9v8h-qqgm-4m35). Retirez les contraintes incompatibles des fichiers de verrouillage et commentaires PEP 723. Palier demande à uv de résoudre ensemble le script et le minimum. Avec `--no-uv`, sans uv ou avec une dérogation explicite comme `tool.uv.override-dependencies`, vérifiez vous-même la version installée. Une dérogation peut contourner le minimum.
- Si NumPy est déjà installé, passez à la version 2.0 ou ultérieure. L’import de PyArrow 26.0.1 échoue avec NumPy 1.x même si l’installateur ne signale aucun conflit. L’installation de base n’exige pas NumPy.
- BigQuery : utilisez au moins google-cloud-bigquery 3.35. Avec 3.34.0, le client pouvait renvoyer la première page au lieu de celle demandée. L’option de stockage exige toujours au moins 3.47. Les tests de SDK utilisent des réponses locales, pas un projet cloud.
- Développement : associez NumPy 2 ou plus récent à pandas 2.2.2 ou plus récent pour la compatibilité binaire. Utilisez au moins pytest 9.0.3 (voir [GHSA-6w46-j5rx-g56g](https://github.com/advisories/GHSA-6w46-j5rx-g56g)). L’option `dev` installe aussi Hatchling pour les tests qui importent le module de construction de la wheel. Ces paquets ne sont pas requis par la base.

## Rejouer les contrôles du profil minimal

Depuis le dépôt, dans un environnement Python 3.11 vierge avec uv :

```sh
python tools/native/check_profiles.py --check-contract --check-wheels
uv pip install --only-binary=:all: -r tools/native/profiles/floor.txt
uv pip install --no-deps -e .
uv pip check
python tools/native/check_profiles.py --smoke
```

Le fichier fige les dépendances directes, pas tous les paquets transitifs. Testez BigQuery Storage à part avec `tools/native/profiles/bigquery-storage-floor.txt` : son SDK exige un minimum différent du client par défaut.
