"""Watch local code and data without missing the first change or touching application caches."""

from __future__ import annotations

import os
import py_compile
import sys
import venv
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import palier.worker as worker_module
import pytest
from palier.ui.session import ReactiveSession
from palier.worker import Worker


@pytest.fixture(autouse=True)
def _forget_modules():
    before = set(sys.modules)
    yield
    for name in set(sys.modules) - before:
        if name.startswith("o2_"):
            del sys.modules[name]


def _drive_watch(worker: Worker, monkeypatch: pytest.MonkeyPatch, steps: list) -> int:
    """Run Worker.watch() with a deterministic manual clock and return restart count."""

    class _Done(Exception):
        pass

    restarts = 0
    real_restart = worker._restart

    def counted() -> None:
        nonlocal restarts
        restarts += 1
        real_restart()

    idx = 0

    def manual_sleep(_: float) -> None:
        nonlocal idx
        if idx >= len(steps):
            raise _Done
        action = steps[idx]
        idx += 1
        if action is not None:
            action()

    monkeypatch.setattr(worker, "_restart", counted)
    monkeypatch.setattr(worker_module, "time", SimpleNamespace(sleep=manual_sleep))
    try:
        worker.watch()
    except _Done:
        pass
    return restarts


@contextmanager
def _running(entry):
    ops: list[dict] = []
    worker = Worker(entry, SimpleNamespace(send=lambda _: None))
    app = ReactiveSession(worker.program, ops.append)
    worker.runners["s1"] = SimpleNamespace(inbox=SimpleNamespace(put=lambda msg: app.reload(msg[1])))
    try:
        yield worker, app, ops
    finally:
        app.close()


def _body(ops: list[dict]) -> str:
    return next(op["props"]["body"] for op in reversed(ops) if op.get("kind") == "text")


@pytest.mark.parametrize("new_text", ['import palier as p\np.text("new!")\n', 'import palier as p\np.text("much longer")\n'])
def test_entry_replacement_with_preserved_mtime_and_absent_return(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, new_text: str) -> None:
    entry = tmp_path / "app.py"
    entry.write_text('import palier as p\np.text("old!")\n', encoding="utf-8")
    st = entry.stat()
    with _running(entry) as (worker, app, ops):
        app.run()
        assert _body(ops) == "old!"

        def replace_preserving_mtime() -> None:
            nxt = tmp_path / "next.py"
            nxt.write_text(new_text, encoding="utf-8")
            os.utime(nxt, ns=(st.st_atime_ns, st.st_mtime_ns))
            nxt.replace(entry)

        restarts = _drive_watch(worker, monkeypatch, [entry.unlink, None, replace_preserving_mtime, None])
        assert restarts == 1
        assert _body(ops) == ("new!" if "new!" in new_text else "much longer")


@pytest.mark.skipif(
    os.name != "posix",
    reason="Windows NTFS st_ctime is creation time, not POSIX inode status change time",
)
def test_in_place_overwrite_with_restored_mtime_triggers_single_reload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = tmp_path / "app.py"
    entry.write_text('import palier as p\np.text("old!")\n', encoding="utf-8")
    st = entry.stat()

    def overwrite_restoring_mtime() -> None:
        with entry.open("r+", encoding="utf-8") as handle:
            handle.write('import palier as p\np.text("new!")\n')
        os.utime(entry, ns=(st.st_atime_ns, st.st_mtime_ns))

    with _running(entry) as (worker, app, ops):
        app.run()
        assert _body(ops) == "old!"
        restarts = _drive_watch(worker, monkeypatch, [None, overwrite_restoring_mtime, None, None])
        assert restarts == 1
        assert _body(ops) == "new!"


