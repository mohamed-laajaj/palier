"""The outer launcher owns the process group, including the nested server."""

import argparse
import os
import signal
import sys
from unittest.mock import patch

import pytest
from palier import cli


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX process groups")
def test_uv_forwards_once_then_forces_the_whole_group(tmp_path, monkeypatch):
    script = tmp_path / "app.py"
    script.write_text('# /// script\n# requires-python = ">=3.11"\n# ///\n')
    monkeypatch.setattr(cli.shutil, "which", lambda _: "/bin/uv")
    args = argparse.Namespace(script=script, host="127.0.0.1", port=8600)
    with (
        patch.object(cli.subprocess, "Popen") as start,
        patch.object(os, "killpg") as group,
    ):
        child = start.return_value
        child.poll.return_value = None

        def wait():
            for sig in (signal.SIGTERM, signal.SIGINT):
                signal.getsignal(sig)(sig, None)
            child.poll.return_value = -signal.SIGKILL
            return -signal.SIGKILL

        child.wait.side_effect = wait
        assert cli.run(args) == -signal.SIGKILL
        child.terminate.assert_called_once_with()
        group.assert_called_once_with(child.pid, signal.SIGKILL)
        assert start.call_args.kwargs["start_new_session"]

        # uv started the inner CLI in the group that the outer CLI owns.
        monkeypatch.setattr(os, "getppid", os.getpgrp)
        env = start.call_args.kwargs["env"]
        child.wait.side_effect = None
        child.wait.return_value = 0
        command = [cli.SERVER, args.host, "8600", sys.executable, str(script)]
        assert cli._run_managed(command, env) == 0
        assert not start.call_args.kwargs["start_new_session"]
