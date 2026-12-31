# Application errors

[Français](fr/ERRORS.md)

An exception message can contain a customer name, a query or a file path. Palier never sends it to a browser. The rest of the page keeps working.

| What fails | What the visitor reads |
|---|---|
| The script, a view, a formula, a read or a chat block | "This content could not be loaded." |
| A command | "Command failed." |
| A command that ends with a `TimeoutError` or a `ConnectionError` | "Outcome unknown." The write may have gone through: check before you try again. |
| A chat answer | The answer is marked as failed. |

Each message ends with a reference that the visitor can send you, such as `Reference: E-1A65032E`. [Find the cause](#find-the-cause) explains where to look it up.

`query.error` holds the same fixed text and reference, so you can place it on the page. A few refusals come from Palier itself, such as a command that reads a query before it is ready. They keep their own wording, which never includes a value, and have no reference.

## Tell the visitor why

An exception is for you. When the visitor can act on a refusal, return it from the command and display the result:

```python
import palier as p

stock = p.state(1)

@p.command
def order():
    if not stock():
        return "error", "Sold out. Choose another item."
    stock.set(stock() - 1)
    return "success", "Order accepted."

p.button("Order", command=order)

@p.view
def outcome():
    if result := order.result():
        tone, message = result
        p.callout(message, tone=tone)
```

A returned refusal is a completed command. State changes are kept and the reads listed in `invalidates=` run again, so check before you write. In the [reservations example](../examples/reactive/reservations.py), a SQLite constraint decides who gets the seat and the command turns that conflict into a message.

A formula that catches the failure of an asynchronous read receives the fixed text too. The original exception is its `__cause__`. Use its type to choose a message, and do not display its text.

## Find the cause

Search the output of `palier run` for the reference:

```text
palier: E-1A65032E ValueError at app.py:7 in load, called at app.py:14 in rows
```

The reference names a place in your code, not a visitor or a moment. Two visitors who quote the same one met the same failure. It survives a restart, and changes when you move the lines it points to.

A failure shown by several elements is written and counted once. If it comes back, its line is written again after a minute at the earliest, with the number of repeats. Each worker applies this limit on its own.

For an alert, watch the counter in `/metrics`: `app_errors` in JSON, `palier_app_errors_total` in Prometheus format. It counts every failure since the server started, including the repeats that are not written. An exception that your code catches, a read replaced by newer inputs and a cancelled request are not failures.

If the worker fails to read a remote table page, the table shows the journal reference next to the retry button. A network interruption or a failed download may leave the browser without a reference.

### What the journal contains

A line holds exception types, file names relative to the import folder, line numbers and function names. It has no message, no value and no absolute path. File and function names still describe your application, so restrict access to the journal as you do for the source code. Palier does not filter what your own code prints or logs.

### See the full traceback

Run `palier run --inspect app.py`. The traceback of each failure is printed in your terminal, not on the page. It can contain data: do not use `--inspect` for a service whose output is collected.

`palier export html` stops when a formula, a read or the script fails. It names the cause in the terminal and writes no report. A report that displays `query.error` is written, and the line for its reference is in the terminal.
