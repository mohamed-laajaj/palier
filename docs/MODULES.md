# Classes in the app script

[Français](fr/MODULES.md) · [Reactive guide](REACTIVITY.txt) · [Application errors](ERRORS.md)

Palier runs `app.py` in a private module for each mount. A top-level `if __name__ == "__main__":` block runs without replacing the worker's `__main__`. Classes and functions refer to the private module, which Palier unregisters when the session closes, reloads or fails to mount.

Inside one session these classes behave as usual: instances, methods, `isinstance`, `Enum` members, dataclasses. They can be inputs of a cached `@p.query`: Palier identifies them by the class object, never by its name, so the result is reused in the session that created the class.

## Known limits

| Declared in `app.py` | Result |
|---|---|
| Postponed annotations, `ClassVar`, `InitVar`, `KW_ONLY` and `typing.get_type_hints(Report)` | Resolved in that mount's module. |
| `pickle.dumps(Period.MONTH)` | Round trips within the live mount only. Use an imported module for persistent data or other processes. |
| A class used as an input of `@p.query` with `scope="user"` or `scope="global"` | The query runs, but two sessions never share its result. A `RuntimeWarning` names the query and the class. |

A class declared in a module that the script imports has none of these limits.

## Declare shared classes in a module

Put the module next to `app.py`. The worker imports it once, so every session uses the same classes.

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

choice = p.select("Period", [period.value for period in Period])


@p.query(inputs=lambda: {"report": Report(Period(choice()))}, scope="global", ttl="5m")
def summary(report):
    return f"{report.period.value}: {Report.LIMIT} rows"


p.text(summary)
```

`Report` has one field, `period`, and `LIMIT` stays a class attribute. A second session that asks for the same period reuses the result of the first. With `palier run`, saving `models.py` reloads the app as saving `app.py` does.

Keep in `app.py` what belongs to one session: states, controls, queries and views.
