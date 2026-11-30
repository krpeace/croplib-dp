"""올리기 전 계약 검사 (데이터 계약 v1.5, CropMon `docs/DATA_CONTRACT.md`).

DB는 구조(키, 연결, 이름이 정해진 칸)만 막고, 값의 범위는 여기서 막는다(CropMon 결정 0004).
한 줄이라도 어긋나면 그 회차의 계산 결과는 올리지 않고, 회차 기록에 '실패'와 이유를 남긴다.
"""

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from croplib_dp.core.farm_water import CURVE_COLS

CONTRACT_VERSION = "v1.5"
# etc_only: 시설 재배 공개 조건의 작기 안(판정 없이 "쓰는 물"만, Dr 열은 비움, 이슈 #128·계약 v2.1)
STATUS = ("need", "caution", "normal", "wet", "dormant", "etc_only")
SOIL_WATER_STATUS = ("winter", "pool", "ample", "fair", "dry", "very_dry")
# 하루 강수량 상한(mm). 국내 일강수 최고 기록은 870.5 mm(2002-08-31 강릉)이고, 2026-08-17 294 거제에서도
# 하루 654.3 mm 가 실제로 관측됐다(옛 상한 500 mm 에 걸려 소급이 막힘). 결정 0027.
DAILY_RAIN_MAX_MM = 1000
# 작물계수 범위. 물수지 줄의 kc 와 농장 물 계수 곡선의 꼭짓점이 같이 쓴다.
KC_RANGE = (0, 1.5)
# 물그릇 미리보기 표의 뿌리 깊이(m). CropMon DB 검사(farm_bowl_lookup)와 같은 목록이고, 작물 공통은 0.5 만.
BOWL_ZR_M = (0.3, 0.5, 0.8, 1.0, 1.2, 1.5)
BOWL_COMMON_ZR_M = 0.5


@dataclass(frozen=True)
class TableSpec:
    columns: tuple[str, ...]  # 올리는 열 (이 순서, 이 이름만)
    required: tuple[str, ...]  # 비어 있으면 안 되는 열
    ranges: Mapping[str, tuple[float, float]] = field(default_factory=dict)
    enums: Mapping[str, tuple[Any, ...]] = field(default_factory=dict)
    key: tuple[str, ...] = ()


