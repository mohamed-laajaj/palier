"""Async checkout must not issue a receipt using another selection's quote."""

import asyncio
import sys
from threading import Event
from types import SimpleNamespace

import pytest
from palier.ui.session import ReactiveSession
from palier.user import UserContext
from test_chat_actions import _cards, _decide
from test_chat_foundations import _events, _request


class Gate:
    """Keep the request or the command in flight until the test releases it."""

    def __init__(self):
        self.entered = Event()
        self.release = Event()
        self.release.set()

    async def wait(self):
        if not self.release.is_set():
            self.entered.set()
            assert await asyncio.to_thread(self.release.wait, 5)


@pytest.fixture
def shop(tmp_path, monkeypatch):
    store = SimpleNamespace(
        prices={"Silver": 25, "Gold": 75}, reads=[], receipts=tmp_path / "receipts.txt",
        query=Gate(), command=Gate(), ttl=0, swr=0,
    )
    store.receipts.touch()
    monkeypatch.setitem(sys.modules, "_quote_shop", store)
    yield store
    store.query.release.set()
    store.command.release.set()


SHOP = """
import palier as p
import _quote_shop as shop
plan = p.select("Plan", list(shop.prices), key="plan")

@p.query(inputs={"plan": plan}, ttl=shop.ttl, stale_while_revalidate=shop.swr)
async def quote(plan):
    shop.reads.append(plan)
    await shop.query.wait()
    return shop.prices[plan]

def receipt(selected, amount):
    with shop.receipts.open("a", encoding="utf-8") as out:
        print(selected, amount, sep=" / ", file=out)

@p.command
async def book(selected, amount=None):
    await shop.command.wait()
    receipt(selected, quote() if amount is None else amount)

def checkout():
    p.button("Book", command=book, args=(plan,), key="book")
"""

PANEL = """
show = p.toggle("Show quote", value=True, key="show")
@p.view
def panel():
    if show():
        p.text(quote)
"""

CHAIN = """
@p.query(inputs={"amount": quote})
async def total(amount):
    return f"total({amount})"

@p.command
async def pay(selected):
    receipt(selected, total())
p.button("Pay", command=pay, args=(plan,), key="book")
"""


def change(app, key, value):
    app.update(app.prepare({"k:" + key: value}))


def click(app, intent, key="book"):
    app.update(app.prepare({"k:" + key: True}, intent=intent))


def receipts(shop):
    return shop.receipts.read_text(encoding="utf-8").splitlines()


def button(ops):
    return next(op["props"] for op in reversed(ops) if op.get("id") == "k:book" and op["op"] == "set")


def assert_refused(ops):
    props = button(ops)
    assert "unavailable at command dispatch" in props["error"] and "args=" in props["error"]
    assert not props["pending"] and not props["disabled"]


def drain_until(app, ready):
    while not ready():
        assert app.screen.jobs.wait(3)
        app.run()


def test_hidden_quote_rejects_both_clicks_without_waking_readers(mount, shop):
    app, ops = mount(SHOP + PANEL + """
@p.query
async def unused():
    shop.reads.append("unrelated")
checkout()
""")
    app.settle()
    change(app, "show", False)
    change(app, "plan", "Gold")
    errors = []
    for intent in ("first", "second"):
        click(app, intent)
        app.settle()
        errors.append(button(ops)["error"])
    assert receipts(shop) == []
    assert errors[0] == errors[1]
    assert_refused(ops)
    assert shop.reads == ["Silver"]

    change(app, "show", True)
    app.settle()
    click(app, "after refresh")
    app.settle()
    assert receipts(shop) == ["Gold / 75"] and shop.reads == ["Silver", "Gold"]


@pytest.mark.parametrize("explicit", [False, True], ids=["visible", "hidden-bound-arg"])
def test_current_quote_survives_fresh_cache_hit(mount, shop, explicit):
    shop.ttl = 60
    bind = 'p.button("Book", command=book, args=(plan, quote), key="book")' if explicit else "checkout()"
    app, _ = mount(SHOP + PANEL + bind)
    app.settle()
    if explicit:
        change(app, "show", False)
    for selection in ("Gold", "Silver", "Gold"):
        change(app, "plan", selection)
        app.settle()
    click(app, "book cached price")
    app.settle()
    assert receipts(shop) == ["Gold / 75"] and shop.reads == ["Silver", "Gold"]