def _track_source_reads(monkeypatch, root):
    reads, original = [], Path.open

    def counted(path, mode="r", *args, **kwargs):
        if mode == "rb" and path.parent == root and path.suffix == ".py":
            reads.append(path.name)
        return original(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", counted)
    return reads


@pytest.mark.parametrize("has_inode", [True, False])
def test_idle_cost_metadata_change_and_same_size_edit(tmp_path, monkeypatch, has_inode):
    helper = tmp_path / "o2_helper.py"
    helper.write_text('val = "v1"\n', encoding="utf-8")
    entry = tmp_path / "app.py"
    entry.write_text("import palier as p, o2_helper\np.text(o2_helper.val)\n", encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    # Make the ctime-only transitions deterministic even on a coarse file system.
    ctime = {entry: 1, helper: 1}
    original = worker_module._source_meta

    def metadata(path):
        actual = original(path)
        if path not in ctime or actual is None:
            return actual
        dev, inode, size, _, _ = actual
        return dev, inode if has_inode else 0, size, 1, ctime[path]

    monkeypatch.setattr(worker_module, "_source_meta", metadata)
    with _running(entry) as (worker, app, ops):
        app.run()
        reads = _track_source_reads(monkeypatch, tmp_path)

        def metadata_only():
            assert not reads
            ctime.update({entry: 2, helper: 2})

        def edit():
            # One content check per metadata change, not per polling interval.
            assert sorted(reads) == ["app.py", "o2_helper.py"]
            helper.write_text('val = "v2"\n', encoding="utf-8")
            ctime[helper] += 1

        assert _drive_watch(worker, monkeypatch, [None, None, metadata_only, None, None, edit, None]) == 1
        assert _body(ops) == "v2"


def test_oversized_source_skips_hashing_and_reloads_on_stat_change(tmp_path, monkeypatch):
    entry = tmp_path / "app.py"
    pad = "#" * (worker_module._DIGEST_MAX_BYTES + 128)
    entry.write_text(f'import palier as p\np.text("big1")\n{pad}\n', encoding="utf-8")
    reads = _track_source_reads(monkeypatch, tmp_path)
    # The compiler now reads bytes once (before: a text read invisible
    # to this counter). No content hash or extra binary read is allowed.
    def unexpected_hash(*args, **kwargs):
        pytest.fail("oversized entry was hashed")

    monkeypatch.setattr(worker_module, "hashlib", SimpleNamespace(blake2b=unexpected_hash))
    with _running(entry) as (worker, app, ops):
        app.run()
        assert worker._entry_revision is not None and worker._entry_revision[1] is None
        assert _drive_watch(worker, monkeypatch, [None, None]) == 0
        assert reads == [entry.name]
        reads.clear()
        assert _drive_watch(
            worker,
            monkeypatch,
            [lambda: entry.write_text(f'import palier as p\np.text("big2")\n{pad}\n', encoding="utf-8"), None],
        ) == 1
        assert _body(ops) == "big2" and reads == [entry.name]


def test_first_edit_and_late_view_import_detected_without_spurious_remount(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    early = tmp_path / "o2_early_helper.py"
    early.write_text('label = "v1"\n', encoding="utf-8")
    late = tmp_path / "o2_late_helper.py"
    late.write_text('detail = "d1"\n', encoding="utf-8")
    entry = tmp_path / "app.py"
    entry.write_text(
        "import palier as p\n"
        "from o2_early_helper import label\n"
        'show = p.toggle("Show", False, key="show")\n'
        "@p.view\n"
        "def body():\n"
        "    if show():\n"
        "        import o2_late_helper\n"
        '        p.text(f"{label}:{o2_late_helper.detail}")\n'
        "    else:\n"
        "        p.text(label)\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delitem(sys.modules, "o2_early_helper", raising=False)
    monkeypatch.delitem(sys.modules, "o2_late_helper", raising=False)

    with _running(entry) as (worker, app, ops):
        seen: list[str] = []
        def mount_and_early_edit() -> None:
            app.run()
            seen.append(_body(ops))
            early.write_text('label = "v2"\n', encoding="utf-8")

        def open_late_and_early_edit() -> None:
            seen.append(_body(ops))
            app.update(app.prepare({"k:show": True}))
            seen.append(_body(ops))
            late.write_text('detail = "d2"\n', encoding="utf-8")

        def late_second_edit() -> None:
            seen.append(_body(ops))
            late.write_text('detail = "d3"\n', encoding="utf-8")

        restarts = _drive_watch(
            worker,
            monkeypatch,
            [mount_and_early_edit, None, open_late_and_early_edit, None, late_second_edit, None],
        )
        seen.append(_body(ops))
        assert seen == ["v1", "v2", "v2:d1", "v2:d2", "v2:d3"]
        assert restarts == 3


def test_unedited_local_import_and_custom_venv_never_trigger_reload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_root = tmp_path / "toolkit"
    venv.EnvBuilder(with_pip=False).create(env_root)
    env_mod = env_root / "o2_env_only.py"
    env_mod.write_text("tag = 'e1'\n", encoding="utf-8")
    local_mod = tmp_path / "o2_local_stable.py"
    local_mod.write_text("tag = 'l1'\n", encoding="utf-8")
    entry = tmp_path / "app.py"
    entry.write_text("import palier as p, o2_local_stable, o2_env_only\np.text(o2_local_stable.tag)\n", encoding="utf-8")
    monkeypatch.syspath_prepend(str(env_root))
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delitem(sys.modules, "o2_local_stable", raising=False)
    monkeypatch.delitem(sys.modules, "o2_env_only", raising=False)

    with _running(entry) as (worker, app, ops):
        def mount_and_touch_venv() -> None:
            app.run()
            env_mod.write_text("tag = 'e2-ignored'\n", encoding="utf-8")

        restarts = _drive_watch(worker, monkeypatch, [mount_and_touch_venv, None, None])
        assert restarts == 0
        assert _body(ops) == "l1"
        env_obj = sys.modules["o2_env_only"]
        worker._evict_local_modules()
        assert sys.modules["o2_env_only"] is env_obj
        assert "o2_local_stable" not in sys.modules


def test_reload_reads_source_without_deleting_caches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    helper = tmp_path / "o2_pyc_helper.py"
    helper.write_text('val = "old"\n', encoding="utf-8")
    cache = Path(py_compile.compile(str(helper), doraise=True))
    original = cache.read_bytes()
    marker = tmp_path / "other"
    marker.write_text("untouched")
    entry = tmp_path / "app.py"
    entry.write_text("import palier as p, o2_pyc_helper\np.text(o2_pyc_helper.val)\n", encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    with _running(entry) as (worker, app, ops):
        app.run()
        assert _body(ops) == "old"
        sys.modules["o2_pyc_helper"].__cached__ = str(marker)

        def replace() -> None:
            st = helper.stat()
            new = tmp_path / "next.py"
            new.write_text('val = "new"\n', encoding="utf-8")
            os.utime(new, ns=(st.st_atime_ns, st.st_mtime_ns))
            new.replace(helper)

        assert _drive_watch(worker, monkeypatch, [replace, None]) == 1
        assert _body(ops) == "new"
        assert marker.read_text() == "untouched" and cache.read_bytes() == original


@pytest.mark.parametrize("bad_edit", ["deleted", "syntax"])
def test_failed_local_import_recovers_on_next_edit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_edit: str
) -> None:
    helper = tmp_path / "o2_vanishing_helper.py"
    helper.write_text('val = "here"\n', encoding="utf-8")
    entry = tmp_path / "app.py"
    entry.write_text("import palier as p, o2_vanishing_helper\np.text(o2_vanishing_helper.val)\n", encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delitem(sys.modules, "o2_vanishing_helper", raising=False)

    with _running(entry) as (worker, app, ops):
        saw_error_while_missing = False
        app.run()
        assert _body(ops) == "here"

        def verify_missing_error() -> None:
            nonlocal saw_error_while_missing
            saw_error_while_missing = ops[-1].get("kind") == "error" and "o2_vanishing_helper" not in sys.modules

        def recreate() -> None:
            helper.write_text('val = "returned"\n', encoding="utf-8")

        def break_import() -> None:
            if bad_edit == "deleted":
                helper.unlink()
            else:
                helper.write_text("val =", encoding="utf-8")

        restarts = _drive_watch(worker, monkeypatch, [break_import, verify_missing_error, recreate, None])
        assert saw_error_while_missing
        assert restarts == 2
        assert _body(ops) == "returned"


def test_data_change_does_not_restart_the_worker_on_every_poll(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    entry = tmp_path / "app.py"
    entry.write_text("import palier as p\np.text('stable')\n", encoding="utf-8")
    data = tmp_path / "input.csv"
    data.write_text("a\n1\n")
    worker = Worker(entry, SimpleNamespace(send=lambda _: None))
    worker.watch_file(data)
    steps = [lambda: data.write_text("a\n12\n"), None, None, lambda: data.write_text("a\n123\n"), None]
    assert _drive_watch(worker, monkeypatch, steps) == 2


@pytest.mark.parametrize("source_kind", ["entry", "import"])
@pytest.mark.parametrize("after_load", ["revert_to_a", "keep_b"])
def test_watch_reconciles_save_around_compilation_without_spurious_remount(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source_kind: str, after_load: str
) -> None:
    entry = tmp_path / "app.py"
    if source_kind == "entry":
        target = entry
        pattern = 'import palier as p\np.text("{}")\n'
        loader, method = Path, "read_bytes"
    else:
        target = tmp_path / "o2_save_around_import.py"
        pattern = 'value = "{}"\n'
        entry.write_text("import palier as p\nfrom o2_save_around_import import value\np.text(value)\n", encoding="utf-8")
        loader, method = worker_module._LiveSource, "get_data"
        monkeypatch.syspath_prepend(str(tmp_path))
    target.write_text(pattern.format("A"), encoding="utf-8")
    stamp = target.stat()

    def atomic_save(value: str) -> None:
        staged = tmp_path / "replacement.py"
        staged.write_text(pattern.format(value), encoding="utf-8")
        os.utime(staged, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        staged.replace(target)

    original = getattr(loader, method)
    saved_b = False

    def save_before_read(receiver, *args, **kwargs):
        nonlocal saved_b
        path = receiver if source_kind == "entry" else Path(args[0])
        if path == target and not saved_b:
            saved_b = True
            atomic_save("B")
        return original(receiver, *args, **kwargs)

    monkeypatch.setattr(sys, "dont_write_bytecode", False)
    monkeypatch.setattr(loader, method, save_before_read)
    with _running(entry) as (worker, app, ops):
        app.run()
        assert saved_b and _body(ops) == "B"
        reads = _track_source_reads(monkeypatch, tmp_path)
        if after_load == "revert_to_a":
            atomic_save("A")
        restarts = _drive_watch(worker, monkeypatch, [None, None, None])
        expected = "A" if after_load == "revert_to_a" else "B"
        assert _body(ops) == expected
        assert restarts == int(after_load == "revert_to_a")
        # One content check, plus a single entry compilation for a real reload.
        assert reads == [target.name] + [entry.name] * restarts
        if source_kind == "import":
            assert not (tmp_path / "__pycache__").exists()


@pytest.mark.parametrize("zero_inode", [False, True])
def test_real_chmod_and_zero_inode_preserve_idle_silence_and_detect_edit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, zero_inode: bool
) -> None:
    helper = tmp_path / "o2_chmod_helper.py"
    helper.write_text('val = "v1"\n', encoding="utf-8")
    entry = tmp_path / "app.py"
    entry.write_text("import palier as p, o2_chmod_helper\np.text(o2_chmod_helper.val)\n", encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    initial = helper.stat()
    if zero_inode:
        real_meta = worker_module._source_meta

        def without_inode(path: Path):
            meta = real_meta(path)
            return None if meta is None else (meta[0], 0, meta[2], meta[3], meta[4])

        monkeypatch.setattr(worker_module, "_source_meta", without_inode)

    with _running(entry) as (worker, app, ops):
        app.run()
        assert _body(ops) == "v1"
        reads = _track_source_reads(monkeypatch, tmp_path)
        seen_after_chmod: list[str] = []

        def do_chmod() -> None:
            assert reads == []
            for path in (entry, helper):
                if os.name == "posix":
                    path.chmod((path.stat().st_mode & 0o777) ^ 0o100)
                else:
                    st = path.stat()
                    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))

        def do_edit() -> None:
            seen_after_chmod.extend(reads)
            staged = tmp_path / "next_helper.py"
            staged.write_text('val = "v2"\n', encoding="utf-8")
            os.utime(staged, ns=(initial.st_atime_ns, initial.st_mtime_ns))
            staged.replace(helper)

        restarts = _drive_watch(worker, monkeypatch, [None, None, do_chmod, None, None, do_edit, None, None])
        assert sorted(seen_after_chmod) == ["app.py", "o2_chmod_helper.py"]
        assert restarts == 1
        assert _body(ops) == "v2"
        assert reads.count("o2_chmod_helper.py") == 2


def test_digest_bound_reads_at_most_limit_plus_one_byte(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    limit = worker_module._DIGEST_MAX_BYTES
    path = tmp_path / "bounded.py"
    chunks: list[tuple[int, int]] = []
    real_open = Path.open

    def counted_open(self, mode="r", *args, **kwargs):
        handle = real_open(self, mode, *args, **kwargs)
        if self != path or mode != "rb":
            return handle

        class _Tracked:
            def __enter__(self):
                handle.__enter__()
                return self

            def __exit__(self, *exc):
                return handle.__exit__(*exc)

            def read(self, n=-1):
                data = handle.read(n)
                chunks.append((n, len(data)))
                return data

        return _Tracked()

    monkeypatch.setattr(Path, "open", counted_open)
    path.write_bytes(b"x" * limit)
    assert worker_module._source_digest(path, limit) is not None
    assert chunks == [(limit + 1, limit)]
    chunks.clear()
    path.write_bytes(b"x" * (limit + 64))
    assert worker_module._source_digest(path, limit + 64) is None
    assert chunks == []
    assert worker_module._source_digest(path, limit) is None
    assert chunks == [(limit + 1, limit + 1)]
