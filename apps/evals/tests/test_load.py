"""The load test (D44): its pieces, and a small real run (server process, websocket callers,
then SIGTERM mid-call) with no gateway, so it needs no infrastructure and calls no provider."""

import asyncio

import numpy as np

from evals import load


def test_mu_law_encoding_matches_g711() -> None:
    assert load.ulaw_encode(np.array([0])) == b"\xff"  # silence
    assert load.ulaw_encode(np.array([32767])) == b"\x80"  # loudest positive
    assert load.ulaw_encode(np.array([-32768])) == b"\x00"  # loudest negative
    assert len(load.SPEECH) == len(load.SILENCE) == load.FRAME_SAMPLES
    assert load.SILENCE == b"\xff" * load.FRAME_SAMPLES and load.SPEECH != load.SILENCE


def test_percentiles_are_nearest_rank() -> None:
    values = [float(v) for v in range(1, 101)]
    assert (load.pct(values, 50), load.pct(values, 95), load.pct(values, 99)) == (50, 95, 99)
    assert load.pct([7.0], 99) == 7.0
    assert np.isnan(load.pct([], 50))


def test_a_level_row_reports_every_measure() -> None:
    lv = load.Level(calls=2, ok=2, failed=[], client_ttfa=[700, 800], pipeline_ttfa=[400, 500],
                    gateway_ms=[10, 20], lag_p99_ms=3, lag_max_ms=9, cpu_pct=12, server_errors=0,
                    seconds=30)  # fmt: skip
    assert lv.row() == (
        "| 2 | 2/2 | 700 / 800 / 800 | 400 / 500 / 500 | 10 / 20 / 20 | 3 / 9 | 12% | 0 | 0 |"
    )


FAST = load.Delays(speech_cps=60)  # the fake voice speaks 4x faster: CI's 60 s per test
PATIENT = ("Pat Example", "1980-01-02")


def test_a_small_load_run_completes() -> None:
    lines = load.caller_lines(PATIENT)
    server = load.start_server(gateway="none", patient=PATIENT, delays=FAST)
    try:
        level = asyncio.run(load.run_level(server, 2, lines, ramp_s=0.5, caller="+12025550199"))
        assert level.ok == 2, level.failed
        assert len(level.client_ttfa) == 2 * len(lines)
        assert level.pipeline_ttfa and level.server_errors == 0
        # Heard by the caller = pipeline + the fake end-of-turn wait (300 ms), give or take.
        gap = float(np.median(level.client_ttfa) - np.median(level.pipeline_ttfa))
        assert 200 < gap < 600, gap
    finally:
        _stop(server)


def test_sigterm_mid_call_lets_the_calls_finish_then_exits() -> None:
    lines = load.caller_lines(PATIENT)
    server = load.start_server(gateway="none", patient=PATIENT, delays=FAST)
    try:
        drain = asyncio.run(load.run_drain(server, 2, lines, "+12025550199", after_s=3))
        assert drain.ok(), drain  # both finished, health 503, a new call refused, exit code 0
        assert drain.exit_after_last_call_s < 5  # it left as soon as the calls had ended
    finally:
        _stop(server)


def _stop(server: load.ServerProcess) -> None:
    if server.proc.poll() is None:
        server.proc.kill()
