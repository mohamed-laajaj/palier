# Classes du script d’application

[English](../MODULES.md) · [Accueil](README.md) · [Guide du moteur](REACTIVITY.txt) · [Erreurs applicatives](ERRORS.md)

Palier exécute `app.py` dans un module privé à chaque montage. Le bloc `if __name__ == "__main__":` en tête de script s’exécute sans remplacer le `__main__` du worker. Les classes et fonctions référencent le module privé. Palier le retire du registre à la fermeture, au rechargement ou en cas d’échec du montage.

Dans une session, ces classes se comportent comme d’habitude : instances, méthodes, `isinstance`, membres d’`Enum`, dataclasses. Elles peuvent servir d’entrées à un `@p.query` avec cache : Palier les identifie par l’objet classe, jamais par son nom, et le résultat est réutilisé dans la session qui a créé la classe.

## Limites connues

| Déclaré dans `app.py` | Résultat |
|---|---|
| Annotations différées, `ClassVar`, `InitVar`, `KW_ONLY` et `typing.get_type_hints(Report)` | Résolus dans le module du montage. |
| `pickle.dumps(Period.MONTH)` | La relecture fonctionne pendant ce montage uniquement. Pour conserver les données ou changer de processus, utilisez un module importé. |
| Une classe en entrée d’un `@p.query` avec `scope="user"` ou `scope="global"` | La requête s’exécute, mais deux sessions ne partagent jamais son résultat. Un `RuntimeWarning` nomme la requête et la classe. |

Une classe déclarée dans un module importé par le script n’a aucune de ces limites.

## Déclarer les classes partagées dans un module

Placez le module à côté d’`app.py`. Le worker l’importe une seule fois : toutes les sessions utilisent les mêmes classes.

`models.py`

```python title="models.py"
from __future__ import annotations

import dataclasses
import enum
from typing import ClassVar


class Period(enum.Enum):
    MONTH = "month"
    YEAR = "year"


@dataclasses.dataclass(frozen=True)
class Report:
    LIMIT: ClassVar[int] = 3
    period: Period = Period.MONTH
```

`app.py`

```python title="app.py"
import palier as p
from models import Period, Report

choice = p.select("Période", [period.value for period in Period])


@p.query(inputs=lambda: {"report": Report(Period(choice()))}, scope="global", ttl="5m")
def summary(report):
    return f"{report.period.value} : {Report.LIMIT} lignes"


p.text(summary)
```

`Report` a un seul champ, `period`, et `LIMIT` reste un attribut de classe. Une seconde session qui demande la même période réutilise le résultat de la première. Avec `palier run`, enregistrer `models.py` recharge l’application, comme enregistrer `app.py`.

Gardez dans `app.py` ce qui appartient à une session : états, contrôles, requêtes et vues.
