# Compatibilité, versions et prise en charge

[English](../COMPATIBILITY.md) · [Accueil](README.md) · [Migration](MIGRATION.md) · [Exploitation](OPERATIONS.md) · [Limites de confiance](THREAT_MODEL.md)

Cette page sépare deux choses :

- **Déclaré aujourd’hui** : ce que le dépôt et ses paquets annoncent déjà.
- **Proposé** : une politique pour la ligne 1.x que le mainteneur **n’a pas adoptée**. N’y voyez pas un engagement.

Rien ici ne constitue une garantie ni un niveau de service. La [licence Apache 2.0](../../LICENSE) s’applique, y compris son exclusion de garantie et de responsabilité.

## Déclaré aujourd’hui

### Python et dépendances

Palier demande Python 3.11 ou plus récent. Les versions minimales déclarées sont :

| Installation | Minimum |
|---|---|
| `palier` | `pyarrow>=26.0.1` |
| `palier[data]` | `polars>=1` |
| `palier[duckdb]`, `palier[remote]` | `polars>=1`, `duckdb>=1.5` |
| `palier[postgres]` | `polars>=1`, `asyncpg>=0.29` |
| `palier[bigquery]` | `polars>=1`, `google-cloud-bigquery>=3.35` |
| `palier[bigquery-storage]` | `polars>=1`, `google-cloud-bigquery[bqstorage]>=3.47` |
| `palier[plotly]` | `plotly>=5` |

La CI vérifie aussi un [profil minimal et un profil courant](DEPENDENCIES.md) sur Linux.

### Vérification des types

Le paquet fournit ses annotations de types (`py.typed`). Sur un jeu local, `distinct(column)` renvoie une liste pour des données statiques ou dans un calcul dérivé, et un `Derived` pour des données réactives hors de ce calcul. Un entrepôt SQL renvoie un `Derived`. Passez directement le résultat à `p.select`. Pour une lecture ponctuelle hors calcul, distinguez les deux cas : `values = result.peek() if isinstance(result, p.Derived) else result`. Attendez que le résultat soit disponible avant d’appeler `peek()` : la requête SQL peut encore être en cours. Au montage, passez la valeur dérivée au widget plutôt que de la lire une fois.

Si le fournisseur de données renvoie `Any` ou `Unknown` (par exemple une table PyArrow sans annotations), la résolution des surcharges de `p.data` peut masquer une faute de paramètre en aval. Pour une entrée en mémoire non typée, acceptez-la dans une fonction dont le paramètre est annoté `object` avant d’appeler `p.data`.

### Plateformes

