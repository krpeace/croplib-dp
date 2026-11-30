"""물그릇 미리보기 표 `farm_bowl_lookup` 값 쓰기 (CropMon 데이터 계약 v2.7, 이슈 #150, 결정 0045).

작물 줄은 농장 계산의 `_soil`, 작물 공통 줄은 공개 `soil_water_daily`의 `common_soil` 과 같은 값이어야 한다
(미리보기 값 = 저장 뒤 계산 값). 흙 · 작물 값은 가짜 사전이다.
"""

import datetime as dt
import json
import sys
import urllib.parse
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from croplib_dp.collectors import farm_calc as F  # noqa: E402
from croplib_dp.core.soil_water import common_soil, soil_water_rows  # noqa: E402
from croplib_dp.io.contract import BOWL_ZR_M, check_rows  # noqa: E402
from croplib_dp.io.dictionaries import Dictionaries  # noqa: E402
from croplib_dp.io.farm_db import FarmDb  # noqa: E402
from test_farm_calc import (  # noqa: E402
    FARM,
    NOW,
    _run_main,
    farm,
    fseason,
    go,
    make_db,
    world,  # noqa: F401  (fixture)
)

CROPS = ("apple", "kimchi_cabbage", "grape")
ZRS = (0.3, 0.5, 0.8, 1.0, 1.2, 1.5)
SOILS_12 = (
    ("sand", 0.12, 0.045),
    ("loamy_sand", 0.15, 0.065),
    ("sandy_loam", 0.23, 0.11),
    ("sandy_clay_loam", 0.278, 0.177),
    ("loam", 0.25, 0.12),
    ("silt_loam", 0.29, 0.15),
    ("silt", 0.32, 0.17),
    ("clay_loam", 0.351, 0.213),
    ("silty_clay_loam", 0.335, 0.205),
    ("sandy_clay", 0.371, 0.260),
    ("silty_clay", 0.36, 0.23),
    ("clay", 0.36, 0.22),
)


def bowl_dicts(soils=SOILS_12):
    return Dictionaries(
        crops={
            "apple": dict(crop_id="apple", zr_m=1.0, p=0.5),
            "kimchi_cabbage": dict(crop_id="kimchi_cabbage", zr_m=0.5, p=0.45),
            "grape": dict(crop_id="grape", zr_m=1.0, p=0.35),
            # 공통 줄은 이 p 를 쓰지 않고 soil_water 의 고정 조건을 따른다(일부러 다른 값)
            "common": dict(crop_id="common", zr_m=0.5, p=0.99),
        },
        soils={c: dict(soil_code=c, fc=fc, wp=wp) for c, fc, wp in soils},
    )


def keyed(rows):
    return {(r["crop_id"], r["soil_code"], r["zr_m"]): r for r in rows}


def with_bowl_dicts(world, **over):  # noqa: F811
    """공개 조건 가짜 사전에 물그릇 표가 읽는 작물(배추 · 포도)이 다 있는 사본"""
    d = world["d"]
    crops = {k: dict(v) for k, v in d.crops.items()}
    soils = {k: dict(v) for k, v in d.soils.items()}
    assert {"apple", "kimchi_cabbage", "grape"} <= set(crops)
    return Dictionaries(
        stations=d.stations,
        crops=crops,
        seasons=d.seasons,
        kc_sets=d.kc_sets,
        soils=soils,
        scenarios=d.scenarios,
        **over,
    )


# ── ① 작물 줄 = 농장 계산의 _soil ─────────────────────────────────────────────
def test_crop_rows_equal_the_farm_calculation_soil_for_the_same_inputs():
    d = bowl_dicts()
    got = keyed(F.bowl_rows(d)[0])
    for code, _, _ in SOILS_12:
        for crop in CROPS:
            for zr in ZRS:
                soil = F._soil(d, {"soil_code": code}, crop, {"zr_m": zr}, ea=0.4)  # ea 는 TAW · RAW 와 무관
                row = got[(crop, code, zr)]
                assert (row["taw_mm"], row["raw_mm"]) == (soil.taw_mm, soil.raw_mm), (crop, code, zr)


