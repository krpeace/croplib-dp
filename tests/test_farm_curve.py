"""농장 물 계수 곡선 값: `farm_calc_status` 의 Kc 꼭짓점 · 단계 경계 (CropMon v2.6, 이슈 #141).

입력은 모두 가짜 값이다. 가짜 DB 의 상태 줄은 받은 열만 고친다(PostgREST merge-duplicates 와 같다).
"""

# ruff: noqa: E501, F811  (한글은 전각이라 긴 줄로 셈 · world 는 다른 시험 파일에서 가져온 fixture)

import copy
import datetime as dt
import json
import sys
from dataclasses import replace
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from croplib_dp.core.farm_water import (  # noqa: E402
    CURVE_COLS,
    empty_curve,
    kc_curve,
)
from croplib_dp.core.kc import StageClimate, adjust_crop, stage_climate  # noqa: E402
from croplib_dp.core.water_balance import CropParams  # noqa: E402
from croplib_dp.io.contract import KC_RANGE, SPECS, check_rows  # noqa: E402
from croplib_dp.io.dictionaries import crop_height, crop_params  # noqa: E402
from croplib_dp.io.farm_db import FarmDb  # noqa: E402
from test_farm_calc import (  # noqa: E402
    FARM,
    FARM2,
    farm,
    fseason,
    go,
    make_db,
    world,  # noqa: F401  (fixture)
)

APRIL = dt.date(2026, 4, 1)
DAY = dt.timedelta(days=1)
SID = "s-" + FARM[:4]

COLS = (
    "kc_ini",
    "kc_mid_adj",
    "kc_end_adj",
    "kc_mid_final",
    "kc_end_final",
    "dev_start",
    "mid_start",
    "late_start",
    "season_end",
    "curve_farm_season_id",
)


def lens(a, b, c, d):
    return dict(l_ini_d=a, l_dev_d=b, l_mid_d=c, l_late_d=d)


def end_of(start: str, total: int) -> str:
    return (dt.date.fromisoformat(start) + dt.timedelta(days=total - 1)).isoformat()


def curve_of(db, fid=FARM) -> dict:
    return {k: db.st[fid][k] for k in COLS}


def crop_of_curve(c: dict, start: str) -> CropParams:
    """저장한 곡선 값만으로 CropParams 를 되만든다(화면이 곡선을 그리는 재료)"""
    s = dt.date.fromisoformat(start)
    dev, mid, late, end = (
        dt.date.fromisoformat(c[k]) for k in ("dev_start", "mid_start", "late_start", "season_end")
    )
    return CropParams(
        season_start=s,
        l_ini=(dev - s).days,
        l_dev=(mid - dev).days,
        l_mid=(late - mid).days,
        l_late=(end - late).days + 1,
        kc_ini=c["kc_ini"],
        kc_mid=c["kc_mid_adj"],
        kc_end=c["kc_end_adj"],
    )


def expected_crop(world, crop0=None):
    """수집기와 따로, 사전 · 관측에서 곧바로 만든 보정 Kc"""
    d = world["d"]
    scen = dict(
        crop_id="apple",
        season_type_id="apple-main",
        kc_set_id=next(
            k for k, r in d.kc_sets.items() if r.get("crop_id") == "apple" and r.get("is_default")
        ),
        season_start="2026-04-01",
    )
    crop0 = crop0 or crop_params(d, scen)
    weather = [
        dict(date=dt.date.fromisoformat(str(w["date"])[:10]), u2_ms=w["u2_ms"], rh_min_pct=w["rh_min_pct"])
        for w in world["weather"]
        if str(w["date"])[:10] >= "2026-04-01"
    ]
    return crop_params(d, scen), adjust_crop(crop0, stage_climate(weather, crop0), crop_height(d, scen))


# ── 순수 함수 ───────────────────────────────────────────────────────────────
# 시작 4/1, 단계 20 · 70 · 90 · 30 → 발육 4/21, 중기 6/30, 후기 9/28, 끝 10/27
BASE = CropParams(
    season_start=APRIL, l_ini=20, l_dev=70, l_mid=90, l_late=30, kc_ini=0.5, kc_mid=1.2, kc_end=0.9
)
MID_END, LATE_END = dt.date(2026, 9, 27), dt.date(2026, 10, 27)
FULL = StageClimate(u2_mid=2.0, rh_mid=50.0, u2_end=2.0, rh_end=50.0, n_mid=30, n_end=30)