- Paquets binaires : macOS sur Apple silicon, Windows x86-64, Linux x86-64 (`manylinux_2_28`, glibc 2.28 ou plus récente).
- Ailleurs : compiler depuis les sources avec Rust. Aucun wheel n’est publié pour Linux sur ARM, musl ou les Mac Intel.
- Le workflow d’intégration continue est configuré pour Python 3.11 sous Ubuntu, macOS et Windows, avec des parcours Chromium et WebKit sous Linux. Cela décrit sa configuration, pas son résultat pour une version donnée. Firefox ne fait pas partie de ces parcours.
- La prise en charge de BigQuery est testée avec un SDK simulé, pas sur Google Cloud. Voir [les tables distantes](REMOTE_TABLES.md#bigquery--contrat-testé-hors-ligne).

### Migration, contributions et publication

- [Migrer vers Palier](MIGRATION.md) couvre le passage de 1.0.x à 1.1.0 ainsi que les versions de développement et les prototypes antérieurs. Palier ne remplace pas directement Streamlit.
- Pour travailler sur les sources, suivez la section [Exemples disponibles dans les sources](README.md#exemples-disponibles-dans-les-sources), qui donne les commandes de contribution.
- La section 5 de la licence s’applique aux contributions : sauf mention contraire de votre part, ce que vous proposez à l’intégration est sous la même licence.
- Le signalement privé de vulnérabilités est activé sur le dépôt ; voir [SECURITY.md](../../SECURITY.md).
- Le workflow de publication est prévu pour un tag `v*` conforme à la version de `pyproject.toml`. Il exige la qualification du même commit et des distributions vérifiées avant l’étape de publication de confiance. La configuration des comptes et autorisations est externe.

### Non déclaré

Le projet ne déclare ni liste d’API stables ou expérimentales, ni règle de dépréciation, ni durée de prise en charge des versions, ni liste de mainteneurs. Ne publiez ni détail d’exploitation d’une faille, ni secret, ni donnée personnelle dans un lieu public.

## Politique 1.x proposée, non adoptée

### Ce que couvrirait la promesse

Certains éléments provisoires passent aussi par un nom stable. Quand les deux lignes s’appliqueraient, la ligne provisoire aurait la priorité : les méthodes qu’un adaptateur `p.ChatStore` doit fournir, le côté navigateur de `p.component`, les champs servis par `/metrics` et le comportement propre à BigQuery seraient tous provisoires.

| Niveau | Contenu | Règle proposée |
|---|---|---|
| Stable | `import palier as p` ; les noms de `palier.__all__` avec leurs paramètres, méthodes et attributs documentés ; les commandes `init`, `run`, `docs`, `theme` et `export html` avec leurs options documentées ; les clés `[ui]`, `[sources]` et `[warehouses]` de `palier.toml` ; les réglages d’exploitation du [guide d’exploitation](OPERATIONS.md#réglages) ; les routes `/health`, `/ready` et `/metrics` | Changement incompatible uniquement dans une version majeure |
| Provisoire | `palier.chat_adapters`, qui suit des formats tiers ; le contrat navigateur de `p.component` ; le protocole `p.ChatStore` et le schéma SQLite, sans numéro de version ; la prise en charge de BigQuery ; `palier.design` ; les noms des champs de métriques et de télémétrie | Peut changer dans une version mineure, avec une note de version |
| Interne | Tous les autres modules, dont `palier.reactive`, `palier.ui` et `palier.dataset` ; les noms commençant par `_` ; les autres routes HTTP et le protocole WebSocket ; les formats de reprise et d’échange ; la structure HTML et les classes CSS de la page ; les réglages internes | Aucune promesse de compatibilité |

La correction d’un défaut ou d’un problème de sécurité peut changer un comportement qui contredit la documentation. Les notes de version le diraient.

### Versions et dépréciation

- Les versions correctives réparent ; les mineures ajoutent sans rompre le niveau stable ; les majeures peuvent le rompre.
- Un élément stable serait déprécié dans au moins une version mineure avant son retrait dans une majeure, avec une note de version nommant le remplacement et un `DeprecationWarning` quand le code peut l’émettre.
- Un correctif de sécurité peut se passer de cette étape, avec une explication.
- Une version qui demande une action aux utilisateurs ajouterait une section à [Migration](MIGRATION.md).
- L’abandon d’une version de Python ou d’une plateforme serait annoncé une version mineure à l’avance.

### Versions prises en charge

Les correctifs iraient uniquement à la dernière version 1.x, sans rétroportage. Aucun délai de réponse ou de correction n’est promis.

### Signalement

- Défaut ordinaire : une issue sur le dépôt source, avec la version de Palier, la plateforme et une reproduction sur des données fictives.
- Sécurité : utilisez le signalement privé de vulnérabilités GitHub décrit dans [SECURITY.md](../../SECURITY.md). N’ouvrez pas d’issue publique avec des détails d’exploitation.

### Contribution

Un sujet par changement, avec un test qui échoue sans lui. Code et tests en anglais ; guides utilisateur en anglais et en français. Relecture avant intégration.

### Maintenance et transmission

Pour ne pas dépendre d’une seule personne :

1. Nommer les mainteneurs dans le dépôt.
2. Garder un second propriétaire sur le dépôt source et sur le projet PyPI.
3. Lorsque la propriété ou le dépôt change, mettre à jour l’éditeur de confiance sur PyPI (propriétaire, dépôt, fichier de workflow) avant le tag suivant.
4. Protéger les tags de publication.
5. Faire construire et vérifier les wheels au nouveau mainteneur avec le workflow d’intégration continue, qui ne publie pas, avant sa première publication.

## Décider d’une montée de version

Cette procédure vaut sans aucune des politiques ci-dessus.

1. Lisez les [notes de version](CHANGELOG.md) et [Migration](MIGRATION.md).
2. Vérifiez qu’un wheel existe pour votre plateforme et installez-le dans un environnement neuf, comme dans le [guide d’exploitation](OPERATIONS.md#installer-depuis-un-fichier-wheel), **sans encore y faire pointer `current`**.
3. Comparez les deux références d’API. Enregistrez ce script sous `compare_api.py` :

```python
import json
import sys

old, new = (json.load(open(path, encoding="utf-8"))["signatures"] for path in sys.argv[1:3])
for name in sorted(old.keys() | new.keys()):
    if old.get(name) != new.get(name):
        print(f"{name}: {old.get(name, '(absent)')} -> {new.get(name, '(absent)')}")
```

```sh
/srv/palier/current/bin/palier docs --json > current.json
/srv/palier/releases/candidate-2/bin/palier docs --json > candidate.json
python3 compare_api.py current.json candidate.json
```

Aucune sortie signifie que les signatures listées concordent. Cela ne dit rien du comportement, des attributs des classes, des commandes ni des réglages. Elle ne liste pas non plus les méthodes du protocole `p.ChatStore` : si vous avez écrit un adaptateur, lancez ses tests sur la nouvelle version.

4. Lancez vos propres tests. Exportez votre application depuis les deux environnements avec les mêmes paramètres et `--strict`, puis comparez les chiffres.
5. Gardez l’environnement précédent tant que vous pourriez devoir [revenir en arrière](OPERATIONS.md#revenir-en-arrière).

## Limites à connaître avant d’adopter

- Un script Palier est du code de confiance : il n’y a pas de bac à sable. Voir [les limites de confiance](THREAT_MODEL.md).
- Les sessions vivent dans la mémoire du serveur : un redémarrage les perd, et les instances ne les partagent pas.
- L’arrêt du serveur laisse aux commandes admises un délai limité, sans garantir la fin des écritures. Voir [Arrêter et mettre à jour](OPERATIONS.md#arrêter-et-mettre-à-jour).
- La capacité et les budgets fixes sont listés dans [Limites et quotas](OPERATIONS.md#limites-et-quotas).