@pytest.mark.parametrize("keep_alive", [False, True], ids=["unmounted", "suspended"])
def test_checkout_on_another_page_cannot_use_previous_region(mount, shop, keep_alive):
    shop.prices = {"North": "quote:North", "South": "quote:South"}
    app, ops = mount(SHOP + f"""
p.navigation({{"Quote": lambda: p.text(quote), "Checkout": checkout}}, keep_alive={keep_alive!r})
""")
    app.settle()
    change(app, "page", 1)
    change(app, "plan", "South")
    click(app, "hidden")
    app.settle()
    assert receipts(shop) == []
    assert_refused(ops)
    change(app, "page", 0)
    app.settle()
    change(app, "page", 1)
    click(app, "current")
    app.settle()
    assert receipts(shop) == ["South / quote:South"]


def test_hidden_query_chain_rejects_a_total_from_old_inputs(mount, shop):
    app, ops = mount(SHOP + CHAIN + PANEL.replace("p.text(quote)", "p.text(total)"))
    app.settle()
    change(app, "show", False)
    change(app, "plan", "Gold")
    click(app, "stale total")
    app.settle()
    assert receipts(shop) == []
    assert_refused(ops)
    change(app, "show", True)
    app.settle()
    click(app, "current total")
    app.settle()
    assert receipts(shop) == ["Gold / total(75)"]


def test_invalidated_hidden_quote_is_not_current_even_for_the_same_input(mount, shop):
    shop.ttl = 60
    app, ops = mount(SHOP + PANEL + """
@p.command(invalidates=[quote])
def reprice():
    shop.prices["Silver"] = 40
p.button("Reprice", command=reprice, key="reprice")
checkout()
""")
    app.settle()
    change(app, "show", False)
    click(app, "change price", "reprice")
    click(app, "old revision")
    app.settle()
    assert receipts(shop) == [] and shop.reads == ["Silver"]
    assert_refused(ops)
    change(app, "show", True)
    app.settle()
    click(app, "new revision")
    app.settle()
    assert receipts(shop) == ["Silver / 40"]


def test_never_requested_quote_is_not_loaded_by_the_command(mount, shop):
    app, ops = mount(SHOP + "checkout()")
    click(app, "cold")
    app.settle()
    assert receipts(shop) == [] and shop.reads == []
    assert_refused(ops)


def test_late_result_is_valid_only_for_the_next_click_even_without_a_view(mount, shop):
    shop.query.release.clear()
    shop.command.release.clear()
    app, ops = mount(SHOP + PANEL + "checkout()")
    assert shop.query.entered.wait(3)
    change(app, "show", False)
    click(app, "pending at dispatch")
    assert shop.command.entered.wait(3)
    shop.query.release.set()
    assert app.screen.jobs.wait(3)
    app.run()  # Publish the quote with no view, before the command reads it.
    shop.command.release.set()
    app.settle()
    assert receipts(shop) == []
    assert_refused(ops)
    click(app, "ready at dispatch")
    app.settle()
    assert receipts(shop) == ["Silver / 25"] and shop.reads == ["Silver"]


@pytest.mark.parametrize("hide", [False, True], ids=["new-price-published", "hidden-request-invalidated"])
def test_input_change_after_click_cannot_replace_or_revoke_a_valid_quote(mount, shop, hide):
    app, ops = mount(SHOP + PANEL + "checkout()")
    app.settle()
    change(app, "plan", "Gold")
    app.settle()
    if hide:
        change(app, "show", False)
    shop.command.release.clear()
    click(app, "capture Gold")
    assert shop.command.entered.wait(3)
    ops.clear()
    change(app, "plan", "Silver")
    if not hide:
        drain_until(app, lambda: any(op.get("props", {}).get("body") == "25" for op in ops))
    shop.command.release.set()
    app.settle()
    assert receipts(shop) == ["Gold / 75"]


