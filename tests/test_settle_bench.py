"""scripts/bench.py refuses the real screen (:0) unless --i-know."""
from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path

import pytest

BENCH = Path(__file__).resolve().parent.parent / "scripts" / "bench.py"


def load():
    spec = importlib.util.spec_from_file_location("bench", BENCH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.parametrize("disp", [":0", ":0.0", "localhost:0"])
def test_refuses_display_zero(disp, monkeypatch, capsys):
    bench = load()
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: pytest.fail("started the test window"))
    assert bench.main(["--display", disp]) == 2
    assert "refusing" in capsys.readouterr().err


def test_default_display_comes_from_env(monkeypatch, capsys):
    bench = load()
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: pytest.fail("started the test window"))
    assert bench.main([]) == 2


def test_percentiles():
    bench = load()
    xs = list(range(1, 11))
    assert bench.pct(xs, 0.9) == 9 and bench.pct(xs, 0.5) in (5, 6)
