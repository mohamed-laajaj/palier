"""A sync read cannot consume a quote invalidated while its panel was suspended."""

import pytest
from test_command_snapshot import SHOP, button, change, click, receipts

pytest_plugins = ("test_command_snapshot",)


@pytest.mark.parametrize("price", ["local", "p.derived(lambda: local() + 0)"], ids=["query", "derived"])
def test_synchronous_receipt_uses_only_a_current_retained_quote(mount, shop, price):
    app, ops = mount(SHOP + f"""
selected = {{}}
@p.command
def pay(plan):
    receipt(plan, selected["quote"]())
def prices():
    @p.query(inputs={{"plan": plan}})
    async def local(plan):
        shop.reads.append(plan)
        return shop.prices[plan]
    selected["quote"] = {price}
    p.text(selected["quote"])
    @p.command(invalidates=[local])
    async def reprice():
        await shop.command.wait()
        shop.prices["Silver"] = 40
    p.button("Update", command=reprice, key="update")
def orders():
    p.button("Book", command=pay, args=(plan,), key="book")
p.navigation({{"Prices": prices, "Orders": orders}}, keep_alive=True)
""")
    app.settle()
    change(app, "page", 1)
    click(app, "clean")
    assert receipts(shop) == ["Silver / 25"]
    change(app, "page", 0)
    shop.command.release.clear()
    click(app, "new tariff", "update")
    assert shop.command.entered.wait(3)
    change(app, "page", 1)
    shop.command.release.set()
    app.settle()
    click(app, "after invalidation")
    assert receipts(shop) == ["Silver / 25"] and button(ops)["error"]
    assert shop.reads == ["Silver"]
    change(app, "page", 0)
    app.settle()
    change(app, "page", 1)
    click(app, "current again")
    assert receipts(shop) == ["Silver / 25", "Silver / 40"]