@pytest.mark.parametrize("member_zr", [None, 0.8, 1.5])
def test_preview_row_equals_what_the_farm_calculation_saves_afterwards(world, member_zr):  # noqa: F811
    d = with_bowl_dicts(world)
    db = make_db(world, [farm(zr_m=member_zr)], [fseason()])
    res = F.run(db, d, now=NOW)
    assert res.n_ok == 1
    zr = d.crops["apple"]["zr_m"] if member_zr is None else member_zr  # 비우면 작물 기본 zr 줄
    row = db.bowl[("apple", "loam", float(zr))]
    saved = db.farm_daily(FARM)
    assert saved and all((r["taw_mm"], r["raw_mm"]) == (row["taw_mm"], row["raw_mm"]) for r in saved.values())


# ── ② 작물 공통 줄 = soil_water 고정 조건, 0.5 만 ─────────────────────────────
def test_common_rows_follow_the_soil_water_fixed_condition_and_only_zr_05():
    d = bowl_dicts()
    rows = [r for r in F.bowl_rows(d)[0] if r["crop_id"] == "common"]
    assert {r["zr_m"] for r in rows} == {0.5} and len(rows) == 12
    weather = [dict(date=dt.date(2026, 3, 1), eto_mm=3.0, rain_mm=0.0, filled=False)]
    for r in rows:
        s = d.soils[r["soil_code"]]
        soil = common_soil(s["fc"], s["wp"])
        assert (r["taw_mm"], r["raw_mm"]) == (soil.taw_mm, soil.raw_mm)
        public = soil_water_rows(weather, s["fc"], s["wp"])[0]  # 공개 soil_water_daily 한 줄
        assert (r["taw_mm"], r["raw_mm"]) == (public["taw_mm"], public["raw_mm"])


# ── ③ 줄 수 ─────────────────────────────────────────────────────────────────
def test_row_count_is_3_crops_times_soils_times_6_plus_common_per_soil():
    rows, missing = F.bowl_rows(bowl_dicts())
    assert len(rows) == 3 * 12 * 6 + 12 == 228 and missing == 0
    assert len(keyed(rows)) == 228 and BOWL_ZR_M == ZRS
    assert len(F.bowl_rows(bowl_dicts(SOILS_12[:2]))[0]) == 3 * 2 * 6 + 2
    assert all(set(r) == {"crop_id", "soil_code", "zr_m", "taw_mm", "raw_mm"} for r in rows)
    assert check_rows("farm_bowl_lookup", rows) == []


# ── ④ 사전 값이 비면 그 줄만 뺀다 ────────────────────────────────────────────
def test_missing_soil_value_drops_only_that_soil_and_is_counted():
    d = bowl_dicts()
    d.soils["silt"]["fc"] = None
    rows, missing = F.bowl_rows(d)
    assert missing == 3 * 6 + 1 and len(rows) == 228 - missing
    assert "silt" not in {r["soil_code"] for r in rows}


def test_missing_crop_value_drops_only_that_crop_and_is_counted():
    d = bowl_dicts()
    d.crops["grape"]["p"] = None
    rows, missing = F.bowl_rows(d)
    assert missing == 6 * 12 and len(rows) == 228 - missing
    assert {r["crop_id"] for r in rows} == {"apple", "kimchi_cabbage", "common"}


def test_missing_values_are_reported_in_the_summary(world):  # noqa: F811
    d = with_bowl_dicts(world)
    d.crops["grape"]["p"] = None
    db = make_db(world, [farm()], [fseason()])
    res = F.run(db, d, now=NOW)
    assert res.bowl_missing == 6 and "사전 값 문제로 못 만든 줄 6개" in F.brief_text(res)
    assert F.bowl_warning(res) and not res.failed


def test_empty_soil_dictionary_is_not_silent(world):  # noqa: F811
    d = with_bowl_dicts(world)
    d.soils = {}
    db = make_db(world, [], [])
    res = F.run(db, d, now=NOW)
    assert not db.bowl and "만든 줄이 없음" in F.brief_text(res) and F.bowl_warning(res)


# ── 계약 검사 ───────────────────────────────────────────────────────────────
GOOD = dict(crop_id="apple", soil_code="loam", zr_m=1.0, taw_mm=130.0, raw_mm=65.0)


@pytest.mark.parametrize(
    "change",
    [
        dict(taw_mm=0.0),
        dict(taw_mm=-1.0),
        dict(raw_mm=0.0),
        dict(raw_mm=130.1),
        dict(taw_mm=None),
        dict(raw_mm=float("nan")),
        dict(taw_mm=float("inf")),
        dict(taw_mm="130"),
        dict(zr_m=0.6),
        dict(crop_id="common", zr_m=1.0),
    ],
)
def test_contract_check_rejects_bad_bowl_rows(change):
    assert check_rows("farm_bowl_lookup", [GOOD | change])