def test_curve_columns_are_the_contract_ten():
    assert CURVE_COLS == COLS
    assert empty_curve() == {k: None for k in COLS}


def test_kc_curve_takes_the_vertices_and_boundaries_from_the_crop():
    c = kc_curve(BASE, FULL, dt.date(2026, 6, 10))
    assert set(c) == set(COLS) - {"curve_farm_season_id"}
    assert (c["kc_ini"], c["kc_mid_adj"], c["kc_end_adj"]) == (0.5, 1.2, 0.9)
    assert (c["dev_start"], c["mid_start"], c["late_start"], c["season_end"]) == (
        dt.date(2026, 4, 21),
        dt.date(2026, 6, 30),
        dt.date(2026, 9, 28),
        LATE_END,
    )
    assert BASE.kc(c["dev_start"] - DAY) == BASE.kc_ini
    assert BASE.kc(c["mid_start"]) == BASE.kc(c["late_start"] - DAY) == BASE.kc_mid
    assert BASE.kc(c["season_end"]) == pytest.approx(BASE.kc_end)


@pytest.mark.parametrize(
    "today,mid_final,end_final",
    [
        (dt.date(2026, 8, 1), False, False),  # 중기 진행 중(관측은 충분)
        (MID_END, False, False),  # 중기 끝 = 오늘
        (MID_END + DAY, True, False),  # 중기 끝 = 어제
        (LATE_END, True, False),  # 후기 끝 = 오늘
        (LATE_END + DAY, True, True),  # 후기 끝 = 어제
    ],
)
def test_final_needs_the_stage_to_have_ended_by_yesterday(today, mid_final, end_final):
    c = kc_curve(BASE, FULL, today)
    assert (c["kc_mid_final"], c["kc_end_final"]) == (mid_final, end_final)


def _weather(n_u2: int, n_rh: int, start: dt.date) -> list[dict]:
    return [
        dict(date=start + i * DAY, u2_ms=2.0 if i < n_u2 else None, rh_min_pct=50.0 if i < n_rh else None)
        for i in range(max(n_u2, n_rh))
    ]


@pytest.mark.parametrize(
    "n_u2,n_rh,final",
    [(10, 10, True), (30, 30, True), (9, 9, False), (30, 9, False), (9, 30, False), (0, 0, False)],
)
def test_final_needs_ten_days_of_both_wind_and_min_humidity(n_u2, n_rh, final):
    mid_start, late_start = dt.date(2026, 6, 30), dt.date(2026, 9, 28)
    climate = stage_climate(_weather(n_u2, n_rh, mid_start) + _weather(n_u2, n_rh, late_start), BASE)
    c = kc_curve(BASE, climate, LATE_END + DAY)
    assert (c["kc_mid_final"], c["kc_end_final"]) == (final, final)


def test_each_stage_is_judged_on_its_own_observations():
    climate = replace(FULL, u2_end=None)
    c = kc_curve(BASE, climate, LATE_END + DAY)
    assert (c["kc_mid_final"], c["kc_end_final"]) == (True, False)


# ── ① 작기 중: 저장한 곡선이 같은 회차 물수지의 Kc 와 같다 ─────────────────────────
def test_in_season_curve_matches_the_kc_of_the_same_run(world):
    db = make_db(world, [farm()], [fseason()])
    res = go(db, world)
    assert res.n_ok == 1 and not res.failed
    c = curve_of(db)
    table, adjusted = expected_crop(world)
    assert c["curve_farm_season_id"] == SID and c["season_end"] == "2026-10-27"
    assert c["kc_ini"] == table.kc_ini
    assert (c["kc_mid_adj"], c["kc_end_adj"]) == (adjusted.kc_mid, adjusted.kc_end)  # 반올림하지 않는다
    assert (c["kc_mid_final"], c["kc_end_final"]) == (False, False)
    assert json.loads(json.dumps(c)) == c  # 날짜는 글자로
    drawn = crop_of_curve(c, "2026-04-01")
    assert drawn == adjusted
    for day, row in db.farm_daily(FARM).items():
        assert row["kc"] == pytest.approx(drawn.kc(dt.date.fromisoformat(day)), rel=1e-12), day
    assert drawn.kc(drawn.season_start + 400 * DAY) == 0.0