SPECS: dict[str, TableSpec] = {
    "forecast_runs": TableSpec(
        columns=(
            "run_at",
            "run_name",
            "stn_id",
            "started_at",
            "finished_at",
            "result",
            "on_time",
            "src_run_at",
            "rs_method",
            "obs_prev_date",
            "attempts",
            "collector",
            "raw_path",
            "error",
        ),
        required=("run_at", "run_name", "stn_id", "started_at", "result", "on_time", "attempts", "collector"),
        ranges={"attempts": (1, 1000)},
        enums={
            "run_name": ("아침", "저녁"),
            "result": ("정시 성공", "백업: S3", "백업: 직전 발표", "지연 수집", "실패"),
            "rs_method": ("S3", "S4", None),
            "collector": ("actions", "pc"),
        },
        key=("run_at", "stn_id", "collector"),
    ),
    "weather_daily": TableSpec(
        columns=(
            "stn_id",
            "date",
            "tmax_c",
            "tmin_c",
            "tavg_c",
            "rh_mean_pct",
            "rh_min_pct",
            "wind_ms",
            "u2_ms",
            "sunshine_h",
            "rs_mj",
            "rs_source",
            "rain_mm",
            "eto_mm",
            "filled",
            "fetched_at",
            "calc_version",
        ),
        required=("stn_id", "date", "filled", "fetched_at", "calc_version"),
        ranges={
            "tmax_c": (-40, 50),
            "tmin_c": (-40, 50),
            "tavg_c": (-40, 50),
            "rh_mean_pct": (0, 100),
            "rh_min_pct": (0, 100),
            "wind_ms": (0, 60),
            "u2_ms": (0, 60),
            "sunshine_h": (0, 15),
            "rs_mj": (0, 40),
            "rain_mm": (0, DAILY_RAIN_MAX_MM),
            "eto_mm": (0, 15),
        },
        # rs_source: ETo 의 일사를 어디서 얻었나(C7, 결정 0020·0026). DB 칸이 없는 동안은 올리기 전에 이
        # 칸만 뺀다
        enums={"rs_source": ("observed", "sunshine", "temp_range", None)},
        key=("stn_id", "date"),
    ),
    "water_balance_daily": TableSpec(
        columns=(
            "scenario_id",
            "date",
            "kc",
            "eto_mm",
            "eto_src",
            "etc_mm",
            "rain_mm",
            "irr_net_mm",
            "dr_prev_mm",
            "ks",
            "etc_adj_mm",
            "dp_mm",
            "dr_mm",
            "status",
            "filled",
            "calc_version",
        ),
        required=("scenario_id", "date", "eto_src", "irr_net_mm", "status", "filled", "calc_version"),
        ranges={
            "kc": KC_RANGE,
            "eto_mm": (0, 15),
            "etc_mm": (0, 25),
            "rain_mm": (0, DAILY_RAIN_MAX_MM),
            "irr_net_mm": (0, 500),
            "ks": (0, 1),
            "etc_adj_mm": (0, 25),
            "dp_mm": (0, 1000),
        },
        enums={"eto_src": ("관측", "예보", "없음"), "status": STATUS},
        key=("scenario_id", "date"),
    ),
    "water_outlook": TableSpec(
        columns=(
            "run_id",
            "scenario_id",
            "target_date",
            "lead_day",
            "eto_mm",
            "etc_mm",
            "etc_err_mm",
            "rain_fcst_mm",
            "pop_pct",
            "rain_expected_mm",
            "dr_center_mm",
            "dr_early_mm",
            "dr_late_mm",
            "status",
            "calc_version",
        ),
        required=("scenario_id", "target_date", "lead_day", "status", "calc_version"),
        ranges={
            "lead_day": (0, 4),
            "eto_mm": (0, 15),
            "etc_mm": (0, 25),
            "etc_err_mm": (0, 25),
            "rain_fcst_mm": (0, DAILY_RAIN_MAX_MM),
            "pop_pct": (0, 100),
            "rain_expected_mm": (0, DAILY_RAIN_MAX_MM),
        },
        # 예보 날은 과습을 판정하지 않는다
        enums={"status": ("need", "caution", "normal", "dormant", "etc_only")},
        key=("run_id", "scenario_id", "target_date"),
    ),
}
SPECS["water_outlook_summary"] = TableSpec(
    columns=(
        "run_id",
        "scenario_id",
        "horizon_days",
        "start_date",
        "dr_start_mm",
        "status_start",
        "need_center_in",
        "need_early_in",
        "need_late_in",
        "advice_net_mm",
        "advice_gross_mm",
        "etc_sum_mm",
        "etc_sum_err_mm",
        "rain_sum_mm",
        "rain_expected_sum_mm",
        "calc_version",
    ),
    required=("scenario_id", "horizon_days", "start_date", "status_start", "calc_version"),
    ranges={
        "horizon_days": (1, 14),
        "need_center_in": (0, 14),
        "need_early_in": (0, 14),
        "need_late_in": (0, 14),
        "advice_net_mm": (0, 500),
        "advice_gross_mm": (0, 600),
        "etc_sum_mm": (0, 200),
        "etc_sum_err_mm": (0, 200),
        "rain_sum_mm": (0, 2000),
        "rain_expected_sum_mm": (0, 2000),
    },
    enums={"status_start": STATUS},
    key=("run_id", "scenario_id"),
)
# 적산 계열 표 (CropMon 데이터 계약 v2.2, 이슈 #127)
# heat_series_daily: crop_id 대신 누적 시작 월-일(cum_start_mmdd, 'MM-DD'). 키는 기준온도 · 시작일 · 날짜
SPECS["heat_series_daily"] = TableSpec(
    columns=(
        "stn_id",
        "t_base_c",
        "cum_start_mmdd",
        "date",
        "gdd_day",
        "gdd_cum",
        "gdd_normal_day",
        "gdd_normal_cum",
        "lead_days",
        "normal_from",
        "normal_to",
        "filled",
        "calc_version",
    ),
    required=(
        "stn_id",
        "t_base_c",
        "cum_start_mmdd",
        "date",
        "normal_from",
        "normal_to",
        "filled",
        "calc_version",
    ),
    ranges={
        "t_base_c": (-10, 30),
        "gdd_day": (0, 40),
        "gdd_cum": (0, 8000),
        "gdd_normal_day": (0, 40),
        "gdd_normal_cum": (0, 8000),
        "lead_days": (-366, 366),
        "normal_from": (1900, 2100),
        "normal_to": (1900, 2100),
    },
    key=("stn_id", "t_base_c", "cum_start_mmdd", "date"),
)
SPECS["sun_series_daily"] = TableSpec(
    columns=(
        "stn_id",
        "cum_start_mmdd",
        "date",
        "rs_day_mj",
        "rs_cum_mj",
        "rs_normal_day_mj",
        "rs_normal_cum_mj",
        "normal_from",
        "normal_to",
        "filled",
        "calc_version",
    ),
    required=("stn_id", "cum_start_mmdd", "date", "normal_from", "normal_to", "filled", "calc_version"),
    ranges={
        "rs_day_mj": (0, 40),
        "rs_cum_mj": (0, 10000),
        "rs_normal_day_mj": (0, 40),
        "rs_normal_cum_mj": (0, 10000),
        "normal_from": (1900, 2100),
        "normal_to": (1900, 2100),
    },
    key=("stn_id", "cum_start_mmdd", "date"),
)
# 농장별 계산 결과 (CropMon 데이터 계약 v2.1, 이슈 #131): 공개 표와 같은 열에서 scenario_id → farm_id.
# 값 범위는 공개 표와 같다. 시설 재배의 etc_only 줄은 Dr 관련 열이 비어 있다(비어 있으면 검사하지 않는다).
SPECS["farm_water_daily"] = TableSpec(
    columns=(
        "farm_id",
        "date",
        "farm_season_id",
        "kc",
        "eto_mm",
        "eto_src",
        "etc_mm",
        "rain_mm",
        "irr_l",
        "irr_net_mm",
        "dr_prev_mm",
        "ks",
        "etc_adj_mm",
        "dp_mm",
        "dr_mm",
        "taw_mm",
        "raw_mm",
        "status",
        "filled",
        "calc_version",
    ),
    required=("farm_id", "date", "eto_src", "irr_l", "irr_net_mm", "status", "filled", "calc_version"),
    ranges={
        "kc": KC_RANGE,
        "eto_mm": (0, 15),
        "etc_mm": (0, 25),
        "rain_mm": (0, DAILY_RAIN_MAX_MM),
        "irr_l": (0, 1e12),
        "irr_net_mm": (0, 500),
        "ks": (0, 1),
        "etc_adj_mm": (0, 25),
        "dp_mm": (0, 1000),
        "taw_mm": (1, 500),
        "raw_mm": (0, 500),
    },
    enums={"eto_src": ("관측", "예보", "없음"), "status": STATUS},
    key=("farm_id", "date"),
)
# farm_calc_status 중 이 저장소가 쓰는 물 계수 곡선 열(CropMon v2.6, 이슈 #141). 모두 비어 있어도 된다.
SPECS["farm_calc_status.curve"] = TableSpec(
    columns=CURVE_COLS,
    required=(),
    ranges={"kc_ini": KC_RANGE, "kc_mid_adj": KC_RANGE, "kc_end_adj": KC_RANGE},
    enums={"kc_mid_final": (True, False, None), "kc_end_final": (True, False, None)},
)
SPECS["farm_water_outlook"] = TableSpec(
    columns=(
        "farm_id",
        "run_id",
        "target_date",
        "lead_day",
        "eto_mm",
        "etc_mm",
        "etc_err_mm",
        "rain_fcst_mm",
        "pop_pct",
        "rain_expected_mm",
        "dr_center_mm",
        "dr_early_mm",
        "dr_late_mm",
        "status",
        "calc_version",
    ),
    required=("farm_id", "run_id", "target_date", "lead_day", "status", "calc_version"),
    ranges=SPECS["water_outlook"].ranges,
    enums={"status": ("need", "caution", "normal", "dormant", "etc_only")},  # 전망은 과습을 판정하지 않는다
    key=("farm_id", "target_date"),
)
SPECS["farm_water_outlook_summary"] = TableSpec(
    columns=(
        "farm_id",
        "run_id",
        "horizon_days",
        "start_date",
        "dr_start_mm",
        "status_start",
        "need_center_in",
        "need_early_in",
        "need_late_in",
        "advice_net_mm",
        "advice_gross_mm",
        "etc_sum_mm",
        "etc_sum_err_mm",
        "rain_sum_mm",
        "rain_expected_sum_mm",
        "calc_version",
    ),
    required=("farm_id", "run_id", "horizon_days", "start_date", "status_start", "calc_version"),
    ranges=SPECS["water_outlook_summary"].ranges,
    enums={"status_start": STATUS},
    key=("farm_id",),
)
# 물그릇 미리보기 표 (CropMon 데이터 계약 v2.7, 이슈 #150). updated_at 은 DB 트리거가 채워 보내지 않는다.
# 열끼리 비교하는 조건(taw > 0, 0 < raw ≤ taw, 작물 공통은 zr 0.5)은 _bowl_problems 가 본다.
SPECS["farm_bowl_lookup"] = TableSpec(
    columns=("crop_id", "soil_code", "zr_m", "taw_mm", "raw_mm"),
    required=("crop_id", "soil_code", "zr_m", "taw_mm", "raw_mm"),
    enums={"zr_m": BOWL_ZR_M},
    key=("crop_id", "soil_code", "zr_m"),
)
SPECS["soil_water_daily"] = TableSpec(
    columns=(
        "stn_id",
        "soil_code",
        "date",
        "eto_mm",
        "rain_mm",
        "eto_7d_mm",
        "rain_7d_mm",
        "dp_mm",
        "dr_mm",
        "taw_mm",
        "raw_mm",
        "aw_pct",
        "status",
        "days_to_dry",
        "filled",
        "calc_version",
    ),
    required=("stn_id", "soil_code", "date", "taw_mm", "raw_mm", "status", "filled", "calc_version"),
    ranges={
        "eto_mm": (0, 15),
        "rain_mm": (0, DAILY_RAIN_MAX_MM),
        "eto_7d_mm": (0, 105),
        "rain_7d_mm": (0, 2000),
        "dp_mm": (0, 1000),
        "taw_mm": (1, 500),
        "raw_mm": (0, 500),
        "aw_pct": (0, 100),
        "days_to_dry": (0, 366),
    },
    enums={"status": SOIL_WATER_STATUS},
    key=("stn_id", "soil_code", "date"),
)
SPECS["krei.item"] = TableSpec(
    columns=(
        "ovr_item_code",
        "prt_ovr_item_code",
        "krei_item_code",
        "prt_krei_item_code",
        "item_name",
        "prt_item_name",
        "level",
        "order_num",
        "img_link",
        "is_listed",
        "updated_at",
    ),
    required=("ovr_item_code", "item_name", "level", "is_listed", "updated_at"),
    ranges={"level": (1, 3), "order_num": (0, 10000)},
    enums={"is_listed": (True, False)},
    key=("ovr_item_code",),
)
SPECS["krei.report"] = TableSpec(
    columns=(
        "file_id",
        "api",
        "report_type",
        "yyyy",
        "mm",
        "ovr_item_code",
        "prt_ovr_item_code",
        "item_name",
        "pdf_link",
        "reg_at",
        "mod_at",
        "description",
        "first_seen_at",
        "pdf_sha256",
        "pdf_bytes",
        "pages",
        "issue_no",
        "pub_date",
        "text_path",
        "text_chars",
        "no_text_pages",
        "text_status",
        "fetch_status",
        "fetch_error",
        "parse_status",
        "parser_version",
        "parsed_at",
        "updated_at",
    ),
    required=(
        "file_id",
        "api",
        "report_type",
        "yyyy",
        "mm",
        "ovr_item_code",
        "item_name",
        "pdf_link",
        "first_seen_at",
        "fetch_status",
        "parse_status",
        "updated_at",
    ),
    ranges={
        "file_id": (1, 10000000),
        "yyyy": (1990, 2100),
        "mm": (1, 12),
        "pdf_bytes": (1, 200000000),
        "pages": (1, 1000),
        "issue_no": (1, 100000),
        "text_chars": (0, 10000000),
        "no_text_pages": (0, 1000),
    },
    enums={
        "api": ("monthly", "news"),
        "fetch_status": ("listed", "fetched", "failed"),
        "parse_status": ("pending", "parsed", "needs_review", "skipped", "failed"),
        "text_status": ("ok", "partial", "no_text", None),
    },
    key=("file_id",),
)
SPECS["krei.section_text"] = TableSpec(
    columns=(
        "id",
        "file_id",
        "page",
        "item_code",
        "item_label",
        "section",
        "headline",
        "direction",
        "bullets",
    ),
    required=("file_id", "page", "section", "headline"),
    enums={"direction": ("증가", "감소", "비슷", "상승", "하락", "양호", "부진", None)},
    key=("id",),
)
SPECS["krei.table_raw"] = TableSpec(
    columns=(
        "id",
        "file_id",
        "page",
        "seq",
        "item_code",
        "item_label",
        "title",
        "unit",
        "header",
        "rows",
        "note",
        "source",
        "table_type",
        "check_status",
        "check_log",
    ),
    required=("file_id", "page", "seq", "title", "header", "rows", "table_type", "check_status"),
    enums={
        "table_type": (
            "production_outlook",
            "shipment_outlook",
            "monthly_price",
            "growth_survey",
            "other",
        ),
        "check_status": ("pass", "fail", "not_checked"),
    },
    key=("file_id", "seq"),
)
SPECS["krei.observation"] = TableSpec(
    columns=(
        "id",
        "file_id",
        "table_raw_id",
        "item_code",
        "item_label",
        "variety",
        "metric",
        "basis",
        "crop_year",
        "period_label",
        "period_start",
        "period_end",
        "value",
        "unit",
    ),
    required=("file_id", "table_raw_id", "metric", "basis", "value", "unit"),
    enums={
        "metric": ("area", "yield", "production", "shipment", "wholesale_price"),
        "basis": ("current", "prev", "normal", "yoy_pct", "vs_normal_pct"),
    },
    key=("id",),
)
SPECS["krei.survey_dist"] = TableSpec(
    columns=(
        "id",
        "file_id",
        "table_raw_id",
        "item_code",
        "item_label",
        "aspect",
        "good",
        "same",
        "bad",
    ),
    required=("file_id", "table_raw_id", "aspect"),
    key=("id",),
)
DR_COLUMNS = {
    "farm_water_daily": ("dr_prev_mm", "dr_mm"),
    "farm_water_outlook": ("dr_center_mm", "dr_early_mm", "dr_late_mm"),
    "farm_water_outlook_summary": ("dr_start_mm", "advice_net_mm"),
    "water_balance_daily": ("dr_prev_mm", "dr_mm"),
    "water_outlook": ("dr_center_mm", "dr_early_mm", "dr_late_mm"),
    "water_outlook_summary": ("dr_start_mm", "advice_net_mm"),
    "soil_water_daily": ("dr_mm",),
}


