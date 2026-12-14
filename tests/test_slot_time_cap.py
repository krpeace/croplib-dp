"""회차 전체 시간 상한과 지점별 진행 로그 (이슈 #156, 결정 0046). 입력은 모두 가짜 값이다.

배경: 2026-12-14 17시 회차와 12/15 02시 회차에서 예보 지점 97곳이 평소 26~36분 대신 110~116분 걸렸다(기상청 응답이 느렸다).
첫 회차는 작업 제한 130분을 넘겨 취소됐고, 그때까지 받은 값을 DB에 하나도 쓰지 못했다(전부 아니면 전무).
또 실행 중에는 로그가 없어 어디가 느린지 알 수 없었다.
규칙: 한 회차는 `SLOT_MAX_S`를 넘기기 전까지만 새 지점을 시작한다. 넘으면 남은 지점은 건너뛰고(예보·관측 모두), 끝낸 지점은
평소대로 DB에 쓴다. 건너뛴 지점은 `forecast_runs` 줄이 없어서 다음 회차가 이어서 한다. 경고에 남기고 회차 실패로는 세지 않는다.
지점 하나를 끝낼 때마다 한 줄 진행 로그를 낸다(표준출력, 바로 flush).
"""

# ruff: noqa: E501

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
sys.path.insert(0, str(Path(__file__).parent / "data"))

from croplib_dp.collectors import water as W  # noqa: E402
from test_collector import ISSUE, ISSUES, KEY, FakeApi, FakeClock  # noqa: E402
from test_obs_all import _slot_db  # noqa: E402
from test_s4a import _dicts_with_nonrep, _main  # noqa: E402

START = "2026-06-10 02:20"  # 정시 회차(발표 + 20분): 서비스 발표가 이미 나와 있어 기다리지 않는다
EXTRA = ("311", "312", "313", "314", "315")  # 예보 지점을 더 늘린다(301 을 복사)


class SlowApi(FakeApi):
    """요청마다 시계를 `per_call`초 앞으로 돌린다(느린 API 흉내). 실제로 기다리지 않는다."""

    def __init__(self, clock, issues, per_call=60.0):
        super().__init__(clock, issues)
        self.per_call = per_call

    def __call__(self, url, timeout):
        self.clock.sleep(self.per_call)
        return super().__call__(url, timeout)


def _dicts():
    d = _dicts_with_nonrep()
    for i, sid in enumerate(EXTRA):
        d.stations[sid] = dict(d.stations["301"], stn_id=sid, name_ko=f"예보{sid}", sort_order=10 + i)
    return d


def _go(per_call=60.0, progress=None, d=None):
    clock = FakeClock(START)
    api = SlowApi(clock, ISSUES, per_call)
    r = W.run_slot("아침", ISSUE, d or _dicts(), KEY, http=api, clock=clock, progress=progress, obs_all=True)
    return r, clock


def _ids(r):
    return [s["stn_id"] for s in r.stations]


def _order(d):
    return W.collect_stations(d) + W.observation_only_stations(d)


# ── 1. 상한 안: 예전과 똑같다 ──────────────────────────────────────────────
def test_a_slot_under_the_cap_runs_every_station_and_says_nothing_about_a_cap():
    r, _ = _go()
    assert _ids(r) == _order(_dicts())
    assert not [w for w in r.warnings if "회차 시간 상한" in w]
    assert "회차 시간 상한" not in W.summary_text(r)


def test_the_cap_is_ninety_minutes_which_leaves_forty_minutes_inside_the_130_minute_job_limit():
    assert W.SLOT_MAX_S == 90 * 60


# ── 2. 상한을 넘으면 끝낸 지점은 남기고 나머지는 건너뛴다 ────────────────────
def test_over_the_cap_the_rest_is_skipped_and_the_finished_stations_are_kept(monkeypatch):
    full, _ = _go()
    monkeypatch.setattr(W, "SLOT_MAX_S", 20 * 60)
    r, _ = _go()
    order = _order(_dicts())
    done = _ids(r)
    assert 0 < len(done) < len(order)
    assert done == order[: len(done)]  # 순서대로 앞에서부터 끝냈고, 중간이 빠지지 않는다
    skipped = order[len(done) :]
    # 끝낸 지점의 결과 줄은 상한이 없을 때와 같다(앞 지점이 달라지지 않는다)
    assert [x for x in r.forecast_runs] == [x for x in full.forecast_runs if x["stn_id"] in done]
    assert {w["stn_id"] for w in r.weather_daily} <= set(done)
    assert not [x for x in r.forecast_runs if x["stn_id"] in skipped]
    assert not r.failed  # 실패로 세지 않는다(5분 뒤 다시 돌리면 같은 상한을 또 쓴다)


