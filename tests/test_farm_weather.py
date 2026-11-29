"""농장 계산의 관측 읽기: 같은 지점의 농장이 여럿이어도 각자 자기 시작일부터 받는다 (이슈 #146).

입력은 모두 가짜 값이다. 가짜 DB 의 `weather(stn, start)` 는 실제처럼 start 이후 줄만 돌려준다.
"""

# ruff: noqa: E501, F811  (한글은 전각이라 긴 줄로 셈 · world 는 다른 시험 파일에서 가져온 fixture)

import datetime as dt
import sys
from pathlib import Path

import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).parent))

from croplib_dp.collectors import farm_calc as F  # noqa: E402
from croplib_dp.core.farm_water import CURVE_COLS  # noqa: E402
from test_farm_calc import (  # noqa: E402
    FARM,
    FARM2,
    FARM3,
    NOW,
    farm,
    fseason,
    go,
    make_db,
    world,  # noqa: F401  (fixture)
)

# 늦게 시작하는 농장이 farm_id 순으로 먼저 계산된다(문제가 나던 순서)
LATE_START, EARLY_START = "2026-05-01", "2026-04-01"


def lens(a, b, c, d):
    return dict(l_ini_d=a, l_dev_d=b, l_mid_d=c, l_late_d=d)


def end_of(start: str, total: int) -> str:
    return (dt.date.fromisoformat(start) + dt.timedelta(days=total - 1)).isoformat()


# 이른 농장은 짧은 단계(10 · 10 · 20 · 40일)라 오늘(6/10) 전에 중기가 끝난다: 앞부분이 잘리면 곡선도 달라진다
EARLY_LENS = lens(10, 10, 20, 40)


def pair(first: str, second: str):
    """(농장, 작기 줄) 둘. first 번호의 농장이 늦게 시작하고 second 번호의 농장이 이르게 시작한다."""
    late = (farm(first), fseason(first, sid="s-late", start=LATE_START, end=end_of(LATE_START, 210)))
    early = (
        farm(second, **EARLY_LENS),
        fseason(second, sid="s-early", start=EARLY_START, end=end_of(EARLY_START, 80)),
    )
    return late, early


def db_of(world, *items):
    items = sorted(items, key=lambda x: x[0]["farm_id"])  # 실제 읽기(FarmDb.farms)는 farm_id 순
    return make_db(world, [f for f, _ in items], [s for _, s in items])


def result_of(db, fid):
    """한 농장의 계산 결과 전부(물수지 · 전망 · 요약 · 곡선 10칸)"""
    return dict(
        daily=db.farm_daily(fid),
        outlook={k[1]: v for k, v in sorted(db.outlook.items()) if k[0] == fid},
        summary=db.summary.get(fid),
        curve={k: db.st[fid][k] for k in CURVE_COLS},
    )


def spy_weather(db):
    asked = []
    orig = db.weather

    def spy(stn, start):
        asked.append((stn, start))
        return orig(stn, start)

    db.weather = spy
    return asked


# ── ① ② 같은 지점 농장 둘: 어느 순서든 혼자 계산한 결과와 같다 ─────────────────────
@pytest.mark.parametrize(
    "late_id,early_id", [(FARM, FARM2), (FARM2, FARM)], ids=["late-first", "early-first"]
)
def test_two_farms_on_one_station_get_the_same_results_as_alone(world, late_id, early_id):
    late, early = pair(late_id, early_id)
    alone = {}
    for f, s in (late, early):
        db = db_of(world, (f, s))
        assert go(db, world).n_ok == 1
        alone[f["farm_id"]] = result_of(db, f["farm_id"])
    db = db_of(world, late, early)
    res = go(db, world)
    assert res.n_ok == 2 and not res.failed
    for fid, start in ((late_id, LATE_START), (early_id, EARLY_START)):
        together = result_of(db, fid)
        assert min(together["daily"]) == start
        assert together == alone[fid]
    early_rows = db.farm_daily(early_id)
    first_days = [early_rows[f"2026-04-{d:02d}"] for d in range(1, 11)]
    assert all(r["eto_src"] == "관측" for r in first_days)
    assert db.st[early_id]["kc_mid_final"] is True  # 중기(4/21~5/10)의 관측이 다 있다


