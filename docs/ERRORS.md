# Application errors

[Français](fr/ERRORS.md)

An exception message can contain a customer name, a query or a file path. Palier never sends it to a browser. The rest of the page keeps working.

| What fails | What the visitor reads |
|---|---|
| The script, a view, a formula, a read or a chat block | "This content could not be loaded." |
| A command | "Command failed." |
| A command that ends with a `TimeoutError` or a `ConnectionError` | "Outcome unknown." The write may have gone through: check before you try again. |
| A chat answer | The answer is marked as failed. |

`query.error` holds the same fixed text, so you can place it on the page. A few refusals come from Palier itself, such as a command that reads a query before it is ready. They keep their own wording, which never includes a value.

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

Run `palier run --inspect app.py`. The full traceback is printed in your terminal, not on the page. It can contain data: do not use `--inspect` for a service whose output is collected.

`palier export html` stops when a formula, a read or the script fails. It names the cause in the terminal and writes no report.
