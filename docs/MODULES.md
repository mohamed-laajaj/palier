# Classes in the app script

[Français](fr/MODULES.md) · [Reactive guide](REACTIVITY.txt) · [Application errors](ERRORS.md)

Palier runs `app.py` once per session, inside a worker process that serves many sessions. The script sees `__name__ == "__main__"`, so an `if __name__ == "__main__":` block runs. The `__main__` module of the process is still the worker, and each session creates its own copy of every class the script declares. A library that finds a class through its module name looks in the wrong place.

Inside one session these classes behave as usual: instances, methods, `isinstance`, `Enum` members, dataclasses. They can be inputs of a cached `@p.query`: Palier identifies them by the class object, never by its name, so the result is reused in the session that created the class.

## Known limits

| Declared in `app.py` | Result |
|---|---|
| A dataclass with `from __future__ import annotations` and a `ClassVar`, an `InitVar` or `KW_ONLY` | The marker is not recognised. It becomes an ordinary field and no error is raised. |
| `typing.get_type_hints(Report)`, or a library that resolves annotations the same way | `NameError` |
| `pickle.dumps(Period.MONTH)`, or a library that pickles such an object | `PicklingError` |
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
