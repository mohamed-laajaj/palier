"""Phase 0: observable semantics, without a script analyzer or a rendering engine."""

import json
import math
import random

import palier as p
import pytest
from palier.reactive import ReactiveError, Runtime, watch


def test_derived_accepts_the_compute_keyword():
    runtime = Runtime()
    with runtime.mount():
        units = p.state(2)
        total = p.derived(compute=lambda: units() * 10)
    assert total.peek() == 20
    units.set(3)
    assert total.peek() == 30


def test_diamond_and_multiple_sources_stabilize_before_any_publication():
    runtime = Runtime()
    seen = []
    with runtime.mount():
        units, price = p.state(2), p.state(10)
        amount = p.derived(lambda: units() * price())
        gross = p.derived(lambda: amount() + 5)
        net = p.derived(lambda: amount() - 3)
        spread = p.derived(lambda: gross() - net())
        # First leaf deliberately reads a later one in its delivery callback.
        watch(units, lambda n: seen.append((n, gross.peek(), net.peek())))
        watch(spread, seen.append)
        watch(net, seen.append)

    with runtime.batch():
        units.set(7)
        price.set(11)
        units.set(4)
        assert units.peek() == 2 and net.peek() == 17
        assert seen == [(2, 25, 17), 8, 17]
    assert seen == [(2, 25, 17), 8, 17, (4, 49, 41), 41]
    assert runtime.revision == 1
    assert [n.executions for n in (amount, gross, net, spread)] == [2] * 4
    tick = runtime.inspect()["last"]
    assert tick["evaluated"] == [amount.id, gross.id, net.id, spread.id]
    assert tick["published"] == [units.id, net.id]
    assert spread.id not in tick["changed"]


def test_pull_is_lazy_and_equal_intermediate_cuts_off_the_whole_cone():
    runtime = Runtime()
    seen = []
    with runtime.mount():
        n = p.state(1)
        parity = p.derived(lambda: n() % 2)
        label = p.derived(lambda: "odd" if parity() else "even")
        unobserved = p.derived(lambda: n() * 2)
        watch(label, seen.append)
    assert unobserved.executions == 0
    assert unobserved.peek() == 2
    n.set(3)
    tick = runtime.inspect()["last"]
    assert tick["invalidated"] == [parity.id, label.id, unobserved.id]
    assert tick["evaluated"] == [parity.id]
    assert tick["skipped"] == [label.id]
    assert seen == ["odd"]
    n.set(4)
    assert unobserved.executions == 1
    assert unobserved.peek() == unobserved.peek() == 8
    assert unobserved.executions == 2
    assert seen == ["odd", "even"]


@pytest.mark.parametrize(
    ("project", "publications"),
    [(lambda n: n, 1), (lambda n: (n,), 1), (lambda n: (n,) * 257, 2), (lambda n: [n], 2)],
)
def test_equal_derived_results_only_cut_off_safe_comparisons(project, publications):
    runtime = Runtime()
    seen = []
    with runtime.mount():
        source = p.state(0)
        result = p.derived(lambda: project(source() % 2))
        watch(result, seen.append)
    source.set(2)
    assert seen == [project(0)] * publications


def test_rollback_discards_replacements_not_in_place_changes():
    runtime = Runtime()
    with runtime.mount():
        cart = p.state([])
    with pytest.raises(ValueError), runtime.batch():
        cart.set([*cart.peek(), "book"])
        raise ValueError("cancel")
    assert cart.peek() == []
    with pytest.raises(ValueError), runtime.batch():
        cart.peek().append("book")
        raise ValueError("cancel")
    assert cart.peek() == ["book"]


def test_branch_rewires_even_on_equal_output_and_does_not_force_old_inputs():
    runtime = Runtime()
    seen = []
    with runtime.mount():
        flag, north, south = p.state(True), p.state(4), p.state(4)
        old = p.derived(lambda: north() * 2)
        result = p.derived(lambda: old() if flag() else south() * 2)
        watch(result, seen.append)
    with runtime.batch():
        north.set(11)
        flag.set(False)
    assert old.executions == 1 and seen == [8]
    assert runtime.inspect()["nodes"][-1]["inputs"] == [flag.id, south.id]
    north.set(6)
    assert result.executions == 2
    south.set(7)
    flag.set(True)
    assert seen == [8, 14, 12]