def test_hidden_round_trip_to_a_cached_input_is_recoverable_without_another_query(mount, shop):
    shop.ttl = 60
    app, ops = mount(SHOP + PANEL + "checkout()")
    app.settle()
    change(app, "show", False)
    change(app, "plan", "Gold")
    change(app, "plan", "Silver")
    click(app, "unvalidated round trip")
    app.settle()
    before = receipts(shop)
    if before:
        assert before == ["Silver / 25"]
    else:
        assert_refused(ops)
    change(app, "show", True)
    click(app, "validated cache")
    app.settle()
    assert receipts(shop) == before + ["Silver / 25"] and shop.reads == ["Silver"]


def test_completed_child_ticket_cannot_certify_a_stale_parent_quote(mount, shop):
    shop.swr = 60
    app, ops = mount(SHOP + CHAIN + "p.text(total)")
    app.settle()
    change(app, "plan", "Gold")
    app.settle()
    ops.clear()
    shop.prices["Silver"] = 40
    shop.query.release.clear()
    change(app, "plan", "Silver")
    assert shop.query.entered.wait(3)
    drain_until(app, lambda: any(
        op.get("props", {}).get("body") == "total(25)" and op["props"].get("_stale") for op in ops
    ))
    click(app, "stale parent")
    drain_until(app, lambda: not button(ops)["pending"])
    assert receipts(shop) == []
    assert_refused(ops)
    shop.query.release.set()
    app.settle()
    click(app, "revalidated parent")
    app.settle()
    assert receipts(shop) == ["Silver / total(40)"]


def test_sync_checkout_still_requests_then_reads_the_current_hidden_quote(mount, shop):
    app, ops = mount(SHOP + PANEL + """
@p.command
def pay(selected):
    receipt(selected, quote())
p.button("Book", command=pay, args=(plan,), key="book")
""")
    app.settle()
    change(app, "show", False)
    change(app, "plan", "Gold")
    click(app, "request")
    app.settle()
    assert receipts(shop) == [] and "pending" in button(ops)["error"]
    click(app, "ready")
    app.settle()
    assert receipts(shop) == ["Gold / 75"]


def test_confirmed_chat_proposal_validates_the_quote_at_confirmation(mount, shop):
    app, ops = mount(SHOP + PANEL + """
bot = p.chat(key="assistant")
@bot.on_message(capture={"selected": plan})
def offer(turn, selected):
    return turn.propose("Book", command=book, args=(selected,))
""")
    app.settle()
    change(app, "show", False)
    change(app, "plan", "Gold")
    _request(app, text="offer")
    _decide(app, _cards(ops)[-1])
    assert receipts(shop) == []
    assert [event["status"] for event in _events(ops) if event["op"] == "chat_decision"] == ["running", "failed"]
    _request(app, text="offer again")
    change(app, "show", True)
    app.settle()
    _decide(app, _cards(ops)[-1])
    assert receipts(shop) == ["Gold / 75"]