def test_the_skipped_stations_are_named_in_the_warning_the_stage_line_and_the_brief(monkeypatch):
    monkeypatch.setattr(W, "SLOT_MAX_S", 20 * 60)
    r, _ = _go()
    skipped = _order(_dicts())[len(_ids(r)) :]
    warn = next(w for w in r.warnings if "회차 시간 상한" in w)
    assert "20분" in warn and f"{len(skipped)}곳" in warn and "다음 회차" in warn
    for sid in skipped:
        assert sid in warn
    text = W.summary_text(r)
    assert warn in text
    stage = next(x for x in text.splitlines() if x.startswith("단계:"))
    assert f"상한으로 건너뜀 {len(skipped)}곳" in stage
    assert warn[:40] in W.brief_text(r)  # 알림 칸(brief)에도 눈에 띈다


def test_observation_only_stations_are_skipped_by_the_slot_cap_too(monkeypatch):
    full, _ = _go()
    fc_only = len(W.collect_stations(_dicts()))
    assert full.obs_n > 0
    # 예보 지점을 끝낸 직후에 상한이 걸리게 한다(관측 전용 지점은 모두 뒤에 도는 단계다)
    monkeypatch.setattr(W, "SLOT_MAX_S", full.fc_seconds - 1)
    r, _ = _go()
    assert r.obs_n == 0 and len(_ids(r)) == fc_only
    assert any("회차 시간 상한" in w and "216" in w for w in r.warnings)


def test_skipped_stations_have_no_forecast_run_so_the_next_slot_picks_them_up(monkeypatch):
    monkeypatch.setattr(W, "SLOT_MAX_S", 20 * 60)
    r, _ = _go()
    d = _dicts()
    ran = {x["stn_id"] for x in r.forecast_runs}
    left = [s for s in W.forecast_stations(d) if s not in ran]
    assert left  # 건너뛴 예보 지점이 있다
    done_rows = [{"stn_id": s, "result": "정시 성공"} for s in ran]
    pending = W.pending_forecast_stations("https://x.supabase.co", "srv", d, ISSUE, _slot_db(done_rows))
    assert pending == left


# ── 3. 진행 로그 ────────────────────────────────────────────────────────
def test_progress_has_one_line_per_finished_station_with_counts_and_times():
    lines = []
    r, _ = _go(progress=lines.append)
    order = _order(_dicts())
    assert len(lines) == len(order) == len(r.stations)
    n = len(order)
    for i, (sid, line) in enumerate(zip(order, lines, strict=True), start=1):
        assert line.startswith(f"[진행] {i}/{n} {sid} ")
        assert "누적" in line and "요청" in line and "초" in line
    assert "예보" in lines[0] and "관측" in lines[-1]


def test_progress_shows_the_slowest_request_so_a_slow_api_can_be_found():
    lines = []
    _go(progress=lines.append)
    assert all("가장 긴" in x for x in lines)


def test_progress_never_contains_the_api_key():
    lines = []
    _go(progress=lines.append)
    assert lines and not any(KEY in x for x in lines)


def test_without_a_progress_callback_nothing_is_printed(capsys):
    _go()
    assert capsys.readouterr().out == ""


def test_main_prints_the_progress_to_stdout_right_away(monkeypatch, tmp_path, capsys):
    _main(monkeypatch, tmp_path, pending=["101", "301"])
    out = capsys.readouterr().out
    lines = [x for x in out.splitlines() if x.startswith("[진행]")]
    assert lines and "101" in lines[0]
    assert out.index("[진행]") < out.index("# 물 수집")  # 요약보다 먼저(끝나기 전에 보인다)


def test_print_progress_flushes(capsys, monkeypatch):
    flushed = []
    monkeypatch.setattr(sys.stdout, "flush", lambda: flushed.append(1))
    W.print_progress("[진행] 1/1 101 춘천")
    assert flushed and capsys.readouterr().out == "[진행] 1/1 101 춘천\n"