def test_savepoints_rollback_and_net_noop_make_no_revision():
    runtime = Runtime()
    seen = []
    with runtime.mount():
        a, b = p.state(1), p.state(2)
        watch(p.derived(lambda: a() + b()), seen.append)
    with runtime.batch():
        a.set(3)
        with pytest.raises(ValueError), runtime.batch():
            b.set(12)
            a.set(5)
            raise ValueError
        with runtime.batch():
            a.set(1)
    with pytest.raises(RuntimeError), runtime.batch():
        a.set(42)
        raise RuntimeError
    assert runtime.revision == 0 and seen == [3]
    with runtime.batch():
        a.set(2)
        with runtime.batch():
            b.set(5)
    assert seen == [3, 7] and runtime.revision == 1


def test_default_cutoff_never_calls_payload_equality_or_conflates_bool_int_and_signed_zero():
    class Frame:
        def __eq__(self, _other):
            pytest.fail("A user payload is not a scalar.")

        def __bool__(self):
            raise AssertionError("Ambiguous frame truth value.")

    runtime = Runtime()
    seen = []
    with runtime.mount():
        value = p.state(False)
        watch(value, seen.append)
    for update in (False, 0, 0.0, -0.0, -0.0):
        value.set(update)
    assert list(map(type, seen)) == [bool, int, float, float]
    assert math.copysign(1, seen[-1]) == -1
    frame = Frame()
    value.set(frame)
    value.set(frame)
    value.set(Frame())
    assert len(seen) == 7 and seen[-1] is not frame


def test_read_write_boundaries_and_restoration_after_failed_calculations():
    runtime = Runtime()
    with pytest.raises(ReactiveError, match="mount"):
        p.state(0)
    with runtime.mount():
        value = p.state(0)
        bad_write = p.derived(lambda: value.set(1))
        bad_read = p.derived(value.peek)
        good = p.derived(lambda: value() + 1)
    with pytest.raises(ReactiveError, match="snapshot"):
        value()
    with pytest.raises(ReactiveError, match="reference"):
        bool(value)
    with pytest.raises(ReactiveError, match="mutate"):
        bad_write.peek()
    with pytest.raises(ReactiveError, match="peek"):
        bad_read.peek()
    assert good.peek() == 1
    value.set(2)
    assert good.peek() == 3


def test_publication_cannot_reenter_and_a_bad_listener_does_not_starve_others():
    runtime = Runtime()
    seen = []
    with runtime.mount():
        value = p.state(0)
        watch(value, lambda n: value.set(2) if n == 1 else None)
        watch(value, seen.append)
    with pytest.raises(ReactiveError, match="publication"):
        value.set(1)
    value.set(3)
    assert seen == [0, 1, 3] and runtime.revision == 2


def test_failed_branch_recovers_from_new_dependency_and_trace_contains_no_payloads():
    runtime = Runtime()
    seen = []
    with runtime.mount():
        active = p.state(False)
        secret = p.state("DO_NOT_RECORD")
        result = p.derived(lambda: int(secret()) if active() else 0)
        watch(result, seen.append)
    with pytest.raises(ValueError):
        active.set(True)
    report = runtime.inspect()
    assert "DO_NOT_RECORD" not in json.dumps(report)
    assert report["nodes"][-1]["status"] == "failed"
    assert report["edges"] == 2
    secret.set("25")
    assert seen == [0, 25]
    assert report["revision"] == 1 and runtime.inspect()["revision"] == 2


def test_conditional_cycle_is_diagnosed_and_all_its_members_recover():
    runtime = Runtime()
    with runtime.mount():
        loop = p.state(True)

        @p.derived
        def first():
            return second() if loop() else 10

        @p.derived
        def second():
            return third() + 1

        @p.derived
        def third():
            return first() + 1

    with pytest.raises(ReactiveError, match="cycle"):
        first.peek()
    loop.set(False)
    assert [fn.peek() for fn in (first, second, third)] == [10, 12, 11]
    loop.set(True)
    with pytest.raises(ReactiveError, match="cycle"):
        second.peek()
    loop.set(False)
    assert second.peek() == 12