def test_suspended_query_chain_defers_a_refresh_but_keeps_an_already_accepted_read(mount, shop):
    app, ops = mount(SHOP + """
selection = {}
@p.command
async def purchase(selected, item="total"):
    await shop.command.wait()
    receipt(selected, selection[item]())

def prices():
    @p.query(inputs={"plan": plan})
    async def local_quote(plan):
        return shop.prices[plan]
    @p.query(inputs={"amount": local_quote})
    async def total(amount):
        return amount
    @p.query
    async def delivery():
        return "delivery:5"
    selection["total"] = total
    selection["delivery"] = delivery
    p.text(total)
    p.text(delivery)
    @p.command(invalidates=[local_quote])
    async def reprice():
        await shop.command.wait()
        shop.prices["Silver"] = 40
    p.button("Reprice", command=reprice, key="reprice")
    p.button("Book", command=purchase, args=(plan,), key="at-quote")

def orders():
    p.button("Book", command=purchase, args=(plan,), key="book")
    p.button("Delivery", command=purchase, args=(plan, "delivery"), key="delivery")
p.navigation({"Prices": prices, "Orders": orders}, keep_alive=True)
""")
    app.settle()
    change(app, "page", 1)
    click(app, "still current")
    app.settle()
    assert receipts(shop) == ["Silver / 25"]
    change(app, "page", 0)
    shop.command.release.clear()
    click(app, "reprice", "reprice")
    assert shop.command.entered.wait(3)
    change(app, "page", 1)
    shop.command.release.set()
    app.settle()
    click(app, "deferred refresh")
    app.settle()
    assert receipts(shop) == ["Silver / 25"] and shop.prices["Silver"] == 40
    assert_refused(ops)
    click(app, "unrelated retained read", "delivery")
    app.settle()
    assert receipts(shop) == ["Silver / 25", "Silver / delivery:5"]

    change(app, "page", 0)
    app.settle()
    shop.command.entered.clear()
    shop.command.release.clear()
    click(app, "fresh at dispatch", "at-quote")
    assert shop.command.entered.wait(3)
    change(app, "page", 1)
    shop.command.release.set()
    app.settle()
    assert receipts(shop) == ["Silver / 25", "Silver / delivery:5", "Silver / 40"]


def test_two_buyers_keep_their_own_receipt_across_a_read_interruption(mount, shop):
    first, _ = mount(SHOP + PANEL + """
@p.command
async def purchase(ctx, selected):
    await shop.command.wait()
    receipt(f"{ctx.user.id} / {selected}", quote())
p.button("Book", command=purchase, args=(plan,), key="book")
""", user=UserContext(True, "buyer-a"))
    second_ops = []
    second = ReactiveSession(first.program, second_ops.append, user=UserContext(True, "buyer-b"))
    try:
        second.run()
        second.settle()
        first.settle()
        change(first, "plan", "Gold")
        first.settle()
        shop.command.release.clear()
        click(first, "book")
        assert shop.command.entered.wait(3)

        shop.query.release.clear()
        change(first, "plan", "Silver")
        assert shop.query.entered.wait(3)
        first.pause()
        assert first.paused
        shop.query.release.set()
        first.resume({})
        shop.command.release.set()
        first.settle()
        assert receipts(shop) == ["buyer-a / Gold / 75"]

        change(second, "show", False)
        change(second, "plan", "Gold")
        click(second, "book")
        second.settle()
        assert receipts(shop) == ["buyer-a / Gold / 75"]
        assert_refused(second_ops)
        change(second, "show", True)
        second.settle()
        click(second, "book current")
        second.settle()
        assert receipts(shop) == ["buyer-a / Gold / 75", "buyer-b / Gold / 75"]
    finally:
        second.close()


def test_aborted_input_change_cannot_leave_another_selections_quote_active(mount, shop):
    # An option that cannot be rendered aborts the commit after the cached Gold
    # request has already replaced the active ticket. The screen stays on Silver.
    shop.ttl, shop.broken = 60, False
    app, ops = mount(SHOP + """
class Zone:
    def __str__(self):
        if shop.broken:
            raise TypeError("detached option")
        return "north"
north = Zone()
zone = p.state(north)
p.select("Zone", lambda: [north] if quote() == 25 else ["south"], bind=zone, key="zone")
p.text(quote)
checkout()
""")
    app.settle()
    for selection in ("Gold", "Silver"):
        change(app, "plan", selection)
        app.settle()
    shop.broken = True
    with pytest.raises(TypeError, match="detached option"):
        change(app, "plan", "Gold")
    shop.broken = False
    click(app, "after the aborted change")
    app.settle()
    assert receipts(shop) in ([], ["Silver / 25"])
    if not receipts(shop):
        assert_refused(ops)
    change(app, "plan", "Gold")
    app.settle()
    before = receipts(shop)
    click(app, "after a committed change")
    app.settle()
    assert receipts(shop) == before + ["Gold / 75"]
