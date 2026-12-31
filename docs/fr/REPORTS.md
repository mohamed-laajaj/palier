# Exports tabulaires et types de cellules XLSX — Palier 1.0

[English](../REPORTS.md) · [Accueil](README.md) · [Tables SQL](REMOTE_TABLES.md)

Pour une table en mémoire, l’export suit la recherche et le tri actifs, pas les lignes cochées. Pour les grilles SQL, voir [tables distantes](REMOTE_TABLES.md).

## Remplacer un rapport HTML

Pour SQL, utilisez `p.table(data.limit(5000))` sans `remote=True`, `remote="auto"` ni option de pagination automatique. `--max-table-rows` limite les lignes intégrées par table au HTML (5000 par défaut), pas la requête SQL. Pour les valeurs infinies de DuckDB `TIMESTAMP_NS`, consultez les [limites XLSX](REMOTE_TABLES.md#duckdb).

`palier export html` écrit un fichier ordinaire à côté de la destination puis le renomme. Si l’écriture échoue, l’ancien rapport reste intact. Le dossier et le rapport existant doivent être accessibles en écriture. Un lien symbolique continue de pointer vers la cible mise à jour ; les autres liens physiques ouvrent toujours l’ancien rapport.

Sur les systèmes POSIX, le remplacement conserve le propriétaire et les permissions ordinaires. Si le groupe d’origine ne peut pas être rétabli (après un déplacement depuis un dossier partagé, par exemple), le nouveau fichier peut garder le groupe par défaut du dossier **uniquement si** les permissions du groupe et des autres sont identiques, comme pour `0600` ou `0644`. Sinon l’export échoue et le rapport précédent reste intact. Choisissez un nouveau chemin de sortie ou, si cela convient, utilisez `chgrp` pour attribuer le rapport à l’un de vos groupes.

Le nouveau fichier ne reprend pas les attributs étendus ni les règles d’accès spécifiques de l’ancien. Utilisez un dossier protégé et contrôlez les permissions supplémentaires avant diffusion. Un arrêt brutal du processus peut laisser un fichier `.palier-export-*.tmp` contenant des données du rapport. Une fois tout export terminé, supprimez ces éventuels restes dans ce dossier.

## Contrat par défaut des types de cellules XLSX

Un montant comme `9007199254740993.07` est une cellule de texte, pas un nombre arrondi. Le tableau décrit le fichier et sa lecture par openpyxl, pas son affichage dans un tableur. Pour les horodatages avec fuseau, le fichier indique un décalage ou l’heure UTC, pas le nom du fuseau. Un ancien décalage comportant des secondes (par exemple `Europe/Paris` avant 1911) est écrit en UTC (`Z`) : l’instant est exact, mais le jour calendaire peut différer de l’heure locale.

| Type Arrow | Cellule OOXML (`sheet1.xml`) | `openpyxl` `data_type` / type Python | Comportement et compromis de précision |
| --- | --- | --- | --- |
| `Int8`…`Int32`, `UInt8`…`UInt32` | Numérique (`<v>`, défaut `n`) | `'n'` / `int` | Cellule numérique native exacte. |
| `Int64`, `UInt64` avec `\|v\| < 10^15` | Numérique (`<v>`, défaut `n`) | `'n'` / `int` | Exact dans la limite Excel des 15 chiffres significatifs. |
| `Int64`, `UInt64` avec `\|v\| >= 10^15` | Texte (`t="inlineStr"`) | `'s'` / `str` | Chiffres décimaux exacts (ex. `9007199254740993`, `-(2^63)`, `2^64 - 1`) au lieu d’un arrondi Excel au-delà de 15 chiffres. |
| `Float16`, `Float32`, `Float64` (finis) | Numérique (`<v>`, défaut `n`) | `'n'` / `int` ou `float` | Valeur approchée, soumise à la précision et aux bornes du tableur. |
| `Float16`, `Float32`, `Float64` (`NaN`, `±inf`) | Texte (`t="inlineStr"`) | `'s'` / `str` | Texte littéral `"NaN"`, `"inf"` ou `"-inf"` (non représentables en cellule numérique OOXML). |
| `Boolean` | Booléen (`t="b"`, `1` / `0`) | `'b'` / `bool` | Booléen Excel natif. |
| `Null` ou cellule nulle dans toute colonne | Cellule omise | `'n'` / `None` | Cellule vide en XLSX ; champ vide en CSV. |
| `Utf8`, `LargeUtf8`, `Utf8View` | Texte (`t="inlineStr"`) | `'s'` / `str` | Un `=` initial reste du texte littéral (jamais `<f>`), les espaces sont protégés (`xml:space="preserve"`), les caractères de contrôle XML sont échappés en `_xHHHH_`. |
| `Decimal128`, `Decimal256` | Texte (`t="inlineStr"`) | `'s'` / `str` | Chiffres en base 10 et échelle exacts (ex. `12.500000`, `9007199254740993.07`) sans arrondi IEEE-754. |
| `Date32` | Texte (`t="inlineStr"`) | `'s'` / `str` | ISO 8601 `AAAA-MM-JJ`, préservant les dates antérieures à 1900 (ex. `1850-06-15`) et évitant le bogue bissextile Excel du `1900-02-29`. |
| `Timestamp` (naïf, UTC, fuseau nommé) | Texte (`t="inlineStr"`) | `'s'` / `str` | ISO 8601 préservant les fractions de seconde et le décalage explicite UTC (`Z`) ou un décalage en minutes entières (`+01:00`, `+02:00`), absents des dates sérielles Excel. |
| `Time32`, `Time64` | Texte (`t="inlineStr"`) | `'s'` / `str` | Heure ISO 8601 (`09:15:30`, `23:59:59.500`). |
| `Dictionary(keys, values)` | Hérite du type de `values` | Identique à `values` | Les mêmes seuils s’appliquent aux entiers encodés ; les chaînes (`"00123"`), décimaux et dates restent texte. |
| `Binary`, `List`, `Struct` | Texte (`t="inlineStr"`) | `'s'` / `str` | Texte formaté (hexadécimal pour le binaire). Préférer le CSV ou une projection SQL explicite pour les champs imbriqués volumineux. |

## Utiliser des décimaux et dates texte dans un tableur

Les sommes et regroupements par date du tableur peuvent ignorer le texte. Choisissez une représentation adaptée avant d’utiliser les chiffres exportés.

Stratégies recommandées selon le besoin :

1. **Calculer les totaux faisant foi dans Palier.** Produire les KPI, regroupements et contrôles via `p.data(...)` ou des mesures SQL plutôt que de dépendre d’une ré-agrégation dans un classeur.
2. **Convertir explicitement à l’import.** Dans Excel ou Power Query, typer les colonnes de dates ISO `AAAA-MM-JJ` et de montants bornés à l’import, tout en laissant les identifiants et grands décimaux en texte.
3. **Convertir en `Float64` avant export uniquement si la précision flottante suffit.** Si un classeur aval exige des cellules numériques natives sur un montant borné, convertir explicitement cette colonne en `Float64` en SQL ou Polars avant `p.table(...)` en vérifiant l’arrondi admissible.

## Vérification depuis le dépôt

Avec `palier-server` compilé et `openpyxl` installé :

```sh
python -m pytest tests/test_xlsx_contract.py tests/test_xlsx_streaming.py
```
