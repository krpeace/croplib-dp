"""느린 날 뒤쪽 지점이 계속 밀리지 않게 (이슈 #159, 결정 0047). 입력은 모두 가짜 값이다.

배경: 2026-12-30 02시 회차가 90분 상한까지 39곳만 끝냈고, 다시 돌 때도 「지연 수집」으로 이미 받은 앞쪽 지점부터 또 돌아
뒤쪽 58곳은 한 번도 차례가 오지 않았다. 다시 실행은 작업 제한 130분을 넘겨 취소돼 받은 값도 버려졌다.
기상청 연결은 붙지 않을 때 한 번에 30초를 기다렸다.
"""

# ruff: noqa: E501

import sys
from pathlib import Path

import pytest
import requests

sys.path.insert(0, str(Path(__file__).parent))
sys.path.insert(0, str(Path(__file__).parent / "data"))

from croplib_dp.collectors import water as W  # noqa: E402
from croplib_dp.io import kma  # noqa: E402
from test_collector import ISSUE, ISSUES, KEY, FakeClock  # noqa: E402
from test_obs_all import _main_env, _slot_db  # noqa: E402
from test_slot_time_cap import EXTRA, SlowApi, _dicts  # noqa: E402

URL = "https://x.supabase.co"


def _pending(runs):
    return W.pending_forecast_stations(URL, "srv", _dicts(), ISSUE, _slot_db(runs))


# ── 1. 다시 도는 순서 ────────────────────────────────────────────────────
def test_stations_without_a_run_go_first_then_failed_then_backup_then_late():
    runs = [
        {"stn_id": "101", "result": "지연 수집"},
        {"stn_id": "301", "result": "백업: 직전 발표"},
        {"stn_id": "311", "result": "실패"},
        {"stn_id": "312", "result": "정시 성공"},
    ]
    assert _pending(runs) == ["313", "314", "315", "311", "301", "101"]


def test_the_set_of_pending_stations_is_the_same_as_before():
    runs = [{"stn_id": "101", "result": "지연 수집"}, {"stn_id": "312", "result": "정시 성공"}]
    assert set(_pending(runs)) == set(W.forecast_stations(_dicts())) - {"312"}


def test_without_any_run_the_order_is_the_usual_one():
    assert _pending([]) == W.forecast_stations(_dicts())


# ── main 으로 한 회차 돌리기 ─────────────────────────────────────────────
def _main(monkeypatch, tmp_path, clock, runs, per_call=0.0, event="schedule"):
    d = _dicts()
    calls = _main_env(monkeypatch, d, clock, SlowApi(clock, ISSUES, per_call), switch=None)
    got = []
    inner = W.run_slot

    def run_slot(*a, **k):
        r = inner(*a, **k)
        got.append((k, r))
        return r

    monkeypatch.setattr(W, "run_slot", run_slot)
    real = W.pending_forecast_stations
    monkeypatch.setattr(
        W, "pending_forecast_stations", lambda b, s, d, i, http=None: real(b, s, d, i, _slot_db(runs))
    )
    argv = ["--slot", "2026-06-10 02", "--out", str(tmp_path), "--event", event]
    return W.main(argv), got, calls


def test_when_every_station_is_still_pending_the_unreached_ones_run_first(monkeypatch, tmp_path):
    """12/30 그대로: 앞쪽은 전부 「지연 수집」, 뒤쪽은 기록 없음 → 전부 미완료지만 뒤쪽이 먼저 돈다."""
    runs = [{"stn_id": s, "result": "지연 수집"} for s in ("101", "301")]
    _, got, _ = _main(monkeypatch, tmp_path, FakeClock("2026-06-10 07:40"), runs)
    assert [s["stn_id"] for s in got[0][1].stations] == [*EXTRA, "101", "301"]


def test_two_capped_runs_in_a_row_reach_every_station(monkeypatch, tmp_path):
    clock = FakeClock("2026-06-10 07:40")
    monkeypatch.setattr(W, "SLOT_MAX_S", 25 * 60)
    _, got, _ = _main(monkeypatch, tmp_path / "a", clock, [], per_call=60.0)
    first = got[0][1]
    assert first.slot_skipped
    runs = [{"stn_id": x["stn_id"], "result": x["result"]} for x in first.forecast_runs]
    assert {x["result"] for x in runs} == {"지연 수집"}
    monkeypatch.undo()
    _, got, _ = _main(monkeypatch, tmp_path / "b", clock, runs, per_call=60.0)
    second = [s["stn_id"] for s in got[0][1].stations]
    assert second[: len(first.slot_skipped)] == first.slot_skipped


