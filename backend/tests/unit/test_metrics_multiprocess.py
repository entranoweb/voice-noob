"""Metrics across several worker processes (gunicorn runs up to 8).

Each test starts real processes: prometheus_client picks its storage when it is
imported, so the multiprocess path cannot be exercised by patching.
"""

from __future__ import annotations

import multiprocessing
import os
import runpy
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from prometheus_client.parser import text_string_to_metric_families

from app.monitoring import loop_lag, metrics

CONF = Path(__file__).resolve().parents[2] / "gunicorn.conf.py"


def _worker(started: Any, release: Any, initiated: int, completed: int, refused: int) -> None:
    """Runs in a fresh process: record some calls, then stay alive until released."""
    from app.monitoring import metrics as m

    m.settings.ENABLE_PROMETHEUS_METRICS = True
    for _ in range(initiated):
        m.record_call_initiated("agent-a")
    for _ in range(completed):
        m.record_call_completed("agent-a", 10.0)
    for _ in range(refused):
        m.record_call_refused("telnyx", "webhook")
    started.set()
    release.wait(30)


def _samples(payload: bytes) -> dict[tuple[str, tuple[tuple[str, str], ...]], float]:
    out: dict[tuple[str, tuple[tuple[str, str], ...]], float] = {}
    for family in text_string_to_metric_families(payload.decode()):
        for s in family.samples:
            out[(s.name, tuple(sorted(s.labels.items())))] = s.value
    return out


def _total(samples: dict[Any, float], name: str) -> float:
    return sum(v for (n, _), v in samples.items() if n == name)


class _Workers:
    def __init__(self) -> None:
        self.ctx = multiprocessing.get_context("spawn")
        self.procs: list[Any] = []
        self.release = self.ctx.Event()

    def start(self, initiated: int, completed: int, refused: int) -> Any:
        started = self.ctx.Event()
        p = self.ctx.Process(
            target=_worker, args=(started, self.release, initiated, completed, refused)
        )
        p.start()
        assert started.wait(60), "worker did not start"
        self.procs.append(p)
        return p

    def stop(self) -> None:
        self.release.set()
        for p in self.procs:
            p.join(30)


@pytest.fixture
def multiproc_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    d = tmp_path / "prom"
    d.mkdir()
    monkeypatch.setenv("PROMETHEUS_MULTIPROC_DIR", str(d))
    return d


@pytest.fixture
def workers() -> Any:
    w = _Workers()
    yield w
    w.stop()


def test_two_processes_sum_counters(multiproc_dir: Path, workers: _Workers) -> None:
    workers.start(initiated=3, completed=0, refused=1)
    workers.start(initiated=4, completed=0, refused=2)

    samples = _samples(metrics.render_metrics())

    assert _total(samples, "synthiq_calls_initiated_total") == 7
    assert _total(samples, "synthiq_calls_refused_total") == 3


def test_metrics_route_reports_the_sum_across_workers(
    multiproc_dir: Path, workers: _Workers, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Through the real route: auth, content type and the summed count."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    workers.start(initiated=3, completed=0, refused=1)
    workers.start(initiated=4, completed=0, refused=2)
    monkeypatch.setattr(metrics.settings, "METRICS_TOKEN", "scrape-secret")
    monkeypatch.setattr(metrics.settings, "ENABLE_PROMETHEUS_METRICS", True)
    app = FastAPI()
    app.include_router(metrics.get_metrics_router())

    response = TestClient(app).get("/metrics", headers={"Authorization": "Bearer scrape-secret"})

    assert response.status_code == 200
    assert "text/plain" in response.headers["content-type"]
    samples = _samples(response.content)
    assert _total(samples, "synthiq_calls_initiated_total") == 7
    assert _total(samples, "synthiq_calls_refused_total") == 3


def test_active_calls_gauge_sums_live_workers_and_drops_dead_ones(
    multiproc_dir: Path, workers: _Workers
) -> None:
    workers.start(initiated=3, completed=1, refused=0)  # 2 active
    second_release = workers.ctx.Event()
    started = workers.ctx.Event()
    p2 = workers.ctx.Process(target=_worker, args=(started, second_release, 5, 0, 0))
    p2.start()
    assert started.wait(60)

    assert _total(_samples(metrics.render_metrics()), "synthiq_active_calls_current") == 7

    second_release.set()
    p2.join(30)
    # What gunicorn's child_exit does for the dead worker.
    from prometheus_client import multiprocess

    multiprocess.mark_process_dead(p2.pid)

    samples = _samples(metrics.render_metrics())
    assert _total(samples, "synthiq_active_calls_current") == 2
    # Counters survive the worker: the calls it took still happened.
    assert _total(samples, "synthiq_calls_initiated_total") == 8


def test_unset_env_serves_this_process_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PROMETHEUS_MULTIPROC_DIR", raising=False)
    with patch.object(metrics.settings, "ENABLE_PROMETHEUS_METRICS", True):
        metrics.record_call_refused("twilio", "socket")
    samples = _samples(metrics.render_metrics())
    assert _total(samples, "synthiq_calls_refused_total") >= 1
    assert ("synthiq_calls_refused_total", (("provider", "twilio"), ("stage", "socket"))) in samples


def test_gauge_is_declared_with_a_live_mode() -> None:
    assert metrics.ACTIVE_CALLS._multiprocess_mode == "livesum"


def test_loop_lag_says_which_process_answered() -> None:
    assert loop_lag.snapshot()["pid"] == os.getpid()


def test_gunicorn_master_wipes_the_dir_and_reaps_dead_workers(
    multiproc_dir: Path,
) -> None:
    (multiproc_dir / "counter_123.db").write_bytes(b"stale")
    conf = runpy.run_path(str(CONF))

    conf["on_starting"](object())
    assert list(multiproc_dir.iterdir()) == []

    (multiproc_dir / "gauge_livesum_999.db").write_bytes(b"x")
    conf["child_exit"](object(), type("W", (), {"pid": 999})())
    assert not (multiproc_dir / "gauge_livesum_999.db").exists()


def test_gunicorn_hooks_do_nothing_without_the_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PROMETHEUS_MULTIPROC_DIR", raising=False)
    conf = runpy.run_path(str(CONF))
    conf["on_starting"](object())
    conf["child_exit"](object(), type("W", (), {"pid": 1})())


def test_compose_sets_the_dir_on_a_tmpfs() -> None:
    import yaml

    path = Path(__file__).resolve().parents[3] / "docker-compose.prod.yml"
    backend = yaml.safe_load(path.read_text())["services"]["backend"]
    directory = backend["environment"]["PROMETHEUS_MULTIPROC_DIR"]
    assert any(t.split(":")[0] == directory for t in backend["tmpfs"])