def _is_missing(v: Any) -> bool:
    return v is None or (isinstance(v, float) and math.isnan(v))


def _bowl_problems(r: Mapping[str, Any]) -> list[str]:
    """farm_bowl_lookup 한 줄의 열끼리 조건. 빈 값은 필수 열 검사가 이미 알린다."""
    bad: list[str] = []
    if r.get("crop_id") == "common" and r.get("zr_m") != BOWL_COMMON_ZR_M:
        bad.append(f"작물 공통은 zr_m={BOWL_COMMON_ZR_M} 만")
    taw, raw = r.get("taw_mm"), r.get("raw_mm")
    if _is_missing(taw) or _is_missing(raw):
        return bad
    numbers = all(isinstance(v, int | float) and not isinstance(v, bool) for v in (taw, raw))
    if not (numbers and math.isfinite(taw) and math.isfinite(raw)):
        bad.append(f"taw_mm={taw!r}, raw_mm={raw!r} (수가 아님)")
    elif not (taw > 0 and 0 < raw <= taw):
        bad.append(f"taw_mm={taw}, raw_mm={raw} (taw > 0, 0 < raw ≤ taw)")
    return bad


def check_rows(
    table: str,
    rows: Iterable[Mapping[str, Any]],
    taw_by_scenario: Mapping[str, float] | None = None,
    ignore: tuple[str, ...] = (),
    extra: tuple[str, ...] = (),
    max_report: int = 10,
) -> list[str]:
    """줄 목록 → 어긋난 곳 설명 목록(없으면 빈 목록).
    taw_by_scenario: 계산 조건별 TAW — 부족한 물(Dr)이 0~TAW 안인지 본다.
    ignore: 아직 정해지지 않아 검사에서 빼는 열(예: 올리기 전 water_outlook.run_id).
    extra: 계약 열 말고 함께 있어도 되는 열(예: run_id 대신 붙여 둔 회차 열쇠 run_at·stn_id·collector).
           키 중복 검사에는 이 열도 넣는다."""
    spec = SPECS[table]
    want = set(spec.columns) - set(ignore)
    problems: list[str] = []
    n_bad = 0
    seen: set = set()
    for i, r in enumerate(rows):
        got = set(r) - set(ignore) - set(extra)
        bad: list[str] = []
        if got != want:
            if want - got:
                bad.append(f"빠진 열 {sorted(want - got)}")
            if got - want:
                bad.append(f"계약에 없는 열 {sorted(got - want)}")
        for c in spec.required:
            if c in r and c not in ignore and _is_missing(r[c]):
                bad.append(f"{c} 비어 있음")
        for c, (lo, hi) in spec.ranges.items():
            v = r.get(c)
            if _is_missing(v):
                continue
            if not isinstance(v, int | float) or isinstance(v, bool) or not (lo <= v <= hi):
                bad.append(f"{c}={v} (범위 {lo}~{hi})")
        for c, allowed in spec.enums.items():
            if c in r and r[c] not in allowed:
                bad.append(f"{c}={r[c]!r} (허용 {list(allowed)})")
        for c in DR_COLUMNS.get(table, ()):
            v = r.get(c)
            if _is_missing(v):
                continue
            taw = (taw_by_scenario or {}).get(r.get("scenario_id"))
            if taw is None and "taw_mm" in r and not _is_missing(r.get("taw_mm")):
                taw = float(r["taw_mm"])
            hi = taw + 1e-6 if taw is not None else math.inf
            if not (-1e-6 <= v <= hi):
                bad.append(f"{c}={v} (범위 0~{taw})")
        if table == "farm_bowl_lookup":
            bad += _bowl_problems(r)
        k_cols = [c for c in spec.key if c not in ignore] + list(extra)
        k = tuple(r.get(c) for c in k_cols)
        if k_cols and k in seen:
            bad.append(f"같은 키가 두 번 {k}")
        if k_cols:
            seen.add(k)
        if bad:
            n_bad += 1
            if len(problems) < max_report:
                problems.append(f"{table} {i + 1}번째 줄: " + "; ".join(bad))
    if n_bad > len(problems):
        problems.append(f"{table}: 어긋난 줄 모두 {n_bad}개 (처음 {len(problems)}개만 적음)")
    return problems
