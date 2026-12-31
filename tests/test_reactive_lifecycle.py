"""Mounted scope lifetimes and a deterministic fake async driver."""

import asyncio
import gc
import json
import weakref
from concurrent.futures import ThreadPoolExecutor

import palier as p
import pytest
from palier.reactive import Deferred, ReactiveError, Runtime, watch


def test_parent_state_survives_remount_and_cleanup_is_child_first_once():
    runtime = Runtime()
    seen = []
    with runtime.mount() as root:
        month = p.state(1)
        root.on_cleanup(lambda: seen.append("root"))
        with runtime.mount() as page:
            page.on_cleanup(lambda: seen.append("page"))
            with runtime.mount() as item:
                item.on_cleanup(lambda: seen.append("item"))
                label = p.derived(lambda: month() * 10)
                watch(label, seen.append)
    assert runtime.inspect()["subscriptions"] == 1
    page.dispose()
    page.dispose()
    month.set(2)
    assert seen == [10, "item", "page"]
    assert runtime.inspect()["subscriptions"] == runtime.inspect()["edges"] == 0
    with pytest.raises(ReactiveError, match="disposed"):
        label.peek()
    with runtime.mount(parent=root):
        watch(month, seen.append)
    runtime.close()
    runtime.close()
    assert seen == [10, "item", "page", 2, "root"]
    assert runtime.inspect()["owners"] == runtime.inspect()["nodes"] == []
    with pytest.raises(ReactiveError, match="disposed"):
        month.set(5)
    with pytest.raises(ReactiveError, match="closed"), runtime.mount():
        pytest.fail("A closed session was reopened.")


def test_failed_mount_unwinds_and_cleanup_continues_after_bad_hook():
    runtime = Runtime()
    cleaned = []

    def broken():
        raise ValueError("driver")

    with runtime.mount() as root:
        source = p.state(1)
        with pytest.raises(ZeroDivisionError), runtime.mount() as child:
            child.on_cleanup(lambda: cleaned.append("partial"))
            watch(p.derived(lambda: 1 / (source() - 1)), cleaned.append)
        assert runtime.inspect()["edges"] == 0
        root.on_cleanup(lambda: cleaned.append("root"))
        root.on_cleanup(broken)
        watch(source, cleaned.append)
    with pytest.raises(ValueError, match="driver"):
        root.dispose()
    assert cleaned == ["partial", 1, "root"]
    assert not runtime.inspect()["nodes"]


def test_all_bindings_detach_before_a_nested_cancel_hook_changes_parent_state():
    runtime = Runtime()
    seen, active = [], []
    with runtime.mount():
        running = p.state(True)
        watch(running, active.append)
        with runtime.mount() as page:
            watch(running, seen.append)
            with runtime.mount():
                task = Deferred()
                task.start(cancel=lambda: running.set(False))
    page.dispose()
    assert seen == [True] and active == [True, False]


def test_owner_lifetime_and_session_boundaries_are_checked_at_read_time():
    first, second = Runtime(), Runtime()
    with first.mount() as root:
        source = p.state(1)
        with first.mount():
            local = p.state(10)
        too_long = p.derived(lambda: local())
    with second.mount():
        other = p.state(2)
        incompatible = p.derived(lambda: source() + other())
    with pytest.raises(ReactiveError, match="cross sessions"):
        incompatible.peek()
    with pytest.raises(ReactiveError, match="common parent"):
        too_long.peek()
    with pytest.raises(ReactiveError, match="cross sessions"), second.mount(parent=root):
        pytest.fail("A scope must belong to exactly one runtime.")
    assert first.inspect()["edges"] == second.inspect()["edges"] == 0
    first.close()
    assert other.peek() == 2


def test_disposal_releases_payloads_closures_and_trace_even_without_new_ticks():
    class Payload:
        def __sizeof__(self):
            pytest.fail("Inspector visited an application value.")

    runtime = Runtime()
    with runtime.mount() as root:
        shared = p.state(0)
    for _ in range(100):
        with runtime.mount(parent=root) as child:
            data = Payload()
            ref = weakref.ref(data)
            source = p.state(data)
            calc = p.derived(lambda value=data, local=source: (shared(), local(), value))
            watch(calc, lambda _result, value=data: None)
            assert runtime.inspect()["graph_shallow_bytes"] > 0
        del data
        child.dispose()
    gc.collect()
    assert ref() is None
    info = runtime.inspect()
    assert len(info["nodes"]) == 1 and info["subscriptions"] == info["edges"] == 0
    assert not any(info["last"].values())


def test_parent_failure_does_not_hold_a_disposed_subscriber_by_its_traceback():
    class Payload:
        pass

    runtime = Runtime()
    with runtime.mount():
        divisor = p.state(1)
        ratio = p.derived(lambda: 1 / divisor())
        with runtime.mount() as child:
            data = Payload()
            ref = weakref.ref(data)
            watch(ratio, lambda _, captured=data: None)
            watch(ratio, lambda _: None)
    del data
    with pytest.raises(ZeroDivisionError):
        divisor.set(0)
    child.dispose()
    gc.collect()
    assert ref() is None
    with pytest.raises(ZeroDivisionError):
        ratio.peek()