def test_contract_check_accepts_raw_equal_to_taw_and_rejects_duplicate_keys():
    assert check_rows("farm_bowl_lookup", [GOOD | dict(raw_mm=130.0)]) == []
    assert check_rows("farm_bowl_lookup", [GOOD, GOOD])


def test_a_row_failing_the_contract_is_left_out_and_counted_and_the_rest_is_written(world):  # noqa: F811
    d = with_bowl_dicts(world)
    d.soils["bad"] = dict(soil_code="bad", fc=0.10, wp=0.20)  # fc < wp → TAW 음수
    db = make_db(world, [farm()], [fseason()])
    res = F.run(db, d, now=NOW)
    assert res.bowl_bad == 3 * 6 + 1 and res.bowl_rows == 3 * 6 + 1  # loam 은 모두 올라감
    assert {k[1] for k in db.bowl} == {"loam"}
    text = F.brief_text(res)
    assert "검사에 걸린 줄 19개" in text and "bad" in text  # 어느 흙인지 알 수 있다
    assert F.bowl_warning(res) and res.n_ok == 1 and not res.failed


# ── 언제 쓰나 ───────────────────────────────────────────────────────────────
def test_every_run_writes_the_whole_table_even_when_no_farm_is_selected(world):  # noqa: F811
    d = with_bowl_dicts(world)
    db = make_db(world, [], [])
    res = F.run(db, d, now=NOW, mode="pending")
    assert res.selected == 0 and len(db.bowl) == res.bowl_rows == 3 * 6 + 1
    d.soils["loam"]["fc"] = 0.30  # 사전이 바뀌면 다음 실행이 따라간다
    F.run(db, d, now=NOW)
    assert db.bowl[("common", "loam", 0.5)]["taw_mm"] == common_soil(0.30, d.soils["loam"]["wp"]).taw_mm
    assert db.calls["bowl_upsert"] == db.calls["bowl_keys"] == 2  # 실행마다 묶음 쓰기 1 · 키 읽기 1


def test_normal_run_summary_and_no_warning(world):  # noqa: F811
    db = make_db(world, [farm()], [fseason()])
    res = F.run(db, with_bowl_dicts(world), now=NOW)
    assert "물그릇 표 19줄 올림 · 표에만 있는 줄 0개 · 검사에 걸린 줄 0개" in F.brief_text(res)
    assert F.bowl_warning(res) == ""


# ── 표에만 있는 줄: 지우지 않고 센다 ─────────────────────────────────────────
def test_rows_only_in_the_table_are_counted_and_not_deleted(world):  # noqa: F811
    db = make_db(world, [farm()], [fseason()])
    for key in (("apple", "gone_soil", 0.3), ("grape", "gone_soil", 1.0)):
        db.bowl[key] = dict(crop_id=key[0], soil_code=key[1], zr_m=key[2], taw_mm=1.0, raw_mm=0.5)
    res = F.run(db, with_bowl_dicts(world), now=NOW)
    assert res.bowl_table_only == 2 and ("apple", "gone_soil", 0.3) in db.bowl
    assert "표에만 있는 줄 2개" in F.brief_text(res)
    assert F.bowl_warning(res) and not res.failed


# ── ⑤ 표 쓰기 실패가 농장 계산을 막지 않는다 ──────────────────────────────────
def _fail_bowl_upsert(db):
    real = db.upsert

    def upsert(table, rows):
        if table == "farm_bowl_lookup":
            raise RuntimeError("Supabase farm_bowl_lookup 쓰기 실패 (1~19번째 줄): HTTP 403 {secret-body}")
        real(table, rows)

    db.upsert = upsert


def test_bowl_write_failure_does_not_block_the_farm_calculation(world):  # noqa: F811
    db = make_db(world, [farm()], [fseason()])
    _fail_bowl_upsert(db)
    res = F.run(db, with_bowl_dicts(world), now=NOW)
    assert res.n_ok == 1 and not res.failed and db.st[FARM]["result"] == "ok" and db.farm_daily(FARM)
    text = F.brief_text(res)
    assert "물그릇 표 쓰기 실패(RuntimeError, HTTP 403)" in text and "secret-body" not in text
    assert "올림 · 표에만" not in text and F.bowl_warning(res)