# ── ③ 지점이 다른 농장은 서로 섞이지 않는다 ──────────────────────────────────
def _inputs(db):
    return F.Inputs(db, pd.Timestamp(NOW))


def _two_station_db(world):
    db = make_db(world, [], [])
    db.wx = [dict(w, stn_id=s) for s in ("101", "202") for w in world["weather"]]
    return db


def test_each_station_is_read_from_its_own_earliest_start(world):
    db = _two_station_db(world)
    asked = spy_weather(db)
    inp = _inputs(db)
    inp.plan_weather({"101": dt.date(2026, 4, 1), "202": dt.date(2026, 5, 1)})
    a = inp.weather("101", dt.date(2026, 5, 15))
    b = inp.weather("202", dt.date(2026, 5, 1))
    assert asked == [("101", "2026-04-01"), ("202", "2026-05-01")]
    assert a[0]["date"] == dt.date(2026, 5, 15) and b[0]["date"] == dt.date(2026, 5, 1)


# ── ④ 지점마다 DB 요청 1번, 시작은 계산할 농장들의 가장 이른 시작 ────────────────────
def test_one_read_per_station_from_the_earliest_start_of_the_farms_being_calculated(world):
    late, early = pair(FARM, FARM2)
    # 작물 공통 농장(옛 작기 줄이 남아 있음)은 계산하지 않으므로 읽는 기간을 넓히지 않는다
    common = farm(FARM3, crop="common", season=None)
    common["season_type_id"] = None
    old_row = fseason(FARM3, sid="s-old", start="2026-01-01", end="2026-12-31")
    db = db_of(world, late, early, (common, old_row))
    asked = spy_weather(db)
    res = go(db, world)
    assert res.n_ok == 2 and res.n_common == 1
    assert asked == [("101", EARLY_START)]


def test_farms_that_are_not_chosen_do_not_widen_the_read(world):
    late, early = pair(FARM, FARM2)
    db = db_of(world, late, early)
    db.st = {
        FARM: dict(farm_id=FARM, requested_at="2026-06-10T01:00:00+00:00"),
        FARM2: dict(farm_id=FARM2, requested_at=None, done_at="2026-06-10T09:00:00+00:00"),
    }
    asked = spy_weather(db)
    res = go(db, world)
    assert res.selected == 1 and asked == [("101", LATE_START)]


# ── ⑤ 안전장치: 계획 없이 직접 불러도 잘리지 않는다 ────────────────────────────
def test_an_earlier_request_after_a_later_one_is_read_again_and_never_truncated(world):
    db = make_db(world, [], [])
    asked = spy_weather(db)
    inp = _inputs(db)
    may = inp.weather("101", dt.date(2026, 5, 1))
    april = inp.weather("101", dt.date(2026, 4, 1))
    again = inp.weather("101", dt.date(2026, 5, 20))
    assert may[0]["date"] == dt.date(2026, 5, 1)
    assert april[0]["date"] == dt.date(2026, 4, 1)
    assert again[0]["date"] == dt.date(2026, 5, 20)  # 늦은 시작 요청에 앞날이 섞이지 않는다
    assert asked == [("101", "2026-05-01"), ("101", "2026-04-01")]


def test_a_station_without_rows_is_read_once(world):
    db = make_db(world, [], [])
    db.wx = []
    asked = spy_weather(db)
    inp = _inputs(db)
    assert inp.weather("101", dt.date(2026, 4, 1)) == [] == inp.weather("101", dt.date(2026, 5, 1))
    assert len(asked) == 1
