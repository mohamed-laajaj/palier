"""Run twice, in separate isolated interpreters with only the base wheel installed."""

import sys
from pathlib import Path

from palier import chat_adapters
from palier.ui.session import Program, ReactiveSession

APP = """from pathlib import Path
import palier as p

path = Path(__file__)
bot = p.chat(key="bot", store=p.chat_store(path.with_suffix(".sqlite3")))

@p.command
def save(ctx):
    with path.with_suffix(".writes").open("a") as out:
        print(ctx.intent_id, file=out)

@bot.on_message()
def answer(turn):
    yield "Local response"
    yield turn.propose("Apply", command=save)
"""


def check(restart: bool) -> None:
    assert not chat_adapters.openai_messages([])
    script = Path.cwd() / "chat_app.py"
    if not restart:
        script.write_text(APP, encoding="utf-8")
    events = []
    app = ReactiveSession(Program.load(script), events.append)
    try:
        app.run()
        chat = app.screen.chat.chats["k:bot"]

        def request(action, **params):
            data = {"action": action, "conversation": chat.id, **params}
            app.update(app.prepare({"k:bot": data}, intent=action))
            app.settle()

        if not restart:
            request("send", text="Hello")
        assert "".join(chat.exchange.content) == "Local response"
        receipt, = chat.exchange.actions.values()
        if restart:
            assert receipt.status == "done" and receipt.pending is None
            try:
                request("confirm", run=chat.exchange.run, proposal_id=receipt.proposal_id)
            except ValueError:
                pass
            else:
                raise AssertionError("Replayed a historical receipt")
        else:
            request("confirm", run=chat.exchange.run, proposal_id=receipt.proposal_id)
            assert receipt.status == "done"
        assert script.with_suffix(".writes").read_text().splitlines() == [receipt.proposal_id]
    finally:
        app.close()


if __name__ == "__main__":
    check(sys.argv[1] == "restart")