# ── ③ 단계 일수를 덮어쓴 농장: 경계가 그 일수대로 + 중기 · 후기까지 지난 작기 ──────────────
def test_member_stage_days_move_the_boundaries_and_all_stages_match_the_daily_kc(world):
    # 4/1 시작, 10 · 10 · 20 · 40일 → 발육 4/11, 중기 4/21, 후기 5/11, 끝 6/19 (오늘 6/10 은 후기)
    end = end_of("2026-04-01", 80)
    db = make_db(world, [farm(**lens(10, 10, 20, 40))], [fseason(end=end)])
    assert go(db, world).n_ok == 1
    c = curve_of(db)
    assert (c["dev_start"], c["mid_start"], c["late_start"], c["season_end"]) == (
        "2026-04-11",
        "2026-04-21",
        "2026-05-11",
        "2026-06-19",
    )
    table, _ = expected_crop(world)
    _, adjusted = expected_crop(world, replace(table, l_ini=10, l_dev=10, l_mid=20, l_late=40))
    drawn = crop_of_curve(c, "2026-04-01")
    assert drawn == adjusted
    daily = db.farm_daily(FARM)
    assert "2026-05-20" in daily  # 후기 날이 있다
    for day, row in daily.items():
        assert row["kc"] == pytest.approx(drawn.kc(dt.date.fromisoformat(day)), rel=1e-12), day
    # 중기(4/21~5/10)는 끝났고 관측이 있다 → 확정, 후기는 진행 중 → 잠정
    assert (c["kc_mid_final"], c["kc_end_final"]) == (True, False)


# ── ④ 실패 회차: kc 키를 보내지 않아 지난 값이 남는다 ────────────────────────────
def _spy_status(db):
    sent = []
    orig = db.put_status

    def spy(farm_id, done_at, result, error, calc_version, curve=None):
        sent.append((farm_id, result, curve))
        orig(farm_id, done_at, result, error, calc_version, curve)

    db.put_status = spy
    return sent


OLD = {k: f"old-{k}" for k in COLS}


def _db_with_old_curve(world, f, season=None, **kw):
    db = make_db(world, [f], [season or fseason()], **kw)
    db.st[FARM].update(OLD)
    return db


def _db_write_fails(db):
    def boom(table, rows):
        raise RuntimeError("down")

    db.upsert = boom


def _unexpected_error(db):
    def boom(*a, **k):
        raise KeyError("x")

    db.weather = boom


@pytest.mark.parametrize(
    "kw,break_db,error",
    [
        (dict(irrigation_method="flood"), None, "관수 방식 값을 읽지 못함"),
        (dict(l_ini_d=10), None, "단계 일수 값이 올바르지 않음"),
        (dict(irrigated_area_m2=0), None, "관수 면적 값이 올바르지 않음"),
        ({}, _db_write_fails, "DB 쓰기 실패"),
        ({}, _unexpected_error, "계산 오류(KeyError)"),
    ],
)
def test_failed_runs_send_no_curve_columns_and_keep_the_old_values(world, kw, break_db, error):
    db = _db_with_old_curve(world, farm(**kw))
    if break_db:
        break_db(db)
    sent = _spy_status(db)
    res = go(db, world)
    assert res.n_failed == 1 and db.st[FARM]["error"] == error
    assert sent == [(FARM, "failed", None)]
    assert curve_of(db) == OLD


def test_curve_out_of_range_fails_only_that_farm_and_writes_no_result_rows(world):
    # 후기 Kc 만 범위를 벗어난 가짜 사전: 오늘은 발육 단계라 물수지 · 전망 줄은 범위 안이고 곡선 검사만 걸린다
    d = copy.deepcopy(world["d"])
    for row in d.kc_sets.values():
        if row.get("crop_id") == "apple":
            row["kc_end"] = 2.5
    bad = farm()
    good = farm(FARM2, crop="common", season=None)
    good["season_type_id"] = None
    db = make_db(world, [bad, good], [fseason()])
    res = go(db, dict(world, d=d))
    assert res.n_failed == 1 and db.st[FARM]["error"] == "계약 검사 실패"
    assert not db.daily and not db.outlook and not db.summary
    assert "kc_end_adj" not in db.st[FARM]
    assert db.st[FARM2]["result"] == "ok"


# ── ⑤ 지금 곡선이 없는 경우: 10칸 모두 null 로 보낸다 ───────────────────────────
def test_common_crop_clears_the_curve(world):
    f = farm(crop="common", season=None)
    f["season_type_id"] = None
    db = _db_with_old_curve(world, f)
    sent = _spy_status(db)
    assert go(db, world).n_common == 1
    assert sent == [(FARM, "ok", empty_curve())] and curve_of(db) == empty_curve()