# ── 2. 다시 실행의 시간 상한 ──────────────────────────────────────────────
def test_the_second_run_of_a_job_stops_before_the_job_limit_and_still_writes(monkeypatch, tmp_path):
    clock = FakeClock("2026-06-10 07:40")
    _main(monkeypatch, tmp_path, clock, [])
    monkeypatch.undo()
    clock.sleep(97 * 60)  # 첫 실행 92분 + 5분 쉼
    t0 = clock.now()
    _, got, calls = _main(monkeypatch, tmp_path, clock, [], per_call=60.0)
    k, r = got[0]
    assert 0 < k["max_s"] <= (110 - 97) * 60
    assert r.stations and r.slot_skipped  # 일부만 하고 멈춤
    assert len(calls) == 1  # 끝낸 지점은 쓴다
    assert any("회차 시간 상한(12분)" in w or "회차 시간 상한(13분)" in w for w in r.warnings)
    assert (clock.now() - t0).total_seconds() < (130 - 97) * 60


def test_the_first_run_keeps_the_ninety_minute_cap(monkeypatch, tmp_path):
    _, got, _ = _main(monkeypatch, tmp_path, FakeClock("2026-06-10 07:40"), [])
    assert got[0][0]["max_s"] == 90 * 60


def test_a_quick_first_failure_leaves_the_second_run_its_full_cap(monkeypatch, tmp_path):
    clock = FakeClock("2026-06-10 07:40")
    _main(monkeypatch, tmp_path, clock, [])
    monkeypatch.undo()
    clock.sleep(10 * 60)
    _, got, _ = _main(monkeypatch, tmp_path, clock, [])
    assert got[0][0]["max_s"] == 90 * 60


def test_no_time_left_ends_with_a_message_instead_of_an_empty_success(monkeypatch, tmp_path, capsys):
    clock = FakeClock("2026-06-10 07:40")
    _main(monkeypatch, tmp_path, clock, [])
    monkeypatch.undo()
    clock.sleep(115 * 60)
    code, got, calls = _main(monkeypatch, tmp_path, clock, [])
    assert code == 1 and got == [] and calls == []
    assert "남은 시간이 없어" in capsys.readouterr().out


def test_an_old_start_record_from_another_job_is_ignored(monkeypatch, tmp_path):
    clock = FakeClock("2026-06-10 07:40")
    _main(monkeypatch, tmp_path, clock, [])
    monkeypatch.undo()
    clock.sleep(5 * 3600)
    _, got, _ = _main(monkeypatch, tmp_path, clock, [])
    assert got[0][0]["max_s"] == 90 * 60


# ── 3. 연결 대기 ─────────────────────────────────────────────────────────
class _Resp:
    status_code, content = 200, b"{}"


def _fake_get(monkeypatch, *outcomes):
    seen, left = [], list(outcomes)

    def get(url, timeout):
        seen.append(timeout)
        o = left.pop(0)
        if isinstance(o, Exception):
            raise o
        return o

    monkeypatch.setattr(requests, "get", get)
    return seen


def test_a_connect_timeout_is_short_and_connects_again_right_away(monkeypatch):
    seen = _fake_get(monkeypatch, requests.exceptions.ConnectTimeout("x"), _Resp())
    assert kma.http_get("http://x", 30) == (200, b"{}")
    assert seen == [(5, 30), (5, 30)]  # 연결 5초, 응답 대기는 30초 그대로


def test_two_connect_timeouts_in_a_row_are_raised_so_the_usual_retries_take_over(monkeypatch):
    seen = _fake_get(monkeypatch, *[requests.exceptions.ConnectTimeout("x")] * 3)
    with pytest.raises(requests.exceptions.ConnectTimeout):
        kma.http_get("http://x", 30)
    assert len(seen) == 2


@pytest.mark.parametrize("err", [requests.exceptions.ReadTimeout, requests.exceptions.ConnectionError])
def test_other_errors_are_not_repeated_here(monkeypatch, err):
    seen = _fake_get(monkeypatch, err("x"), _Resp())
    with pytest.raises(err):
        kma.http_get("http://x", 30)
    assert len(seen) == 1


def test_the_error_text_after_connect_timeouts_never_has_the_key(monkeypatch):
    boom = requests.exceptions.ConnectTimeout(f"url: /a?serviceKey={KEY}&pageNo=1")
    _fake_get(monkeypatch, boom, boom)
    res = kma.fetch_vilage(KEY, ISSUE, 73, 134)
    assert res["status"] == "retry" and "ConnectTimeout" in res["error"] and KEY not in res["error"]
