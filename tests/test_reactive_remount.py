"""An input, its new branches and their domain corrections form one visible change."""

import sys
from types import SimpleNamespace


def test_aborted_initial_branch_never_constrains_or_observes_parent(mount, error_detail, monkeypatch):
    log = SimpleNamespace(temporary=[], options=[])
    monkeypatch.setitem(sys.modules, "_initial", log)
    app, ops = mount("""
        import palier as p, _initial as log
        from palier.reactive import watch
        chosen = p.state("inconnu")
        p.input("Mirror", bind=chosen, key="mirror")
        @p.view
        def panel():
            def options():
                log.options.append(True)
                return ["Nord"]
            watch(chosen, log.temporary.append)
            p.select("Temporary", options, bind=chosen, key="temporary")
            raise ValueError("aborted on initial mount")
    """)
    chosen = app.screen.controls["k:mirror"].state
    assert chosen.peek() == "inconnu" and chosen.version == 0
    assert set(app.screen.controls) == {"k:mirror"}
    assert [op["props"]["value"] for op in ops if op.get("widget")] == ["inconnu"]
    assert [error_detail(op) for op in ops if op.get("kind") == "error"] == [
        "ValueError: aborted on initial mount"
    ]
    assert log.temporary == log.options == []
    assert app.screen.runtime.inspect()["domains"] == []
    assert app.screen.runtime.revision == 0
    app.update(app.prepare({"k:mirror": "Libre"}))
    assert chosen.peek() == "Libre" and app.screen.runtime.revision == 1


def test_initial_view_and_observer_see_only_the_common_choice(mount, monkeypatch):
    log = SimpleNamespace(mounts=[], published=[])
    monkeypatch.setitem(sys.modules, "_initial", log)
    app, ops = mount(
        """
        import palier as p, _initial as log
        from palier.reactive import watch
        chosen = p.state("inconnu")
        watch(chosen, log.published.append)
        @p.view
        def panel():
            value = chosen()
            log.mounts.append(value)
            p.text(value)
        p.select("First", lambda: ["Nord", "Sud", "Ouest"], bind=chosen, key="first")
        p.select("Second", lambda: ["Sud", "Ouest"], bind=chosen, key="second")
    """,
        inspect=True,
    )
    assert log.mounts == log.published == ["Sud"]
    assert [op["props"]["body"] for op in ops if op.get("kind") == "text"] == ["Sud"]
    assert [op["props"]["value"] for op in ops if op.get("widget")] == ["Sud", "Sud"]
    trace = app.stats()["execution"]
    assert trace["revision"] == 0 and len(trace["domains"]) == 2
    ops.clear()
    app.update(app.prepare({"k:first": "Ouest"}))
    assert log.mounts == log.published == ["Sud", "Ouest"]
    assert [op["props"]["value"] for op in ops if op.get("widget")] == ["Ouest", "Ouest"]
    assert app.screen.runtime.revision == 1
    app.reload(app.program)
    # Restore the committed live choice before the first structural read.
    assert log.mounts == log.published == ["Sud", "Ouest", "Ouest"]
    assert app.screen.runtime.revision == 0


def test_nested_initial_view_and_query_wait_for_parent_choices(mount, monkeypatch):
    log = SimpleNamespace(mounts=[], requests=[])
    monkeypatch.setitem(sys.modules, "_initial", log)
    app, ops = mount("""
        import palier as p, _initial as log
        chosen = p.state("inconnu")
        @p.view
        def panel():
            @p.view
            def details():
                log.mounts.append(chosen())
                @p.query(inputs={"region": chosen})
                async def load(region):
                    log.requests.append(region)
                    return region
                p.text(load)
            p.select("First", lambda: ["Nord", "Sud"], bind=chosen, key="first")
            p.select("Second", lambda: ["Sud", "Est"], bind=chosen, key="second")
    """)
    assert app.screen.runtime.revision == 0
    app.settle()
    assert log.mounts == log.requests == ["Sud"]
    assert app.screen.runtime.work.async_starts == 1
    assert [op["props"]["body"] for op in ops if op.get("kind") == "text"] == ["Sud"]


def test_fixed_controls_validate_the_stabilized_initial_state(mount):
    app, ops = mount("""
        import palier as p
        chosen = p.state(None)
        p.input("Mirror", bind=chosen, key="mirror")
        p.select("Live", lambda: ["Nord", "Sud"], bind=chosen, key="live")
        p.select("Fixed", ["Nord", "Sud"], bind=chosen, key="fixed")
        quantity = p.state(0)
        p.select("Quantity", lambda: [0, 2, 4], bind=quantity, key="quantity")
        p.slider("Slider", 1, 5, bind=quantity, key="slider")
    """)
    assert not [op for op in ops if op.get("kind") == "error"]
    assert {op["id"]: op["props"]["value"] for op in ops if op.get("widget")} == {
        "k:live": "Nord",
        "k:fixed": "Nord",
        "k:mirror": "Nord",
        "k:quantity": "2",
        "k:slider": 2,
    }
    assert app.screen.runtime.revision == 0