@pytest.mark.parametrize(
    "season",
    [
        fseason(start="2025-12-12", end="2026-06-08"),  # 지금 줄 없음(끝난 지 3일 안인 지난 줄만)
        fseason(start="2025-04-01", end="2025-10-27"),  # 계산할 줄이 하나도 없음
        fseason(start="2026-07-01", end="2027-01-26"),  # 시작 전
        fseason(start="2026-06-11", end="2027-01-06"),  # 내일 시작
    ],
)
def test_no_current_season_or_not_started_yet_clears_the_curve(world, season):
    db = _db_with_old_curve(world, farm(), season)
    res = go(db, world)
    assert res.n_ok == 1 and not res.failed
    assert curve_of(db) == empty_curve()


def test_the_start_day_itself_already_has_a_curve(world):
    db = make_db(world, [farm()], [fseason(start="2026-06-10", end="2027-01-05")])
    assert go(db, world).n_ok == 1
    c = curve_of(db)
    assert c["curve_farm_season_id"] == SID and c["dev_start"] == "2026-06-30"
    assert c["season_end"] == "2027-01-05" and c["kc_mid_final"] is False


def test_the_curve_belongs_to_the_current_row_not_to_a_past_row(world):
    past = fseason(sid="s-past", start="2025-12-12", end="2026-06-08")
    now = fseason(sid="s-now", start="2026-06-09", end="2027-01-04")
    db = make_db(world, [farm()], [past, now])
    assert go(db, world).n_ok == 1
    c = curve_of(db)
    assert c["curve_farm_season_id"] == "s-now" and c["season_end"] == "2027-01-04"


def test_outlook_warning_does_not_remove_the_curve(world):
    db = make_db(world, [farm()], [fseason()])
    db.ol = []
    assert go(db, world).n_outlook_warn == 1
    assert db.st[FARM]["curve_farm_season_id"] == SID


def test_dry_run_writes_no_status(world):
    db = make_db(world, [farm()], [fseason()])
    sent = _spy_status(db)
    go(db, world, write=False)
    assert sent == [] and "kc_ini" not in db.st[FARM]


# ── ⑥ FarmDb: 상태 쓰기는 요청 한 번, 본문 한 줄 ────────────────────────────────
def _sent_by(**kw):
    sent = []

    def post(method, url, headers, body):
        sent.append((method, url, headers, json.loads(body)))
        return 201, b""

    FarmDb("https://x.example", "k", post=post).put_status(
        FARM, "2026-06-10T01:00:00+00:00", "ok", None, "v", **kw
    )
    return sent


BASE_KEYS = {"farm_id", "done_at", "result", "error", "calc_version"}


def test_farm_db_sends_the_curve_in_the_same_single_row():
    curve = dict(empty_curve(), kc_ini=0.5, dev_start="2026-04-21", kc_mid_final=False)
    ((method, url, headers, rows),) = _sent_by(curve=curve)
    assert method == "POST" and "on_conflict=farm_id" in url
    assert "resolution=merge-duplicates" in headers["Prefer"]  # 본문에 있는 열만 고친다
    assert len(rows) == 1 and set(rows[0]) == BASE_KEYS | set(COLS)
    assert rows[0]["kc_ini"] == 0.5 and rows[0]["kc_end_adj"] is None


def test_farm_db_without_a_curve_sends_no_curve_keys():
    ((_, _, _, rows),) = _sent_by()
    assert set(rows[0]) == BASE_KEYS


def test_farm_db_refuses_unknown_curve_keys():
    with pytest.raises(ValueError):
        _sent_by(curve=dict(empty_curve(), requested_at="2026-06-10T00:00:00+00:00"))


# ── 계약 검사: Kc 범위는 한 곳에만 적는다 ─────────────────────────────────────
def test_every_kc_range_is_the_same_constant():
    spec = SPECS["farm_calc_status.curve"]
    assert spec.columns == COLS
    for col in ("kc_ini", "kc_mid_adj", "kc_end_adj"):
        assert spec.ranges[col] is KC_RANGE
    assert SPECS["farm_water_daily"].ranges["kc"] is KC_RANGE
    assert SPECS["water_balance_daily"].ranges["kc"] is KC_RANGE


def test_curve_contract_accepts_nulls_and_rejects_out_of_range_kc():
    assert check_rows("farm_calc_status.curve", [empty_curve()]) == []
    assert check_rows("farm_calc_status.curve", [dict(empty_curve(), kc_mid_adj=1.6)])