def test_pending_suspends_without_swallowing_application_errors_and_rewires():
    runtime = Runtime()
    seen = []
    with runtime.mount():
        remote = Deferred[int]()
        active = p.state(True)

        @p.derived
        def amount():
            try:
                return remote() * 2 if active() else 0
            except Exception:  # noqa: BLE001 - user catch-all must not intercept suspension
                return -1

        watch(amount, seen.append)
    first = remote.start()
    assert amount.status == "pending" and seen == []
    with pytest.raises(ReactiveError, match="pending"):
        amount.peek()
    assert first.resolve(4)
    second = remote.start()
    assert seen == [8] and amount.status == "pending"
    assert second.reject(ValueError("bad data"))
    assert seen == [8, -1]
    third = remote.start()
    active.set(False)
    assert third.resolve(6)
    assert runtime.inspect()["last"]["evaluated"] == []
    active.set(True)
    assert seen == [8, -1, 0, 12]


def test_pending_formula_discovers_second_input_only_after_first_completion():
    runtime = Runtime()
    seen = []
    with runtime.mount():
        first, second = Deferred[int](), Deferred[int]()
        ratio = p.derived(lambda: first() / second())
        watch(ratio, seen.append)
    assert runtime.inspect()["edges"] == 1
    first.start().resolve(12)
    assert runtime.inspect()["edges"] == 2 and not seen
    second.start().resolve(3)
    assert seen == [4]


def test_stale_duplicate_and_reentrant_completions_are_noops():
    runtime = Runtime()
    seen, cancellations = [], []
    with runtime.mount() as owner:
        remote = Deferred[str]()
        watch(remote, seen.append)
    first = remote.start(cancel=lambda: cancellations.append(first.resolve("stale")))
    second = remote.start(cancel=lambda: cancellations.append("second"))
    assert cancellations == [False]
    assert second.resolve("February")
    assert not first.reject(ValueError("January"))
    assert not second.resolve("duplicate")
    assert seen == ["February"] and runtime.revision == 1
    third = remote.start(cancel=lambda: cancellations.append("third"))
    owner.dispose()
    assert cancellations == [False, "third"] and not third.resolve("late")
    assert runtime.inspect()["work"]["discarded_results"] == 4
    assert seen == ["February"]


def test_fake_async_driver_finishes_in_reverse_order_without_another_user_event():
    async def scenario():
        runtime = Runtime()
        seen = []
        with runtime.mount():
            remote = Deferred[str]()
            watch(p.derived(lambda: remote().upper()), seen.append)

        async def submit(request, ready):
            return request.resolve(await ready)

        loop = asyncio.get_running_loop()
        gates = [loop.create_future() for _ in range(3)]
        tasks = [loop.create_task(submit(remote.start(), gate)) for gate in gates]
        for i in reversed(range(3)):
            gates[i].set_result(("January", "February", "March")[i])
            assert await tasks[i] is (i == 2)
        assert seen == ["MARCH"]
        runtime.close()
        return runtime.inspect()["work"]

    assert asyncio.run(scenario())["discarded_results"] == 2


def test_completion_does_not_keep_a_closed_session_alive():
    def open_session():
        runtime = Runtime()
        with runtime.mount():
            result = Deferred()
            ticket = result.start()
        runtime.close()
        return weakref.ref(runtime), ticket

    ref, ticket = open_session()
    gc.collect()
    assert ref() is None
    assert not ticket.resolve(42)


def test_background_thread_cannot_update_live_nodes_or_consume_a_ticket():
    runtime = Runtime()
    with runtime.mount():
        source = p.state(1)
        remote = Deferred[int]()
    ticket = remote.start()
    with ThreadPoolExecutor(max_workers=1) as pool:
        for change in (source.set, ticket.resolve):
            with pytest.raises(ReactiveError, match="session thread"):
                pool.submit(change, 2).result()
    assert ticket.resolve(3) and source.peek() == 1 and remote.peek() == 3


def test_async_calculations_cannot_accidentally_publish_coroutines():
    async def compute():
        return 42

    async def stream():
        yield 42

    with Runtime().mount():
        with pytest.raises(ReactiveError, match="synchronous"):
            p.derived(compute)
        with pytest.raises(ReactiveError, match="synchronous"):
            p.derived(stream)
        with pytest.raises(ReactiveError, match="awaitable"):
            p.derived(lambda: compute()).peek()


def test_work_accounting_is_detached_and_session_local():
    runtime = Runtime()
    runtime.work.plans += 1
    runtime.work.scans += 1
    runtime.work.worker_bytes += 512
    runtime.work.browser_bytes += 42
    first = json.loads(json.dumps(runtime.inspect()))
    runtime.work.scans += 2
    assert first["work"]["scans"] == 1
    assert runtime.inspect()["work"]["scans"] == 3
    assert Runtime().inspect()["work"]["worker_bytes"] == 0
