"""Acceptance measurements must not change the business oracle."""

import json
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tools.native import load
from tools.native.billing import Capture


def test_rss_handles_only_an_enumerated_child_exiting(monkeypatch):
    class NoSuchProcess(Exception):
        pass

    parent, gone, survivor = Mock(), Mock(), Mock()
    parent.memory_info.return_value.rss = 10
    parent.children.return_value = [gone, survivor]
    gone.memory_info.side_effect = NoSuchProcess
    survivor.memory_info.return_value.rss = 20
    monkeypatch.setitem(sys.modules, "psutil", SimpleNamespace(Process=lambda pid: parent, NoSuchProcess=NoSuchProcess))
    monkeypatch.setattr(load, "_get", lambda port, endpoint: {"worker_exits": 1})
    assert load._sample(1, 2) == {"worker_exits": 1, "sum_process_rss": 30, "sum_process_rss_partial": True}
    gone.memory_info.side_effect = PermissionError
    with pytest.raises(PermissionError):
        load._sample(1, 2)
    parent.children.return_value = [survivor]
    assert load._sample(1, 2)["sum_process_rss_partial"] is False
    parent.memory_info.side_effect = NoSuchProcess
    with pytest.raises(NoSuchProcess):
        load._sample(1, 2)


@pytest.mark.parametrize("label", ["Sales", "Ventes en € à Montréal"])
@pytest.mark.parametrize("browser", ["chromium", "webkit", "firefox"])
def test_capture_counts_utf8_once_and_reads_original_text(browser, label):
    capture = Capture(browser_name=browser)
    frame = {"op": "set", "kind": "chart", "props": {"mark": "line", "x": [label], "series": [{"values": [1]}]}}
    payload = json.dumps(frame, ensure_ascii=False).encode()
    capture.receive(payload.decode("latin-1" if browser == "firefox" else "utf-8"))
    capture.receive(b'{"op":"hello"}')
    assert capture.curve == [[label], [1]]
    assert capture.deltas == len(payload)
    assert capture.bytes == len(payload) + len(b'{"op":"hello"}')
