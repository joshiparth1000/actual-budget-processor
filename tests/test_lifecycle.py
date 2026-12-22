import json
import os
import signal
import subprocess
import sys
import time
from unittest.mock import Mock

import pytest
import uvicorn

from budget import main
from budget.log import Formatter


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT])
def test_signal_no_replay(monkeypatch, sig):
    replay = Mock(side_effect=PermissionError(13, "denied"))
    monkeypatch.setattr(signal, "raise_signal", replay)
    original = signal.getsignal(sig)
    server = main.ProcessorServer(uvicorn.Config("unused"))
    with server.capture_signals():
        signal.getsignal(sig)(sig, None)
        assert server.should_exit
    assert signal.getsignal(sig) == original
    replay.assert_not_called()


@pytest.mark.parametrize("phase", ["startup", "runtime", "shutdown"])
def test_error_phase_and_redaction(phase, monkeypatch, caplog):
    def fail(server):
        server.phase = phase
        raise PermissionError(13, "confidential", "/hidden/secret")

    monkeypatch.setattr(main, "make_app", lambda env: Mock())
    monkeypatch.setattr(main.ProcessorServer, "run", fail)
    assert main.run({}) == 1
    line = Formatter().format(caplog.records[-1])
    record = json.loads(line)
    assert record["event"] == phase + "_failed"
    assert record["error"] == "PermissionError" and record["errno"] == 13
    assert (
        record["function"] == "fail"
        and record["file"] == "test_lifecycle.py"
        and record["line"] > 0
    )
    assert "confidential" not in line and "secret" not in line


def test_real_sigterm(tmp_path):
    # An ephemeral port prevents conflict with a developer's running instance.
    script = """
import os
from budget import main
main.configure()
raise SystemExit(main.run(os.environ,port=0))
"""
    env = dict(
        PATH=os.environ["PATH"],
        DATA_DIR=str(tmp_path),
        MODE="dry-run",
        SCHEDULER_ENABLED="false",
        SIGNING_KEY="x" * 40,
        BUDGET_ID="test",
        PUBLIC_URL="https://invalid.example",
    )
    path = tmp_path / "output"
    with (
        path.open("w") as output,
        subprocess.Popen(
            [sys.executable, "-c", script], env=env, stdout=output, stderr=output
        ) as proc,
    ):
        try:
            deadline = time.monotonic() + 20
            while '"event": "started"' not in path.read_text():
                assert proc.poll() is None and time.monotonic() < deadline, (
                    path.read_text()
                )
                time.sleep(0.05)
            proc.terminate()
            assert proc.wait(timeout=10) == 0, path.read_text()
        finally:
            if proc.poll() is None:
                proc.kill()
    events = [json.loads(line)["event"] for line in path.read_text().splitlines()]
    assert events.count("shutdown_started") == events.count("shutdown_complete") == 1
    assert not any(e.endswith("_failed") for e in events)


@pytest.mark.parametrize("stage", ["startup", "shutdown"])
def test_lifespan_failure_nonzero(tmp_path, monkeypatch, stage, caplog):
    monkeypatch.setattr("budget.work.Queue.start", lambda self: None)
    from budget.scheduler import BackgroundScheduler

    def fail(*args, **kwargs):
        raise PermissionError(13, "private error")

    monkeypatch.setattr(
        BackgroundScheduler, "start", fail if stage == "startup" else lambda self: None
    )
    monkeypatch.setattr(BackgroundScheduler, "shutdown", fail)

    async def stop(self):
        self.should_exit = True

    monkeypatch.setattr(main.ProcessorServer, "main_loop", stop)
    env = dict.fromkeys(
        (
            "CLIENT_ID",
            "CLIENT_SECRET",
            "REFRESH_TOKEN",
            "ACTUAL_KEY",
            "REVIEW_TO",
            "LITELLM_KEY",
            "BUDGET_ID",
        ),
        "test",
    )
    env.update(
        PUBLIC_URL="https://invalid.example",
        LITELLM_URL="https://invalid.example",
        SIGNING_KEY="x" * 40,
        DATA_DIR=str(tmp_path),
    )
    assert main.run(env, port=0) == 1
    assert [
        r.event
        for r in caplog.records
        if hasattr(r, "event") and r.event.endswith("_failed")
    ] == [stage + "_failed"]