def test_nested_menu_can_narrow_a_live_parent_domain_without_feedback(mount):
    app, ops = mount("""
        import palier as p
        chosen = p.state("inconnu")
        @p.view
        def panel():
            p.select("First", lambda: ["Nord", "Sud"], bind=chosen, key="first")
            @p.view
            def details():
                p.select("Second", lambda: ["Sud", "Est"], bind=chosen, key="second")
    """)
    assert not [op for op in ops if op.get("kind") == "error"]
    assert [op["props"]["value"] for op in ops if op.get("widget")] == ["Sud", "Sud"]
    assert app.screen.runtime.revision == 0


def test_nested_menu_cannot_repeatedly_recreate_its_outer_guard(mount, error_detail, monkeypatch):
    log = SimpleNamespace(mounts=[])
    monkeypatch.setitem(sys.modules, "_initial", log)
    app, ops = mount("""
        import palier as p, _initial as log
        chosen = p.state("A")
        @p.view
        def panel():
            previous = chosen()
            log.mounts.append(previous)
            if len(log.mounts) > 4:
                raise RuntimeError("runaway remount")
            @p.view
            def details():
                p.select("Live", lambda: ["B" if previous == "A" else "A"], bind=chosen)
    """)
    assert log.mounts == ["A", "B"]
    errors = [error_detail(op) for op in ops if op.get("kind") == "error"]
    assert len(errors) == 1 and "No stable selection" in errors[0]
    assert app.screen.runtime.revision == 0


def test_invalid_unrelated_binding_still_aborts_its_whole_branch(mount, error_detail):
    app, ops = mount("""
        import palier as p
        chosen = p.state("inconnu")
        p.input("Mirror", bind=chosen, key="mirror")
        @p.view
        def panel():
            p.select("Temporary", lambda: ["Nord"], bind=chosen, key="temporary")
            p.input("Invalid", bind=p.state(42), key="invalid")
    """)
    assert set(app.screen.controls) == {"k:mirror"}
    assert [op["props"]["value"] for op in ops if op.get("widget")] == ["inconnu"]
    assert any("not a valid text" in error_detail(op) for op in ops if op.get("kind") == "error")


def test_select_mounted_by_toggle_publishes_both_sources_once(mount):
    app, ops = mount(
        """
        import palier as p
        show = p.toggle("Show", key="show")
        chosen = p.state("Inconnu")
        p.text(p.derived(lambda: f"show_is={show()}"))
        p.text(chosen)
        @p.view
        def panel():
            if show():
                p.select("Live", lambda: ["Nord", "Sud"], bind=chosen, key="live")
        """,
        inspect=True,
    )
    ops.clear()
    app.update(app.prepare({"k:show": True}))
    changed = [op for op in ops if op["op"] == "set"]
    assert sorted((op["id"], op["props"]["value"]) for op in changed if op["widget"]) == [
        ("k:live", "Nord"),
        ("k:show", True),
    ]
    assert {op["props"]["body"] for op in changed if op["kind"] == "text"} == {"Nord", "show_is=True"}
    trace = app.stats()["execution"]
    show = app.screen.controls["k:show"].state
    chosen = app.screen.controls["k:live"].state
    assert trace["revision"] == 1
    assert {show.id, chosen.id} <= set(trace["last"]["changed"]) & set(trace["last"]["published"])
    ops.clear()
    app.update(app.prepare({"k:show": False}))
    assert any(op["op"] == "del" and op["id"] == "k:live" for op in ops)
    assert app.stats()["execution"]["domains"] == []


def test_remounted_siblings_and_cascaded_guard_publish_only_final_values(mount, monkeypatch):
    spy = SimpleNamespace(outer=[], inner=[], calls=[])
    monkeypatch.setitem(sys.modules, "_listeners", spy)
    app, ops = mount(
        """
        import palier as p, _listeners as log
        from palier.reactive import watch
        show = p.toggle("Show", key="show")
        region, city = p.state("Inconnu"), p.state("Inconnue")
        watch(p.derived(lambda:(show(),region(),city())), log.outer.append)
        @p.view
        def first():
            if show():
                watch(region, log.inner.append)
                p.select("First",lambda:["Nord","Sud"],bind=region,key="first")
                @p.query(inputs={"region":region,"city":city})
                async def load(region, city):
                    log.calls.append((region,city))
                    return city
                p.text(load)
        @p.view
        def second():
            if show():
                p.select("Second",lambda:["Sud","Est"],bind=region,key="second")
        @p.view
        def details():
            if region()=="Sud":
                p.select("Ville",lambda:["Nice"],bind=city,key="city")
        """,
        inspect=True,
    )
    spy.outer.clear()
    ops.clear()
    app.update(app.prepare({"k:show": True}))
    assert spy.outer == [(True, "Sud", "Nice")]
    assert spy.inner == ["Sud"]
    assert app.stats()["execution"]["revision"] == 1
    app.settle()
    assert spy.calls == [("Sud", "Nice")]
    assert app.screen.runtime.work.async_starts == 1
    assert not [op for op in ops if op.get("kind") == "error"]
    assert {op["id"]: op["props"]["value"] for op in ops if op.get("widget")} == {
        "k:first": "Sud",
        "k:second": "Sud",
        "k:city": "Nice",
        "k:show": True,
    }