def test_graph_reverses_an_edge_without_a_transient_cycle():
    runtime = Runtime()
    seen = []
    with runtime.mount():
        forward = p.state(True)
        left = p.derived(lambda: 0 if forward() else right() + 1)
        right = p.derived(lambda: left() + 1 if forward() else 0)
        watch(p.derived(lambda: (left(), right())), seen.append)
    forward.set(False)
    forward.set(True)
    assert seen == [(0, 1), (1, 0), (0, 1)]


def test_scheduler_matches_full_evaluation_on_random_conditional_dags():
    """Compare every observed commit to a separate, from-scratch evaluation."""
    for seed in range(10):
        rng = random.Random(seed)
        runtime = Runtime()
        inputs = [0] * 6
        edges = [rng.choices(range(i), k=3) for i in range(len(inputs), 48)]
        observed = [[], [], []]
        with runtime.mount():
            nodes = [p.state(x) for x in inputs]
            for guard, a, b in edges:
                nodes.append(
                    p.derived(lambda g=nodes[guard], x=nodes[a], y=nodes[b]: (x() if g() % 2 else y()) + 1)
                )
            for target, seen in zip(nodes[-3:], observed):
                watch(target, seen.append)
        for _ in range(50):
            before = [len(seen) for seen in observed]
            with runtime.batch():
                for _ in range(3):
                    i = rng.randrange(len(inputs))
                    inputs[i] = rng.randrange(10)
                    nodes[i].set(inputs[i])
            reference = inputs.copy()
            for guard, a, b in edges:
                reference.append(1 + reference[a if reference[guard] % 2 else b])
            assert [seen[-1] for seen in observed] == reference[-3:], seed
            assert all(len(seen) - n <= 1 for seen, n in zip(observed, before))
        runtime.close()


def test_real_data_formulas_are_scheduled_by_reads_not_by_library_methods():
    """Same ordinary operations as the incremental audit, no Dataset adapter."""
    pd = pytest.importorskip("pandas")
    pl = pytest.importorskip("polars")

    data = {"id": [0, 1, 2], "a": [1, 2, 3], "b": [4, 3, 7], "g": ["a", "a", "b"]}
    frame = pd.DataFrame(data)
    other = pd.DataFrame({"q": [4, 5, 6]})
    objects = pd.DataFrame({"g": ["a"] * 5000}, dtype="object")
    strings = pd.DataFrame({"name": ["ab"] * 5000})
    orders = pl.DataFrame(data)
    right = pl.DataFrame({"id": [0, 1, 2], "q": [4, 5, 6]})

    runtime = Runtime()
    with runtime.mount():
        k = p.state(1)
        unrelated = p.state(0)
        linked = [
            p.derived(lambda: frame.assign(c=frame["a"] * k())),
            p.derived(lambda: frame["a"].apply(lambda v: v + k())),
            p.derived(
                lambda: orders.with_columns(
                    pl.when(pl.col("a") > k()).then(pl.lit(0)).otherwise(1).alias("c")
                )
            ),
            p.derived(lambda: orders.lazy().filter(pl.col("a") > k()).collect()),
        ]
        fixed = [
            p.derived(lambda: frame["g"].str.contains("a")),
            p.derived(lambda: frame.join(other)),
            p.derived(lambda: frame["a"].rolling(2).mean()),
            p.derived(lambda: frame.groupby("g")["b"].sum()),
            p.derived(lambda: objects["g"].nunique()),
            p.derived(lambda: strings["name"].str.contains("b")),
            p.derived(lambda: orders.group_by("g").agg((pl.col("a") * pl.col("b")).sum())),
            p.derived(lambda: orders.join(right, on="id")),
        ]
        for node in [*linked, *fixed, unrelated]:
            watch(node, lambda _: None)

    for value in (2, 3, 1):
        k.set(value)
        assert runtime.inspect()["last"]["evaluated"] == [node.id for node in linked]
        assert linked[0].peek()["c"].sum() == 6 * value
        assert linked[1].peek().sum() == 6 + 3 * value
        assert linked[2].peek()["c"].sum() == value
        assert linked[3].peek().height == 3 - value
        unrelated.set(value)
        assert not runtime.inspect()["last"]["evaluated"]
    assert all(node.executions == 1 for node in fixed)
    runtime.close()