def test_bowl_key_read_failure_is_reported_after_a_successful_write(world):  # noqa: F811
    db = make_db(world, [farm()], [fseason()])

    def boom():
        raise OSError("down")

    db.bowl_keys = boom
    res = F.run(db, with_bowl_dicts(world), now=NOW)
    text = F.brief_text(res)
    assert db.bowl and res.bowl_table_only is None and not res.failed
    assert "표에만 있는 줄 수를 못 셈(OSError)" in text and "물그릇 표 19줄 올림" in text
    assert F.bowl_warning(res)


def test_unexpected_error_while_building_rows_does_not_stop_the_run(world, monkeypatch):  # noqa: F811
    monkeypatch.setattr(F, "bowl_rows", lambda d: 1 / 0)
    db = make_db(world, [farm()], [fseason()])
    res = F.run(db, with_bowl_dicts(world), now=NOW)
    assert res.n_ok == 1 and not res.failed
    assert "물그릇 표 쓰기 실패(ZeroDivisionError)" in F.brief_text(res)


def test_main_keeps_exit_0_and_prints_one_warning_line_when_only_the_bowl_fails(
    monkeypatch,
    tmp_path,
    world,  # noqa: F811
    capsys,
):
    db = make_db(world, [farm()], [fseason()])
    _fail_bowl_upsert(db)
    assert _run_main(monkeypatch, tmp_path, world, db) == 0
    out = capsys.readouterr().out
    warnings = [x for x in out.splitlines() if x.startswith("::warning")]
    assert len(warnings) == 1 and "물그릇 표" in warnings[0]
    assert "물그릇 표 쓰기 실패" in (tmp_path / "out" / "farm_calc" / "brief.md").read_text(encoding="utf-8")


def test_main_prints_no_warning_when_the_bowl_is_fine(monkeypatch, tmp_path, world, capsys):  # noqa: F811
    db = make_db(world, [farm()], [fseason()])
    monkeypatch.setattr(F, "bowl_rows", lambda d: ([dict(GOOD)], 0))
    assert _run_main(monkeypatch, tmp_path, world, db) == 0
    assert "::warning" not in capsys.readouterr().out


# ── ⑥ dry_run 이면 쓰지 않는다 ───────────────────────────────────────────────
def test_dry_run_counts_and_checks_but_does_not_touch_the_table(world):  # noqa: F811
    db = make_db(world, [farm()], [fseason()])
    res = go(db, world | dict(d=with_bowl_dicts(world)), write=False)
    assert not db.bowl and db.calls["bowl_upsert"] == 0 and db.calls["bowl_keys"] == 0
    assert "물그릇 표 19줄 계산(쓰지 않음) · 검사에 걸린 줄 0개" in F.brief_text(res)


# ── FarmDb: 요청 모양과 수 ───────────────────────────────────────────────────
def test_farm_db_writes_the_228_rows_in_one_upsert_on_the_three_key_columns():
    sent = []

    def post(method, url, headers, body):
        sent.append((method, url, headers, json.loads(body)))
        return 201, b""

    FarmDb("https://x.example", "k", post=post).upsert("farm_bowl_lookup", F.bowl_rows(bowl_dicts())[0])
    ((method, url, headers, rows),) = sent
    assert method == "POST" and url.endswith("/farm_bowl_lookup?on_conflict=crop_id,soil_code,zr_m")
    assert "merge-duplicates" in headers["Prefer"] and len(rows) == 228
    assert all("updated_at" not in r for r in rows)  # DB 트리거가 채운다


def test_farm_db_reads_only_the_bowl_keys_in_one_request():
    urls = []

    def http(url, headers):
        urls.append(url)
        return 200, b'[{"crop_id":"apple","soil_code":"loam","zr_m":"1.0"}]'

    assert FarmDb("https://x.example", "k", http=http).bowl_keys() == [("apple", "loam", 1.0)]
    (url,) = urls
    q = urllib.parse.parse_qs(url.split("?", 1)[1])
    assert "/farm_bowl_lookup?" in url and q["select"] == ["crop_id,soil_code,zr_m"]
    assert q["order"] == ["crop_id,soil_code,zr_m"]