def test_aborted_branch_does_not_constrain_a_surviving_state(mount, error_detail):
    app, ops = mount("""
        import palier as p
        show = p.toggle("Show",key="show")
        chosen = p.state("inconnu")
        p.input("Mirror",bind=chosen,key="mirror")
        @p.view
        def panel():
            if show():
                p.select("Temporary",lambda:["Nord"],bind=chosen,key="temporary")
                raise ValueError("aborted")
    """)
    ops.clear()
    app.update(app.prepare({"k:show": True}))
    assert "k:temporary" not in app.screen.controls
    assert app.screen.controls["k:mirror"].state.peek() == "inconnu"
    assert any("aborted" in error_detail(op) for op in ops if op.get("kind") == "error")
    assert app.screen.runtime.revision == 1


def test_cleanup_write_joins_the_unmount_instead_of_starting_another_tick(mount):
    app, ops = mount("""
        import palier as p
        from palier.reactive import Deferred
        show=p.toggle("Show", True, key="show")
        note=p.state("Initial")
        p.text(note)
        @p.view
        def panel():
            if show():
                job=Deferred()
                job.start(cancel=lambda: note.set("Closed"))
                p.text(job)
    """)
    ops.clear()
    app.update(app.prepare({"k:show": False}))
    assert app.screen.runtime.revision == 1
    assert any(op.get("id") == "k:show" and op["props"]["value"] is False for op in ops)
    assert [op["props"]["body"] for op in ops if op.get("kind") == "text"] == ["Closed"]


def test_feedback_does_not_keep_remounting_new_constraint_ids(mount, error_detail):
    app, ops = mount("""
        import palier as p
        show=p.toggle("Show",key="show")
        chosen=p.state("A")
        activations=[]
        @p.view
        def panel():
            if show():
                previous=chosen()
                activations.append(previous)
                if len(activations)>5:
                    raise RuntimeError("runaway remount")
                p.select("Live",lambda:["B" if previous=="A" else "A"],bind=chosen,key="live")
    """)
    ops.clear()
    app.update(app.prepare({"k:show": True}))
    errors = [error_detail(op) for op in ops if op.get("kind") == "error"]
    assert len(errors) == 1 and "selection" in errors[0].lower()
    assert app.screen.runtime.revision == 1
    ops.clear()
    app.update(app.prepare({"k:show": False}))
    assert any(op["op"] == "del" and op["id"] == "k:live" for op in ops)
    assert app.screen.runtime.revision == 2


def test_new_invalid_multiselect_stays_a_local_error_and_can_unmount(mount, error_detail):
    app, ops = mount("""
        import palier as p
        show=p.toggle("Show",key="show")
        chosen=p.state("A")
        @p.view
        def panel():
            if show():
                p.select("Live",lambda:["A","B"],multiple=True,bind=chosen,key="live")
    """)
    ops.clear()
    app.update(app.prepare({"k:show": True}))
    assert [op["props"]["value"] for op in ops if op.get("id") == "k:show"] == [True]
    assert any("Selection" in error_detail(op) for op in ops if op.get("kind") == "error")
    ops.clear()
    app.update(app.prepare({"k:show": False}))
    assert not app.screen.runtime.inspect()["domains"]


def test_cleanup_correcting_a_guard_runs_before_its_replacement_mounts(mount, monkeypatch):
    spy = SimpleNamespace(activations=[])
    monkeypatch.setitem(sys.modules, "_lifecycle", spy)
    app, ops = mount("""
        import palier as p, _lifecycle as log
        from palier.reactive import Deferred
        n=p.slider("N",1,100,1,key="n")
        @p.view
        def panel():
            current=n()
            log.activations.append(current)
            if len(log.activations)>3:
                raise RuntimeError("runaway remount")
            job=Deferred()
            def cleanup():
                if not n.owner.disposed:
                    n.set(n.peek()+1)
            job.start(cancel=cleanup)
            p.text(current)
    """)
    ops.clear()
    app.update(app.prepare({"k:n": 2}))
    assert spy.activations == [1, 3]
    assert [op["props"]["value"] for op in ops if op.get("id") == "k:n"] == [3]
    assert [op["props"]["body"] for op in ops if op.get("kind") == "text"] == ["3"]
    assert app.screen.runtime.revision == 1
