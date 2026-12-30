"""물 수집기: 한 회차(02시 아침·17시 저녁)를 처음부터 끝까지 돌린다.

원본: cropwater `cropwater_ops.py`의 Collector·run_slot·slot_result (feat/cycle02-forecast).
서버(GitHub Actions)는 매번 빈 컴퓨터에서 시작한다.
그래서 현장 PC처럼 받은 예보를 폴더에 쌓지 않고 회차마다 새로 받는다.

  1) 사전 자료 읽기 (Supabase: 지점·작물·작형·재배 방식·토성·계산 조건)
  2) 예보 지점(has_forecast)마다 단기예보 받기
       - 서비스 발표를 발표 + 10분부터 0·5·10·15·20·30·45·60·80분에 다시 시도, 마감은 발표 + 90분
       - 첫 시도 뒤 앞선 24시간 발표 8개를 한 번씩 받음 (직전 발표 대체·관측 결측일 채우기용)
       - 인증·요청 오류(fatal)는 바로 멈춤. 마감 뒤에 실행하면 한 번만 시도(지연 수집)
  3) 지점마다 ASOS 일자료(작기 시작 또는 3/1 ~ 어제) 한 번 조회 → 일 기상값·ETo
  4) 계산 조건마다 Kc 기후보정 → 관측 물수지(빠진 날은 아침 D+0 예보로) → (예보 지점) 3일 전망
     예보 지점(has_forecast)은 토성 12종 작물 공통 물 상태(`soil_water_daily`)도 함께 계산한다.
  4') 관측만 하는 지점(운영 is_active 인데 예보 지점이 아님, Actions 변수 OBS_ALL_STATIONS=true 일 때만,
  결정 0026):
     예보·계산 조건(사과·배추)·forecast_runs 없이 ASOS(1/1~어제)와 토성 12종 작물 공통 물 상태만 계산한다.
     평소 회차는 최근 14일 줄만 올리고(창 시작 전날 Dr 을 DB 줄에서 읽어 이어 계산, 없으면 전체 재계산 +
     경고),
     ASOS 실패는 회차 실패가 아니라 경고(재시도 2번, 단계 20분 상한). 소급(--soil-backfill)은 20곳씩.
  5) DB 표와 같은 모양의 줄(forecast_runs, weather_daily, water_balance_daily, soil_water_daily,
     water_outlook, water_outlook_summary)과 수집 기록
"""

import argparse
import datetime as dt
import gzip
import json
import os
import re
import sys
import time
import urllib.parse
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pandas as pd

from croplib_dp.core import CALC_VERSION
from croplib_dp.core.daily_weather import daily_weather
from croplib_dp.core.forecast_daily import (
    ForecastArchive,
    check_issue,
    items_frame,
    service_table,
    usable_items,
)
from croplib_dp.core.forecast_eto import forecast_table
from croplib_dp.core.grid import check_station_grid, forecast_ready
from croplib_dp.core.kc import adjust_crop, stage_climate
from croplib_dp.core.monitor import named
from croplib_dp.core.outlook import (
    MAIN_DAYS,
    fill_from_forecast,
    lag_days_without_forecast,
    last_observed,
    outlook_rows,
    outlook_summary,
    pooled_errors,
    service_outlook,
    service_outlook_etc_only,
    wb_frame,
)
from croplib_dp.core.retention import ROW_BYTES, raw_prefix
from croplib_dp.core.retention import raw_path as storage_raw_path
from croplib_dp.core.soil_water import MissingPrior, soil_water_rows, window_needs_prior
from croplib_dp.core.water_balance import observed_water_balance
from croplib_dp.core.wb_upload import upload_rows
from croplib_dp.io import egress, kma
from croplib_dp.io.coefficients import load_error_rows, load_s3_coef, load_s4_coef
from croplib_dp.io.contract import SPECS, check_rows
from croplib_dp.io.dictionaries import (
    Dictionaries,
    column_exists,
    crop_height,
    crop_params,
    load_dictionaries,
    read_pages,
    read_table,
    rest_get,
    soil_of,
    station_meta,
)

SLOTS = {"아침": 2, "저녁": 17}
ISSUE_HOURS = (2, 5, 8, 11, 14, 17, 20, 23)
AVAIL_MIN = 10  # 발표 10분 뒤부터 제공(활용가이드)
DEADLINE_MIN = 90  # 마감 = 발표 + 90분 (03:30, 18:30). cropwater 2026-10-15 결정
RETRY_MIN = (0, 5, 10, 15, 20, 30, 45, 60, 80)  # 회차 시작(발표 + 10분)부터의 재시도 시각(분)
CATCHUP_H = 24  # 함께 받는 앞선 발표 범위(시간)
# 대표 밖(is_representative = false) 예보 지점이 받는 앞선 발표(몇 시간 전): "필요한 것만"
# (결정 0030, S4 결정 ④ 재결정). 어제를 채우려면 그날 아침(02시) 발표 D+0이 필요하다(core/outlook.py):
# 02시 회차는 어제의 02시 발표(24시간 전),
# 17시 회차는 오늘의 02시 발표(15시간 전). 3시간 전은 서비스 발표가 늦을 때 직전 발표로 대신하는 용도.
# 대표 10곳은 24시간 안 8개 그대로(CATCHUP_H).
NONREP_CATCHUP_BACK = {2: (3, 24), 17: (3, 15)}
NONREP_CATCHUP_DEFAULT = (3, 6)  # 02시·17시가 아닌 회차(시험 실행 등)
# 필요한 앞선 발표(3시간 전, 02시 회차 24시간 전·17시 회차 15시간 전)를 시간 초과 등으로 못 받으면
# 이만큼 기다렸다 다시 받는다
# (ASOS와 같은 30초·90초, 이슈 #100). 필요하지 않은 앞선 발표는 전과 같이 한 번만 받는다.
NEEDED_ISSUE_RETRY_S = (30, 90)
# 마감(발표 + 90분) 뒤에 도는 지연 재실행도 서비스 발표 첫 시도가 일시 오류(시간 초과·서버 오류)면
# 이만큼 기다렸다 다시 받는다 (이슈 #107·#118, 결정 0036).
# 2026-11-12 08:28 늦은 예약 실행에서 서귀포(189)가 시간 초과 한 번으로 `백업: 직전 발표`가 됐다.
# 정시 회차(마감 안)는 이 값을 쓰지 않는다. 비우면(`()`) 재시도가 꺼져 예전 동작(한 번만 받기)으로 돌아간다.
LATE_SERVICE_RETRY_S = (30, 90)
# 한 회차 안에서 위 새 재시도에 쓸 수 있는 시간 합계(대기 + 그 재시도 요청에 걸린 시간, 초).
# 재시도를 시작하기 전에 `쓴 시간 + 대기 > 상한`이면 그 재시도는 하지 않고 기록한다.
# 느린 API 날 97곳이 차례로 재시도하며 회차가 몇 시간으로 늘어나는 것을 막는다
# (최악: 상한 + 시간 초과 한 번 ≈ 300 + 34초). 기존 재시도(필요한 앞선 발표·ASOS)는 이 상한에 세지 않는다.
RETRY_BUDGET_S = 300
WB_BACKFILL_MAX = 20  # water_balance_daily 소급은 한 번에 대표 밖 지점 20곳까지(결정 0030)
NONREP_SWITCH = "NONREP_SCENARIOS"  # Actions 변수: true 일 때만 대표 밖 지점에 3일 전망·물수지(기본 꺼짐)
COLLECTOR = "actions"
SOIL_UPLOAD_DAYS = 14  # 평소 회차에서 올리는 최근 일수 (--soil-backfill 이면 그해 1/1부터 전체)
OBS_ASOS_RETRY_S = (30, 90)  # 관측만 하는 지점의 ASOS 재시도(모두 3번): 대표 지점의 (30, 90, 180)보다 짧게
OBS_STAGE_MAX_S = 20 * 60  # 관측만 하는 지점 단계 전체의 시간 상한. 넘으면 남은 지점은 다음 회차로
# 회차 전체의 시간 상한(이슈 #156, 결정 0046). 새 지점을 시작하기 전에 회차 시작부터 이만큼 지났으면
# 남은 지점(예보·관측 모두)은 건너뛰고, 끝낸 지점만 평소대로 DB에 쓴다.
# 워크플로 작업 제한은 130분이라, 올리기·요약·감시에 쓸 40분을 남겨 90분으로 했다.
# 2026-12-14 17시 회차는 기상청 응답이 느려 97곳이 110분 걸렸고(평소 26~36분),
# 130분을 넘긴 첫 회차는 받은 값을 하나도 못 썼다.
SLOT_MAX_S = 90 * 60
# 워크플로는 첫 실행이 실패하면 5분 뒤 같은 작업 안에서 한 번 더 돌린다.
# 다시 실행은 첫 실행 시작부터 이 시간까지만 새 지점을 시작한다(이슈 #159, 결정 0047).
# 없으면 90분 + 5분 + 90분으로 작업 제한 130분을 넘겨 취소되고,
# 다시 실행에서 받은 값은 쓰기 전에 버려진다(2026-12-30 세 번).
JOB_MAX_S = 110 * 60
JOB_LIMIT_S = 130 * 60  # 워크플로 timeout-minutes. 이보다 오래된 시작 기록은 다른 작업의 것이라 쓰지 않는다
START_FILE = ".first_start.json"  # 결과 폴더에 남기는 첫 실행 시작 시각
OBS_BACKFILL_MAX = 20  # 소급은 한 번에 관측만 하는 지점 20곳까지 (사용자 확정 2026-11-08)
OBS_SWITCH = "OBS_ALL_STATIONS"  # Actions 변수: true 일 때만 관측 전 지점(기본 꺼짐)
RESULTS = (
    "정시 성공",
    "백업: S3",
    "백업: 직전 발표",
    "지연 수집",
    "실패",
)  # 데이터 계약 forecast_runs.result


# ── 시계 ────────────────────────────────────────────────────────────────
def kst_now() -> pd.Timestamp:
    """현재 한국 시각(시간대 정보 없음). 서버 시간대 설정과 무관하게 UTC + 9시간"""
    t = dt.datetime.now(dt.UTC) + dt.timedelta(hours=9)
    return pd.Timestamp(t.replace(tzinfo=None, microsecond=0))


class Clock:
    def now(self) -> pd.Timestamp:
        return kst_now()

    def sleep(self, sec: float) -> None:
        if sec > 0:
            time.sleep(sec)


def slot_times(issue: Any) -> tuple[pd.Timestamp, pd.Timestamp]:
    """(회차 시작 = 발표 + 10분, 마감 = 발표 + 90분)"""
    issue = pd.Timestamp(issue)
    return issue + pd.Timedelta(minutes=AVAIL_MIN), issue + pd.Timedelta(minutes=DEADLINE_MIN)


def current_slot(now: Any) -> tuple[str, pd.Timestamp]:
    """지금 시각의 회차 = 시작 시각(발표 + 10분)이 지금 이전인 가장 최근 회차 → (구분, 발표시각)"""
    now = pd.Timestamp(now)
    cands = []
    for back in (0, 1):
        d = now.normalize() - pd.Timedelta(days=back)
        for name, h in SLOTS.items():
            iss = d + pd.Timedelta(hours=h)
            if slot_times(iss)[0] <= now + pd.Timedelta(minutes=1):
                cands.append((iss, name))
    iss, name = max(cands)
    return name, iss


def parse_slot(s: str) -> tuple[str, pd.Timestamp]:
    """'2026-10-24 02' → ('아침', 2026-10-24 02:00)"""
    t = pd.Timestamp(s if len(str(s)) > 13 else f"{s}:00")
    name = {h: n for n, h in SLOTS.items()}.get(t.hour)
    if name is None or t.minute:
        raise ValueError("서비스 발표는 02시·17시입니다 (예: '2026-10-24 02')")
    return name, t


def _iso(t: Any) -> str | None:
    """한국 시각 → 시간대가 붙은 문자열 (DB timestamptz)"""
    if t is None:
        return None
    return pd.Timestamp(t).strftime("%Y-%m-%dT%H:%M:%S+09:00")


# ── 수집 기록 ───────────────────────────────────────────────────────────
@dataclass
class RunLog:
    entries: list[dict] = field(default_factory=list)
    raw: list[tuple[str, bytes]] = field(default_factory=list)  # (이름, 응답 원문) — 시험 실행 결과 파일용

    def add(
        self, clock: Clock, kind: str, target: str, attempt: int, res: dict, status: str, note: str = ""
    ) -> None:
        self.entries.append(
            dict(
                logged_at=f"{clock.now():%Y-%m-%d %H:%M:%S}",
                kind=kind,
                target=target,
                attempt=attempt,
                http=res.get("http"),
                code=res.get("code"),
                msg=res.get("msg"),
                n_items=len(res.get("items", [])),
                total=res.get("total"),
                status=status,
                elapsed_s=res.get("elapsed_s"),
                note=kma.mask_key(note or res.get("error", ""))[:200],
            )
        )


@dataclass
class RetryBudget:
    """지연 재실행 서비스 발표 재시도에 쓴 시간·횟수·상한에 걸려 못 한 지점 (이슈 #118, 결정 0036)"""

    limit_s: float = field(default_factory=lambda: RETRY_BUDGET_S)
    spent_s: float = 0.0  # 재시도의 대기 + 그 재시도 요청에 걸린 시간 합계
    retries: int = 0  # 실제로 한 재시도 수
    skipped: list[str] = field(default_factory=list)  # 상한 때문에 재시도를 못 한 지점 번호

    def allows(self, wait_s: float) -> bool:
        return self.spent_s + wait_s <= self.limit_s

    def charge(self, seconds: float) -> None:
        self.spent_s += seconds
        self.retries += 1


# ── 단기예보 받기 ───────────────────────────────────────────────────────
class ForecastCollector:
    """격자 하나의 단기예보를 받는다. 받은 발표는 계산에 쓸 항목만(usable_items) 모아 둔다."""

    def __init__(
        self,
        key: str,
        nx: int,
        ny: int,
        http: kma.Http,
        clock: Clock,
        log: RunLog,
        representative: bool = True,
        budget: "RetryBudget | None" = None,
    ):
        self.key, self.nx, self.ny, self.http, self.clock, self.log = key, int(nx), int(ny), http, clock, log
        # 지연 재실행의 서비스 발표 재시도에 쓸 회차 공통 예산(#118). 없으면(기본) 그 재시도는 안 한다.
        self.budget = budget
        # 대표 10곳은 앞선 발표 8개·원문 전부(`fcst/`),
        # 대표 밖은 앞선 발표 2개·서비스 발표 원문만(`fcst-ext/`, 90일)
        self.representative = representative
        self.service_issue: pd.Timestamp | None = None
        self.issues: dict[pd.Timestamp, pd.DataFrame] = {}
        self.complete8: dict[pd.Timestamp, bool] = {}
        self.raw_pages: dict[pd.Timestamp, list[bytes]] = {}  # 계산에 쓴 발표의 응답 원문 (Storage 보관용)
        self.fatal = ""

    def get_issue(self, issue: Any, attempt: int = 1) -> tuple[str, dict | None]:
        """발표 1개를 한 번 받아 완결성 점검. 반환: (상태 ok/partial/incomplete/nodata/retry/fatal, 점검)"""
        issue = pd.Timestamp(issue)
        res = kma.fetch_vilage(self.key, issue, self.nx, self.ny, self.http)
        for page, body in res["bodies"]:
            self.log.raw.append((f"fcst_{self.nx}_{self.ny}_{issue:%Y%m%d_%H%M}_p{page}", body))
        chk, status = None, res["status"]
        if res["status"] == "ok":
            df = items_frame(res["items"])
            chk = check_issue(df, issue)
            status = "ok" if chk["complete8"] else ("partial" if chk["required_ok"] else "incomplete")
            if chk["required_ok"] and not self.complete8.get(issue):
                self.issues[issue] = usable_items(df, issue)
                self.complete8[issue] = chk["complete8"]
                self.raw_pages[issue] = [body for _, body in res["bodies"]]
        if status == "fatal":
            self.fatal = f"[{res.get('code') or res.get('http')}] {res.get('msg') or res.get('error')}"
        note = "; ".join(chk["missing"]) if chk and chk["missing"] else ""
        self.log.add(self.clock, "fcst", f"{issue:%Y-%m-%d %H:%M}", attempt, res, status, note)
        return status, chk

    def catch_up(self, slot: Any) -> int:
        """앞선 CATCHUP_H 시간 안에 아직 받지 않은 발표를 한 번씩(가장 최근부터)"""
        slot = pd.Timestamp(slot)
        got = 0
        # 대표 10곳은 24시간 안 앞선 발표 전부(3시간 간격 8개), 대표 밖은 필요한 것만(NONREP_CATCHUP_BACK)
        backs = (
            range(3, CATCHUP_H + 1, 3)
            if self.representative
            else NONREP_CATCHUP_BACK.get(slot.hour, NONREP_CATCHUP_DEFAULT)
        )
        needed = set(
            NONREP_CATCHUP_BACK.get(slot.hour, NONREP_CATCHUP_DEFAULT)
        )  # 어제·오늘을 채우는 데 필요한 발표
        for back in backs:
            iss = slot - pd.Timedelta(hours=back)
            if iss.hour not in ISSUE_HOURS or iss in self.issues or self.fatal:
                continue
            st, _ = self.get_issue(iss, attempt=1)
            if back in needed:
                for k, wait in enumerate(NEEDED_ISSUE_RETRY_S, start=2):
                    if st != "retry" or self.fatal:
                        break
                    self.clock.sleep(wait)
                    st, _ = self.get_issue(iss, attempt=k)
            got += st in ("ok", "partial")
        return got

    def _late_retries(
        self, issue: pd.Timestamp, st: str, chk: dict | None, out: dict
    ) -> tuple[str, dict | None]:
        """마감 뒤 지연 재실행에서 서비스 발표 첫 시도가 일시 오류(`retry`)면
        LATE_SERVICE_RETRY_S 만큼 기다렸다 다시 받는다.
        `ok`·`partial`·`incomplete`·`nodata`·`fatal` 은 다시 받지 않는다(필요한 앞선 발표와 같은 규칙).
        시작 전에 `쓴 시간 + 대기 > 상한`이면 그 재시도는 하지 않고 `out["retry_skipped"]` 에 남긴다
        (조용히 넘기지 않음). 시작한 재시도는 끝까지 한다. 시간은 `clock` 으로 잰다."""
        assert self.budget is not None
        for wait in LATE_SERVICE_RETRY_S:
            if st != "retry" or self.fatal:
                break
            if not self.budget.allows(wait):
                out["retry_skipped"] = True
                break
            t0 = self.clock.now()
            self.clock.sleep(wait)
            out["attempts"] += 1
            st, chk = self.get_issue(issue, out["attempts"])
            self.budget.charge((self.clock.now() - t0).total_seconds())
            out["last"] = st
            if chk is not None and chk["required_ok"]:
                out["required_ok"] = True
                if out["received_at"] is None:
                    out["received_at"] = self.clock.now()
            if st == "ok":
                out.update(complete8=True, received_at=self.clock.now())
        return st, chk

    def collect_service(self, issue: Any, wait: bool = True) -> dict:
        """서비스 발표를 마감까지 받기. wait=False면 지금 한 번만(시험 실행).
        반환 dict(received_at, complete8, required_ok, attempts, last, late)"""
        issue = pd.Timestamp(issue)
        self.service_issue = issue
        start, deadline = slot_times(issue)
        out = dict(received_at=None, complete8=False, required_ok=False, attempts=0, last="", late=False)
        now = self.clock.now()
        offsets: list[int | None] = [o for o in RETRY_MIN if start + pd.Timedelta(minutes=o) <= deadline]
        if now > deadline:  # 마감 뒤에 실행: 한 번만(지연 수집)
            offsets, out["late"] = [None], True
        elif not wait:
            offsets = [None]
        caught = False
        for o in offsets:
            if o is not None:
                t_try = start + pd.Timedelta(minutes=o)
                now = self.clock.now()
                if now < t_try:
                    self.clock.sleep((t_try - now).total_seconds())
                elif now > deadline:
                    break
            out["attempts"] += 1
            st, chk = self.get_issue(issue, out["attempts"])
            out["last"] = st
            if chk is not None and chk["required_ok"]:
                out["required_ok"] = True
                if out["received_at"] is None:
                    out["received_at"] = self.clock.now()
            if st == "ok":
                out.update(complete8=True, received_at=self.clock.now())
            if not caught:  # 첫 시도 뒤: 직전 발표를 먼저 확보
                self.catch_up(issue)
                caught = True
            if out["late"] and wait and self.budget is not None:
                st, chk = self._late_retries(issue, st, chk, out)
            if st in ("ok", "fatal"):
                break
        if not caught:
            self.catch_up(issue)
        return out

    def raw_path(self, issue: Any) -> str:
        """Storage 버킷 raw 안의 위치: 대표 fcst/<격자>/<연>/<월>/<발표>.json.gz, 대표 밖 fcst-ext/…(90일).
        발표마다 한 파일이고, 다시 받으면 덮어쓴다."""
        return storage_raw_path(raw_prefix(self.representative), f"{self.nx}_{self.ny}", pd.Timestamp(issue))

    def keeps_raw(self, issue: Any) -> bool:
        """이 발표의 원문을 Storage에 올리나: 대표는 받은 발표 전부, 대표 밖은 서비스 발표만(결정 0029)."""
        return self.representative or self.service_issue is None or pd.Timestamp(issue) == self.service_issue

    def raw_files(self) -> dict[str, bytes]:
        """계산에 쓴 발표마다 응답 원문(여러 쪽)을 한 파일로 압축.
        단기예보 API는 지난 하루치만 주므로 여기 쌓아 둔다."""
        out = {}
        for issue, pages in self.raw_pages.items():
            if not self.keeps_raw(issue):
                continue
            doc = dict(
                issue=f"{issue:%Y-%m-%d %H:%M}",
                grid=f"{self.nx}_{self.ny}",
                pages=[
                    p.decode("utf-8", "replace") if isinstance(p, bytes | bytearray) else str(p)
                    for p in pages
                ],
            )
            out[self.raw_path(issue)] = gzip.compress(
                json.dumps(doc, ensure_ascii=False).encode("utf-8"), mtime=0
            )
        return out

    def archive(self) -> ForecastArchive:
        a = ForecastArchive()
        if self.issues:
            a.add_items(pd.concat([self.issues[k] for k in sorted(self.issues)]))
        return a


# ── 결과 분류 ───────────────────────────────────────────────────────────
def slot_result(col: dict, svc: dict) -> str:
    """회차 결과 (데이터 계약 forecast_runs.result 다섯 가지). cropwater slot_result와 같은 순서.
    cropwater의 '백업: 직전 발표 (S3)'는 '백업: 직전 발표'로 두고 일사 방식 칸(rs_method)에 S3를 남긴다.
    svc["rs_base"]: 그 지점의 평소 일사 방식. 하늘상태 계수(S4)가 없는 지점(춘천 밖, 물6)은 S3가 평소 방식이라
    S3로 계산해도 '백업'이 아니다. 없으면 S4(춘천)로 본다."""
    if not svc.get("ok"):
        return "실패"
    if col.get("late") and col.get("required_ok") and not svc.get("backup"):
        return "지연 수집"
    # 계산 조건이 없는 지점(calc=False)은 3일 전망을 만들지 않아 일사 방식(rs_method)이 비어 있다.
    # 그래도 서비스 발표를 정시에 다 받았으면 정시 성공이다(안 그러면 slot_done 이 영영 안 끝난다, 결정 0029)
    rs_ok = (not svc.get("calc", True)) or svc.get("rs_method") == svc.get("rs_base", "S4")
    if col.get("complete8") and not svc.get("backup") and rs_ok:
        return "정시 성공"
    if svc.get("backup"):
        return "백업: 직전 발표"
    return "백업: S3"


# ── 한 지점 계산 ────────────────────────────────────────────────────────
def _jsonable(row: dict) -> dict:
    out = {}
    for k, v in row.items():
        if isinstance(v, dt.date | pd.Timestamp):
            out[k] = v.isoformat()[:10] if not isinstance(v, pd.Timestamp) else v.date().isoformat()
        elif isinstance(v, float) and v != v:  # NaN
            out[k] = None
        else:
            out[k] = v
    return out


WB_COLS = (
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
)
SOIL_WATER_COLS = (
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
)
WEATHER_COLS = (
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
)


@dataclass
class SlotResult:
    run_name: str
    issue: pd.Timestamp
    forecast_runs: list[dict] = field(default_factory=list)
    weather_daily: list[dict] = field(default_factory=list)
    water_balance_daily: list[dict] = field(default_factory=list)
    soil_water_daily: list[dict] = field(default_factory=list)
    water_outlook: list[dict] = field(default_factory=list)
    water_outlook_summary: list[dict] = field(default_factory=list)
    log: RunLog = field(default_factory=RunLog)
    stations: list[dict] = field(default_factory=list)  # 지점별 요약 (사람이 읽는 보고)
    raw_files: dict[str, bytes] = field(default_factory=dict)  # Storage 버킷 raw 에 올릴 파일
    problems: list[str] = field(default_factory=list)  # 계약 검사·올리기에서 생긴 문제
    warnings: list[str] = field(
        default_factory=list
    )  # 실패는 아니지만 알릴 것(격자 비어 있음·다름 결정 0025, 관측 전용 지점 문제 결정 0026)
    uploaded: bool = False
    contract_checked: bool = False  # 쓰지 않는 시험 실행에서 계약 검사를 미리 돌렸나(결정 0028)
    # 한 회차 단계별 시간·지점 수(요약에 기록, S4 켜기 단계마다 실측하려고 — 결정 0029)
    fc_seconds: float = 0.0
    fc_n: int = 0
    obs_seconds: float = 0.0
    obs_n: int = 0
    calc_seconds: float = 0.0  # 시나리오 계산에 쓴 시간(API 기다림 제외, 결정 0030)
    calc_n: int = 0  # 계산한 시나리오 수
    # 지연 재실행 서비스 발표 재시도에 쓴 시간·횟수·상한에 걸린 지점(#118, 결정 0036). 정시 회차는 비어 있다
    retry_budget: RetryBudget = field(default_factory=RetryBudget)
    wb_backfill: bool = False  # water_balance_daily 소급 실행인가(--wb-backfill)
    egress_line: str = ""  # DB에서 내려받은 바이트 한 줄(io/egress, 결정 0031). main 이 채운다
    slot_skipped: list[str] = field(default_factory=list)  # 회차 시간 상한(SLOT_MAX_S)으로 건너뛴 지점(#156)

    @property
    def failed(self) -> bool:
        return (
            any(r["result"] == "실패" for r in self.forecast_runs)
            or any(not s["asos_ok"] for s in self.stations if not s.get("obs_only"))
            or bool(self.problems)
        )


ASOS_RETRY_S = (30, 90, 180)  # ASOS 일시 오류(시간 초과·서버 오류)면 30초·90초·3분 뒤 다시 (모두 4번)


def fetch_weather(
    key, stn_id, st, start, end, http, clock, log, retry_s: Sequence[int] = ASOS_RETRY_S
) -> tuple[list[dict], dict]:
    """ASOS start~end → (일 기상값 목록, ASOS 조회 결과). 일시 오류(retry)는 retry_s 만큼 더 시도한다
    (대표 지점은 30·90·180초 = 세 번 더, 관측만 하는 지점은 30·90초 = 두 번 더)"""
    for attempt in range(1, len(retry_s) + 2):
        res = kma.fetch_asos_days(key, stn_id, start, end, http)
        for page, body in res["bodies"]:
            log.raw.append((f"asos_{stn_id}_{start:%Y%m%d}_{end:%Y%m%d}_a{attempt}_p{page}", body))
        log.add(clock, "asos", f"{stn_id} {start}~{end}", attempt, res, res["status"])
        if res["status"] != "retry" or attempt > len(retry_s):
            break
        clock.sleep(retry_s[attempt - 1])
    items = [it for it in res["items"] if start <= dt.date.fromisoformat(str(it.get("tm", ""))[:10]) <= end]
    return daily_weather(items, station_meta(st)), res


def _soil_season_start(day: dt.date, backfill: bool = False) -> dt.date:
    """작물 공통 물 상태 계산 시작일: 소급(--soil-backfill)이나 1~2월은 그해 1/1, 평소 3~12월은 그해 3/1."""
    return dt.date(day.year, 1, 1) if (backfill or day.month < 3) else dt.date(day.year, 3, 1)


def season_protection(
    d: Dictionaries, s: Mapping[str, Any], result: "SlotResult", stn_id: str
) -> bool | None:
    """조건의 작형이 시설 재배(`crop_seasons.is_protected`)인가 (이슈 #128, 결정 0039).
    사전 줄에 is_protected 가 없거나 비어 있으면(열 이름이 바뀌었거나 읽는 열이 빠짐) None 을 돌려주고
    문제로 남긴다: 조용히 거짓(노지)으로 두면 시설 포도에 바깥 비를 넣고 보통 판정을 하기 때문이다.
    부르는 쪽이 그 조건을 건너뛴다."""
    v = (d.seasons.get(s["season_type_id"]) or {}).get("is_protected")
    if v is None:
        result.problems.append(
            f"{stn_id} {s['scenario_id']}: 작형 {s['season_type_id']}의 is_protected 를 읽지 못해"
            "(열이 없거나 비어 있음) 이 조건은 계산하지 않음"
        )
        return None
    return _is_true(v)


def _add_wb_rows(
    result: "SlotResult",
    stn_id: str,
    s: Mapping[str, Any],
    wb: list[dict],
    prev: dt.date,
    window_only: bool,
) -> None:
    """한 조건의 물수지에서 올릴 줄만 결과에 더한다(core/wb_upload, 결정 0042: 끝난 작기의 지난 줄은
    다시 쓰지 않음). 끝난 작기인데 dormant 가 아닌 줄을 뺐으면 경고에 남긴다."""
    rows, dropped = upload_rows(
        wb, s.get("season_end"), prev - dt.timedelta(days=SOIL_UPLOAD_DAYS - 1), window_only
    )
    for r in rows:
        result.water_balance_daily.append(
            _jsonable(dict(scenario_id=s["scenario_id"], date=r["date"], **{k: r[k] for k in WB_COLS}))
        )
    if dropped:
        result.warnings.append(
            f"{stn_id} {s['scenario_id']}: 끝난 작기(season_end {str(s['season_end'])[:10]}) 뒤인데 "
            f"dormant 가 아닌 물수지 {dropped}줄은 올리지 않음 — 작형의 단계 일수가 작기 끝보다 긴지 확인"
        )


def _scenario_info(d: Dictionaries, s: Mapping[str, Any], crop: Any, protected: bool, wb: list[dict]) -> dict:
    """지점 요약의 조건 한 줄. 시설 재배는 Dr 대신 마지막 날 ETc(쓰는 물)를 싣는다."""
    info = dict(
        scenario_id=s["scenario_id"],
        crop_id=s.get("crop_id"),
        is_default=bool(s.get("is_default")),
        season_name=(d.seasons.get(s["season_type_id"]) or {}).get("name_ko"),
        protected=protected,
        kc_mid=round(crop.kc_mid, 4),
        kc_end=round(crop.kc_end, 4),
    )
    if wb:
        last = wb[-1]
        info.update(last_date=str(last["date"]), status=last["status"])
        if protected:
            info.update(dr_mm=None, etc_mm=round(last["etc_mm"], 2))
        else:
            info.update(dr_mm=round(last["dr_mm"], 1))
    return info


def run_station(
    name: str,
    issue: pd.Timestamp,
    stn_id: str,
    d: Dictionaries,
    weather: list[dict],
    col: dict | None,
    collector: ForecastCollector | None,
    err_all: pd.DataFrame,
    result: SlotResult,
    soil_backfill: bool = False,
    use_scenarios: bool = True,
) -> dict:
    """한 지점의 계산 조건 모두 → 결과 줄. 반환: 지점 요약.
    use_scenarios=False 면 시드된 계산 조건을 무시한다(대표 밖 지점, NONREP_SCENARIOS 꺼짐, 결정 0030)."""
    st = d.stations[stn_id]
    D = issue.normalize()
    prev = (D - pd.Timedelta(days=1)).date()
    scen = d.scenarios_for(stn_id, D.year) if use_scenarios else []
    # 대표 밖 지점은 water_balance_daily 도 어제 포함 14일 창만 올린다(결정 0026 12번 확장, 0030).
    # 계산은 작기 시작부터
    # 다시 하므로 창 안 값은 전체와 같다. 소급(--soil-backfill)은 창이 없다.
    # 작기가 끝난 조건은 지점·소급과 상관없이 창 줄만 올린다(결정 0042).
    window_only = not (soil_backfill or is_representative(st))
    summary = dict(
        stn_id=stn_id,
        name=st.get("name_ko"),
        n_weather=len(weather),
        scenarios=[],
        error="",
        representative=is_representative(st),
    )
    forecast = collector is not None
    stab = pd.DataFrame()
    if forecast:
        arch = collector.archive()
        stab = service_table(
            arch,
            lat=float(st["lat"]),
            lon=float(st["lon"]),
            start=issue - pd.Timedelta(hours=CATCHUP_H),
            end=issue,
        )
        s3, s4 = load_s3_coef(stn_id), load_s4_coef(stn_id)
        err = pooled_errors(err_all, stn_id)
    svc = dict(
        ok=forecast, backup=None, rs_method=None, src_run=None, obs_prev=None, error="", calc=bool(scen)
    )
    if forecast:
        svc["rs_base"] = "S4" if len(s4) else "S3"  # 하늘상태 계수가 없는 지점은 S3가 평소 방식
    if forecast and collector.fatal:
        svc.update(ok=False, error=collector.fatal)
    elif forecast and (stab.empty or stab[(stab.run == issue) & (stab.run_name == name)].empty):
        svc.update(ok=False, error="24시간 안에 쓸 수 있는 발표 없음")
    methods: set[str] = set()
    t_calc = time.perf_counter()
    for s in scen:
        crop0 = crop_params(d, s)
        protected = season_protection(d, s, result, stn_id)
        if protected is None:  # is_protected 를 못 읽음: 노지로 가정하지 않고 이 조건은 계산하지 않는다
            continue
        crop = adjust_crop(crop0, stage_climate(weather, crop0), crop_height(d, s))
        soil = soil_of(s)
        days = [w for w in weather if w["date"] >= crop.season_start]
        fill, ft = {}, None
        if forecast and svc["ok"]:
            ft_all = forecast_table(stab, float(st["lat"]), float(st["elev_m"]), s3, s4, crop.kc)
            rows = ft_all[(ft_all.run == issue) & (ft_all.run_name == name)]
            main = rows.sort_values("lead_day").head(MAIN_DAYS)
            if main["ETc_main"].isna().any():
                svc.update(ok=False, error="주 지표 3일 중 예보 ETc가 빈 날 있음")
            else:
                ft = ft_all.drop(index=rows.index[rows["ETc_main"].isna()])  # 대체 발표가 담지 못한 마지막 날
                fill = fill_from_forecast(ft)
        end = prev if forecast and svc["ok"] else None
        wb = (
            observed_water_balance(days, crop, soil, forecast_fill=fill, end=end, protected=protected)
            if days or end
            else []
        )
        _add_wb_rows(result, stn_id, s, wb, prev, window_only)
        info = _scenario_info(d, s, crop, protected, wb)
        if ft is not None and svc["ok"] and wb:
            try:
                lag_fb = False
                if protected:
                    # 시설 재배: 비를 넣지 않고 Dr 도 계산하지 않으므로 Dr 이어 계산용 준비(관측 물수지 표 ·
                    # 지연일 채움)를 하지 않고, 회차 기록(obs_prev_date · 백업)도 노지 조건의 값 그대로 둔다
                    ol = service_outlook_etc_only(ft, err, name, issue)
                else:
                    owb = wb_frame(wb)
                    last = last_observed(owb, D)
                    obs_last = last if (last is not None and last < D - pd.Timedelta(days=1)) else None
                    if obs_last is not None:
                        missing_days = lag_days_without_forecast(ft, obs_last, issue)
                        if missing_days:
                            # A(이슈 #100): 지연일의 아침 D+0 예보를 구할 수 없으면 실패하지 않고
                            # 채운 줄(앞 7일 평균 ETo,
                            # 강수 0)로 어제부터 출발한다. 결과는 기존 '백업' 구분으로 남긴다.
                            obs_last, lag_fb = None, True
                            shown = ", ".join(f"{x:%m/%d}" for x in missing_days)
                            note = (
                                f"{stn_id} {st.get('name_ko') or ''}: 지연일({shown}) 예보를 구할 수 없어 "
                                "채운 값(앞 7일 평균 ETo, 강수 0)으로 전망을 출발함 — 백업"
                            ).replace("  ", " ")
                            if note not in result.warnings:
                                result.warnings.append(note)
                    ol = service_outlook(
                        ft, owb, soil.taw_mm, soil.raw_mm, soil.ea, err, name, issue, obs_last=obs_last
                    )
                days_ = ol["days"]
                methods |= set(days_["rs_method"].dropna())
                issue_backup = bool(days_["backup"].iloc[0])
                svc.update(
                    backup=bool(svc.get("backup")) or issue_backup or lag_fb,
                    src_backup=bool(svc.get("src_backup"))
                    or issue_backup,  # 직전 발표를 쓴 경우만 src_run_at 을 남긴다
                    src_run=pd.Timestamp(days_["src_run"].iloc[0]),
                )
                if not protected:
                    svc["obs_prev"] = ol["prev"].date()
                for o in outlook_rows(ol, soil.raw_mm):
                    result.water_outlook.append(
                        _jsonable(
                            dict(
                                run_at=_iso(issue),
                                stn_id=stn_id,
                                collector=COLLECTOR,
                                scenario_id=s["scenario_id"],
                                **o,
                            )
                        )
                    )
                summ = outlook_summary(ol, soil.raw_mm, crop.kc(_start_day(ol)), crop.kc(D.date()))
                result.water_outlook_summary.append(
                    _jsonable(
                        dict(
                            run_at=_iso(issue),
                            stn_id=stn_id,
                            collector=COLLECTOR,
                            scenario_id=s["scenario_id"],
                            **summ,
                        )
                    )
                )
                if not protected:
                    info.update(start_dr_mm=round(ol["start"], 1), need=ol["need"])
            except Exception as e:  # 계산 오류도 회차 실패로 남긴다(조용히 넘어가지 않음)
                svc.update(ok=False, error=f"{type(e).__name__}: {e}"[:200])
        summary["scenarios"].append(info)
    result.calc_seconds += time.perf_counter() - t_calc
    result.calc_n += len(scen)
    if st.get("has_forecast") and weather and d.soils:
        soil_start = _soil_season_start(prev, backfill=soil_backfill)
        soil_days = [w for w in weather if w["date"] >= soil_start]
        cutoff = None if soil_backfill else (prev - dt.timedelta(days=SOIL_UPLOAD_DAYS - 1))
        soils_sorted = sorted(d.soils.values(), key=lambda x: (x.get("sort_order", 0), x["soil_code"]))
        for soil_row in soils_sorted:
            if soil_row.get("fc") is None or soil_row.get("wp") is None:
                continue
            s_rows = soil_water_rows(soil_days, float(soil_row["fc"]), float(soil_row["wp"]))
            for r in s_rows:
                if cutoff is not None and r["date"] < cutoff:
                    continue
                result.soil_water_daily.append(
                    _jsonable(
                        dict(
                            stn_id=stn_id,
                            soil_code=soil_row["soil_code"],
                            date=r["date"],
                            **{k: r[k] for k in SOIL_WATER_COLS},
                        )
                    )
                )
    if forecast:
        svc["rs_method"] = "S3" if "S3" in methods else ("S4" if methods else None)
        on_time = bool(
            col["complete8"]
            and col["received_at"] is not None
            and pd.Timestamp(col["received_at"]) <= slot_times(issue)[1]
            and not col.get("late")
        )
        res_name = slot_result(col, svc)
        result.forecast_runs.append(
            dict(
                run_at=_iso(issue),
                run_name=name,
                stn_id=stn_id,
                started_at=col["started_at"],
                finished_at=_iso(collector.clock.now()),
                result=res_name,
                on_time=on_time,
                src_run_at=_iso(svc["src_run"]) if svc.get("src_backup", svc.get("backup")) else None,
                rs_method=svc["rs_method"],
                obs_prev_date=None if svc["obs_prev"] is None else svc["obs_prev"].isoformat(),
                attempts=max(int(col["attempts"]), 1),
                collector=COLLECTOR,
                raw_path=_raw_path(collector, svc.get("src_run") or issue),
                error=(svc["error"] or None),
            )
        )
        summary.update(result=res_name, on_time=on_time, attempts=col["attempts"], error=svc["error"])
    return summary


def _start_day(ol: dict) -> dt.date:
    if ol.get("etc_only"):
        return ol["start_date"].date()
    return (ol["pre"][-1]["date"] if ol["pre"] else ol["prev"]).date()


def _raw_path(collector: "ForecastCollector", issue: Any) -> str | None:
    issue = pd.Timestamp(issue)
    # 대표 밖은 서비스 발표 원문만 올리므로, 대신 쓴 앞선 발표를 가리키면 없는 파일이 된다
    return collector.raw_path(issue) if issue in collector.raw_pages and collector.keeps_raw(issue) else None


def is_representative(st: dict) -> bool:
    """대표 10곳인가(`stations.is_representative`, 결정 0029 ②).
    칸이 없으면 대표로 본다 — 대표의 앞선 발표·원문을
    줄이지 않는 안전한 쪽. (실제 DB에는 칸이 있고 기본 거짓이다.)"""
    return bool(st.get("is_representative", True))


def collect_stations(d: Dictionaries) -> list[str]:
    """기본으로 도는 지점: 수집 지점(has_forecast). 전 지점으로 넓힐 때(#28)는 has_forecast 만 켜면
    수집·감시·slot_done 이 함께 따라간다 (결정 0007 보충, 0017)."""
    return sorted(
        (k for k, st in d.stations.items() if st.get("has_forecast")),
        key=lambda k: d.stations[k].get("sort_order", 0),
    )


def _is_true(v: Any) -> bool:
    return v is True or str(v).strip().lower() == "true"


def obs_all_enabled(env: Mapping[str, str] | None = None) -> bool:
    """관측 물 계산을 운영 지점 전부로 넓힐지. Actions 변수 OBS_ALL_STATIONS 가 true 일 때만 켜짐(기본 꺼짐).
    비상 정지 변수(RETENTION_AUTO_APPLY)와 반대로 "켜는" 변수다. 새 수집은 승인된 뒤에만 켜져야 한다."""
    env = os.environ if env is None else env
    return str(env.get(OBS_SWITCH, "")).strip().lower() == "true"


def nonrep_scenarios_enabled(env: Mapping[str, str] | None = None) -> bool:
    """대표 밖 예보 지점에 시드된 계산 조건(사과·배추)으로 3일 전망·물수지를 만들지. Actions 변수
    NONREP_SCENARIOS 가 true 일 때만 켜짐(기본 꺼짐, 결정 0030).
    꺼져 있으면 시나리오가 시드돼 있어도 무시한다."""
    env = os.environ if env is None else env
    return str(env.get(NONREP_SWITCH, "")).strip().lower() == "true"


def observation_stations(d: Dictionaries) -> list[str]:
    """관측 대상 = 운영 지점(is_active). 폐지·휴지 지점은 새 줄을 쓰지 않는다(결정 0024)."""
    return sorted(
        (k for k, st in d.stations.items() if _is_true(st.get("is_active"))),
        key=lambda k: (d.stations[k].get("sort_order", 0), k),
    )


def observation_only_stations(d: Dictionaries) -> list[str]:
    """관측만 하는 지점 = 운영 지점 중 예보 지점(has_forecast)이 아닌 곳 (작물 공통 12토성만, 결정 D1·D2)."""
    return [k for k in observation_stations(d) if not d.stations[k].get("has_forecast")]


def has_calc_inputs(st: Mapping[str, Any]) -> bool:
    """ETo·물 계산에 필요한 지점 값(위경도·고도·풍속계 높이)이 모두 있나"""
    return all(st.get(c) is not None for c in ("lat", "lon", "elev_m", "wind_height_m"))


def default_soil_code(soils: Mapping[str, Mapping[str, Any]] | Sequence[Mapping[str, Any]]) -> str | None:
    """감시가 "어제 줄이 있나"를 볼 때 쓰는 토성 하나: 기본(is_default) 토성, 없으면 정렬 첫
    토성."""
    rows = list(soils.values() if isinstance(soils, Mapping) else soils)
    if not rows:
        return None
    rows.sort(key=lambda x: (x.get("sort_order", 0), x["soil_code"]))
    pick = next((x for x in rows if _is_true(x.get("is_default"))), rows[0])
    return pick["soil_code"]


def load_soil_prior(
    base: str, key: str, stations: Sequence[str], day: dt.date, http=rest_get
) -> dict[tuple[str, str], dict]:
    """창 재계산의 시작점: 그 날짜(창 시작 전날)의 soil_water_daily 줄 → {(지점, 토성): {dr_mm, dp_mm,
    filled}}.
    지점 × 토성 줄이 1,000줄을 넘어(97 × 12) 쪽으로 나눠 읽는다. 읽기만 한다."""
    if not stations:
        return {}
    query = (
        f"select=stn_id,soil_code,dr_mm,dp_mm,filled&date=eq.{day}"
        f"&stn_id=in.({','.join(str(s) for s in stations)})&order=stn_id,soil_code"
    )
    out: dict[tuple[str, str], dict] = {}
    for r in read_pages(base, key, "soil_water_daily", http, query):
        num = lambda v: None if v is None else float(v)  # noqa: E731
        out[(str(r["stn_id"]), r["soil_code"])] = dict(
            dr_mm=num(r.get("dr_mm")), dp_mm=num(r.get("dp_mm")), filled=bool(r.get("filled"))
        )
    return out


def rs_source_state(base: str, key: str, http=rest_get) -> tuple[bool, str]:
    """DB weather_daily 에 rs_source 칸이 있나(C7, CropMon 반영 여부). (있음?, 빼고 올릴 때 보고 문구).
    있다고 확인될 때만 올린다. 없거나 확인하지 못하면 그 칸만 빼고 올려 weather_daily 쓰기 전체가
    실패하지 않게 하되
    문구를 요약에 남긴다(조용히 넘어가지 않음)."""
    try:
        if column_exists(base, key, "weather_daily", "rs_source", http):
            return True, ""
        return False, "weather_daily.rs_source 칸이 DB에 없어 그 칸만 빼고 올림 (CropMon C7 반영 대기)"
    except Exception as e:
        return False, f"weather_daily.rs_source 칸이 있는지 확인하지 못해({str(e)[:120]}) 그 칸만 빼고 올림"


@dataclass(frozen=True)
class DispatchOptions:
    stations: list[str] | None  # None = 기본 대상
    soil_backfill: bool
    write: bool
    skip_if_done: bool
    wb_backfill: bool = False  # water_balance_daily 소급(--wb-backfill, 결정 0030)
    nonrep_dry: bool = False  # 시험 실행에서만: NONREP_SCENARIOS 변수 없이도 대표 밖 전망을 계산해 본다


def dispatch_options(
    event: str,
    stations: str = "",
    backfill: str = "",
    dry_run: str = "",
    wb_backfill: str = "",
    nonrep_scenarios: str = "",
) -> DispatchOptions:
    """실행 방식(collect.yml)에서 넘어온 값 → 실제 옵션. **새 입력(지점·소급·시험 실행)은
    workflow_dispatch 에서만 쓴다.**
    예약(schedule) 실행은 입력이 어떻게 와도 지금과 같다(기본 대상, 쓰기, 끝난 회차는 건너뜀).
    지점이나 소급이나 시험 실행을 적은 수동 실행은 끝난 회차를 건너뛰지 않는다(그래야 소급·점검이 돈다)."""
    if event != "workflow_dispatch":
        return DispatchOptions(None, False, True, True)  # 예약 실행은 입력이 어떻게 와도 같다
    ids = [t.strip() for t in str(stations or "").split(",") if t.strip()]
    for t in ids:
        if not re.fullmatch(r"[0-9]{1,5}", t):
            raise SystemExit(f"지점 번호는 숫자만 쉼표로 적습니다: {t!r}")
    bf = str(backfill or "").strip().lower() == "true"
    dry = str(dry_run or "").strip().lower() == "true"
    wb = str(wb_backfill or "").strip().lower() == "true"
    nr = str(nonrep_scenarios or "").strip().lower() == "true"
    if wb and bf:
        raise SystemExit("soil_backfill 과 wb_backfill 은 동시에 켤 수 없습니다(하나씩 따로 실행)")
    if nr and not dry:
        raise SystemExit(
            "nonrep_scenarios 입력은 dry_run 과 함께만 씁니다"
            "(변수 NONREP_SCENARIOS 없이 전망을 써 버리지 않게)"
        )
    return DispatchOptions(ids or None, bf, not dry, not (ids or bf or dry or wb), wb, nr)


def check_backfill_scope(
    d: Dictionaries, stations: Sequence[str] | None, soil_backfill: bool, obs_all: bool
) -> None:
    """소급은 관측만 하는 지점 20곳까지(사용자 확정). 지점을 안 적으면 97곳 전부라 멈춘다. 스위치가 꺼져
    있거나
    소급이 아니면 검사하지 않는다."""
    if not (soil_backfill and obs_all):
        return
    only = observation_only_stations(d)
    targets = only if not stations else [s for s in stations if s in set(only)]
    if len(targets) > OBS_BACKFILL_MAX:
        raise SystemExit(
            f"소급은 관측만 하는 지점을 한 번에 {OBS_BACKFILL_MAX}곳까지만 합니다(지금 {len(targets)}곳). "
            f"지점 번호(stations)를 {OBS_BACKFILL_MAX}곳 이하로 적어 주세요"
        )


def wb_backfill_stations(d: Dictionaries, year: int | None = None) -> list[str]:
    """water_balance_daily 소급 대상: 대표가 아니고 그해 계산 조건이 시드된 운영 지점."""
    return [
        s
        for s in observation_stations(d)
        if not is_representative(d.stations[s]) and d.scenarios_for(s, year)
    ]


def check_wb_backfill_scope(d: Dictionaries, stations: Sequence[str] | None, year: int | None = None) -> None:
    """물수지 소급은 계산 조건이 시드된 대표 밖 지점 20곳까지, 지점 번호를 적어야 한다(결정 0030)."""
    if not stations:
        raise SystemExit(
            f"물수지 소급은 지점 번호(stations)를 적어야 합니다"
            f"({WB_BACKFILL_MAX}곳 이하, 계산 조건이 시드된 대표 밖 지점)"
        )
    ok = set(wb_backfill_stations(d, year))
    bad = [s for s in stations if s not in ok]
    if bad:
        raise SystemExit(
            f"물수지 소급 대상이 아닌 지점: {', '.join(bad)} "
            "(대표이거나 계산 조건이 시드되지 않았거나 운영 지점이 아님)"
        )
    if len(stations) > WB_BACKFILL_MAX:
        raise SystemExit(
            f"물수지 소급은 한 번에 {WB_BACKFILL_MAX}곳까지만 합니다(지금 {len(stations)}곳). "
            f"지점 번호(stations)를 {WB_BACKFILL_MAX}곳 이하로 적어 주세요"
        )


def run_wb_backfill(
    name: str,
    issue: Any,
    d: Dictionaries,
    key: str,
    stations: Sequence[str],
    http: kma.Http = kma.http_get,
    clock: Clock | None = None,
) -> SlotResult:
    """water_balance_daily 소급(결정 0030): **예보·전망·forecast_runs 없이** ASOS만 받아
    그해 작기 시작~어제(ASOS가 있는 마지막 날)까지 물수지를 계산한다.
    정기 회차와 같은 날짜부터(3/1) 같은 계산을 하므로 값이 같다. 작기가 끝난 조건은 14일 창의
    dormant 줄만 올린다(지난 줄은 다시 쓰지 않음, 결정 0042). 어제가 아직 ASOS에
    없으면 그날 줄은 정기 회차가 예보로 채운다. ASOS가 실패한 지점이 있으면 문제로 남긴다(쓰지 않는다)."""
    clock = clock or Clock()
    issue = pd.Timestamp(issue)
    result = SlotResult(run_name=name, issue=issue, wb_backfill=True)
    D = issue.normalize()
    prev = (D - pd.Timedelta(days=1)).date()
    for stn_id in stations:
        st = d.stations[stn_id]
        scen = d.scenarios_for(stn_id, D.year)
        starts = [dt.date.fromisoformat(str(s["season_start"])[:10]) for s in scen]
        starts.append(_soil_season_start(prev))  # 예보 지점과 같은 날짜(3/1)부터 받아야 정기 회차와 값이 같다
        start = min(starts)
        weather, res = (
            fetch_weather(key, stn_id, st, start, prev, http, clock, result.log)
            if start <= prev
            else ([], {})
        )
        summary = dict(
            stn_id=stn_id,
            name=st.get("name_ko"),
            n_weather=len(weather),
            scenarios=[],
            error="",
            representative=False,
            asos_ok=res.get("status") == "ok" if res else True,
            asos_last=str(weather[-1]["date"]) if weather else None,
            asos_status=res.get("status") if res else "조회 안 함",
        )
        if not summary["asos_ok"]:
            result.problems.append(
                f"{stn_id} {st.get('name_ko') or ''} ASOS 실패({summary['asos_status']}) — 소급 안 함"
            )
        t_calc = time.perf_counter()
        for s in scen:
            crop0 = crop_params(d, s)
            protected = season_protection(d, s, result, stn_id)
            if protected is None:  # is_protected 를 못 읽음: 노지로 가정하지 않고 계산하지 않는다
                continue
            crop = adjust_crop(crop0, stage_climate(weather, crop0), crop_height(d, s))
            soil = soil_of(s)
            days = [w for w in weather if w["date"] >= crop.season_start]
            wb = (
                observed_water_balance(days, crop, soil, forecast_fill={}, end=None, protected=protected)
                if days
                else []
            )
            _add_wb_rows(result, stn_id, s, wb, prev, window_only=False)
            info = _scenario_info(d, s, crop, protected, wb)
            summary["scenarios"].append(info)
        result.calc_seconds += time.perf_counter() - t_calc
        result.calc_n += len(scen)
        result.stations.append(summary)
    return result


def _grid_warning(stn_id: str, st: dict, result: SlotResult) -> None:
    """예보 지점의 격자 점검(결정 0025). DB 격자가 비어 있으면 그 지점 예보만 건너뛰고(관측은 계속),
    DB 격자가 계산값과 다르면 DB 값으로 예보를 계속하되 경고한다."""
    c = check_station_grid(st)
    label = f"{stn_id} {st.get('name_ko') or ''}".strip()
    if c.status == "missing":
        calc = f" 계산값은 {c.calc[0]},{c.calc[1]}" if c.calc else ""
        result.warnings.append(
            f"{label}: 예보 격자가 비어 있어 예보를 건너뜀(관측은 계속).{calc} CropMon 격자 시드 필요"
        )
    elif c.status == "differs":
        result.warnings.append(
            f"{label}: DB 격자 {c.db[0]},{c.db[1]}가 계산값 {c.calc[0]},{c.calc[1]}과 다름 "
            "— DB 값으로 예보 계속"
            "(경계 근처 좌표 차이일 수 있음)"
        )


def run_obs_station(
    stn_id: str,
    issue: pd.Timestamp,
    d: Dictionaries,
    key: str,
    http: kma.Http,
    clock: Clock,
    result: SlotResult,
    fetched_at: str | None,
    soil_backfill: bool = False,
    soil_prior: Mapping[tuple[str, str], Mapping[str, Any]] | None = None,
) -> tuple[dict, bool]:
    """관측만 하는 지점 하나(결정 0026): ASOS 1/1~어제 한 번 → 일 기상값·ETo → 토성별 작물 공통 물 상태.
    예보·계산 조건(사과·배추)·forecast_runs 는 만들지 않는다(D1·D2).
    평소 회차는 weather_daily·soil_water_daily 를 최근 14일만 올린다. 계산은 1/1부터 받은 기상값 전체로
    하고(월 단위
    일사 규칙·ETo 채우기를 소급 때와 같게), 토양은 창 시작 전날의 DB 줄(soil_prior)에서 이어 계산한다.
    시작점이
    없는 토성이 있으면 그 지점은 전체 재계산(올리는 건 창만)하고 반환값 둘째(시작점 없음)가 True 다.
    반환: (지점 요약, 시작점 없음)"""
    st = d.stations[stn_id]
    prev = (issue.normalize() - pd.Timedelta(days=1)).date()
    win_start = prev - dt.timedelta(days=SOIL_UPLOAD_DAYS - 1)
    start = dt.date(prev.year, 1, 1)
    cutoff = None if soil_backfill else win_start
    summary = dict(
        stn_id=stn_id, name=st.get("name_ko"), n_weather=0, scenarios=[], error="", obs_only=True, n_soil=0
    )
    weather, res = fetch_weather(
        key, stn_id, st, start, prev, http, clock, result.log, retry_s=OBS_ASOS_RETRY_S
    )
    for w in weather:
        if cutoff is not None and w["date"] < cutoff:
            continue
        result.weather_daily.append(
            _jsonable(
                dict(
                    stn_id=stn_id,
                    date=w["date"],
                    **{k: w[k] for k in WEATHER_COLS},
                    fetched_at=fetched_at,
                    calc_version=CALC_VERSION,
                )
            )
        )
    prior_missing = False
    if weather and d.soils:
        needs_prior = (not soil_backfill) and window_needs_prior(win_start, prev)
        soils_sorted = sorted(d.soils.values(), key=lambda x: (x.get("sort_order", 0), x["soil_code"]))
        for soil_row in soils_sorted:
            if soil_row.get("fc") is None or soil_row.get("wp") is None:
                continue
            fc, wp = float(soil_row["fc"]), float(soil_row["wp"])
            s_rows = None
            if needs_prior:
                pr = (soil_prior or {}).get((stn_id, soil_row["soil_code"]))
                if pr is not None:
                    try:
                        s_rows = soil_water_rows(weather, fc, wp, window_start=win_start, prior=pr)
                    except MissingPrior:
                        s_rows = None
                if s_rows is None:
                    prior_missing = True
            if s_rows is None:  # 시작점이 필요 없거나(3/1 시작·겨울·소급) 없어서 1/1부터 전체 재계산
                s_rows = [
                    r for r in soil_water_rows(weather, fc, wp) if cutoff is None or r["date"] >= cutoff
                ]
            for r in s_rows:
                result.soil_water_daily.append(
                    _jsonable(
                        dict(
                            stn_id=stn_id,
                            soil_code=soil_row["soil_code"],
                            date=r["date"],
                            **{k: r[k] for k in SOIL_WATER_COLS},
                        )
                    )
                )
                summary["n_soil"] += 1
    summary.update(
        n_weather=len(weather),
        asos_ok=res.get("status") == "ok",
        asos_last=str(weather[-1]["date"]) if weather else None,
        asos_status=res.get("status"),
    )
    return summary, prior_missing


def _obs_warnings(
    d: Dictionaries, result: SlotResult, skipped: dict[str, list[str]], prior_day: dt.date
) -> None:
    """관측만 하는 지점 단계의 경고를 종류별로 한 줄씩(지점이 많아도 줄 수가 늘지 않게)."""
    names = {k: str(st.get("name_ko") or "") for k, st in d.stations.items()}
    if skipped["no_input"]:
        result.warnings.append(
            f"관측 전용 {len(skipped['no_input'])}곳은 계산 입력(위경도·고도·풍속계 높이)이 비어 건너뜀 — "
            f"{named(skipped['no_input'], names)}: stations 표 확인 필요"
        )
    if skipped["cap"]:
        result.warnings.append(
            f"관측 전용 단계가 {OBS_STAGE_MAX_S // 60}분 상한을 넘어 {len(skipped['cap'])}곳을 건너뜀 — "
            f"{named(skipped['cap'], names)}: 다음 회차가 다시 받음"
        )
    failed = [s["stn_id"] for s in result.stations if s.get("obs_only") and not s.get("asos_ok", True)]
    if failed:
        result.warnings.append(
            f"관측 전용 ASOS 실패 {len(failed)}곳 — {named(failed, names)}: 회차 실패로 세지 않음"
            "(감시가 표 최신성으로 알림)"
        )
    if skipped["prior"]:
        result.warnings.append(
            f"관측 전용 {len(skipped['prior'])}곳: 창 시작 전날({prior_day})의 Dr 이 DB에 없어 "
            f"1/1부터 전체 재계산함(올리는 건 최근 {SOIL_UPLOAD_DAYS}일만) — "
            f"{named(skipped['prior'], names)}: 소급이 필요합니다"
        )


def run_slot(
    name: str,
    issue: Any,
    d: Dictionaries,
    key: str,
    http: kma.Http = kma.http_get,
    clock: Clock | None = None,
    stations: list[str] | None = None,
    wait: bool = True,
    soil_backfill: bool = False,
    obs_all: bool = False,
    soil_prior: Mapping[tuple[str, str], Mapping[str, Any]] | None = None,
    nonrep_scen: bool = False,
    progress: Callable[[str], None] | None = None,
    max_s: float | None = None,
) -> SlotResult:
    """한 회차 전체. nonrep_scen: 켜면(NONREP_SCENARIOS=true) 대표 밖 예보 지점에 시드된 계산 조건으로
    3일 전망·물수지를 만든다(꺼져 있으면 시드돼 있어도 무시, 결정 0030).
    stations: 돌릴 지점(없으면 수집 지점 has_forecast. 감시·slot_done 과 같은 기준).
    obs_all: 켜면(OBS_ALL_STATIONS=true) 운영 지점 중 예보 지점이 아닌 곳을 "관측만 하는 지점"으로 뒤에
    더하고,
    stations 에 적힌 그런 지점도 관측만 하는 규칙으로 돈다(결정 0026). 꺼져 있으면 예전과 똑같다.
    soil_prior: 관측만 하는 지점의 창 시작 전날 DB 줄 {(지점, 토성): {dr_mm, dp_mm, filled}} (평소 회차).
    progress: 주면 지점 하나를 끝낼 때마다 한 줄을 넘겨 준다(이슈 #156).
    회차가 max_s(없으면 SLOT_MAX_S)를 넘기면 남은 지점은 건너뛴다."""
    limit_s = SLOT_MAX_S if max_s is None else max_s
    clock = clock or Clock()
    t_slot = clock.now()
    issue = pd.Timestamp(issue)
    result = SlotResult(run_name=name, issue=issue)
    D = issue.normalize()
    prev = (D - pd.Timedelta(days=1)).date()
    fetched_at = _iso(clock.now())
    err_all = load_error_rows()
    obs_only = observation_only_stations(d) if obs_all else []
    obs_set = set(obs_only)
    ids = stations or (collect_stations(d) + obs_only)
    if not ids:
        result.problems.append("수집 지점이 0곳 — 지점 사전 has_forecast 확인")
    skipped: dict[str, list[str]] = dict(no_input=[], cap=[], prior=[])
    obs_t0 = None
    for n_done, stn_id in enumerate(ids, start=1):
        st = d.stations[stn_id]
        if (clock.now() - t_slot).total_seconds() > limit_s:  # 회차 전체 상한(#156)
            result.slot_skipped.append(stn_id)  # 남은 지점은 다음 회차로
            continue
        n_log = len(result.log.entries)
        t_stn = clock.now()
        if stn_id in obs_set:
            if not has_calc_inputs(st):
                skipped["no_input"].append(stn_id)
                continue
            obs_t0 = obs_t0 or clock.now()
            if (clock.now() - obs_t0).total_seconds() > OBS_STAGE_MAX_S:
                skipped["cap"].append(stn_id)
                continue
            t_obs = clock.now()
            summary, prior_missing = run_obs_station(
                stn_id, issue, d, key, http, clock, result, fetched_at, soil_backfill, soil_prior
            )
            result.obs_seconds += (clock.now() - t_obs).total_seconds()
            result.obs_n += 1
            if prior_missing:
                skipped["prior"].append(stn_id)
            result.stations.append(summary)
            _progress(progress, result, clock, t_slot, t_stn, n_log, n_done, len(ids), stn_id, st, "관측")
            continue
        t_fc = clock.now()
        use_scen = nonrep_scen or is_representative(st)
        scen = d.scenarios_for(stn_id, D.year) if use_scen else []
        collector, col = None, None
        if st.get("has_forecast"):
            _grid_warning(stn_id, st, result)
        if forecast_ready(st):
            started = _iso(clock.now())
            collector = ForecastCollector(
                key,
                st["grid_nx"],
                st["grid_ny"],
                http,
                clock,
                result.log,
                representative=is_representative(st),
                budget=result.retry_budget,
            )
            col = collector.collect_service(issue, wait=wait)
            col["started_at"] = started
            if col.get("retry_skipped"):  # 상한 때문에 재시도를 못 한 지점(요약에 번호를 남긴다)
                result.retry_budget.skipped.append(stn_id)
        starts = [dt.date.fromisoformat(str(s["season_start"])[:10]) for s in scen]
        if st.get("has_forecast") and d.soils:
            starts.append(_soil_season_start(prev, backfill=soil_backfill))
        start = min(starts, default=prev)
        weather, res = (
            fetch_weather(key, stn_id, st, start, prev, http, clock, result.log)
            if start <= prev
            else ([], {})
        )
        if collector is not None and collector.fatal:
            weather = []
        # 대표 밖 지점은 관측·예보·계산 조건 유무와 상관없이 weather_daily 도 최근 14일 창만 올린다
        # (결정 0026 12번, 0030에서 "계산 조건이 없는" 조건을 뺐다). 계산은 3/1부터 받은 기상값 전체로 하지만,
        # 매 회차 3/1~어제를 다시 올리면 소급해 둔 3월 초 줄을 덮어쓰고 쓰기량이 늘어난다(S4-b).
        # 소급(--soil-backfill)은 창이 없다.
        # 대표 10곳은 그대로(전망에 전체 시즌이 필요하다).
        window_only = not is_representative(st) and not soil_backfill
        upload_from = prev - dt.timedelta(days=SOIL_UPLOAD_DAYS - 1)
        for w in weather:
            if window_only and w["date"] < upload_from:
                continue
            result.weather_daily.append(
                _jsonable(
                    dict(
                        stn_id=stn_id,
                        date=w["date"],
                        **{k: w[k] for k in WEATHER_COLS},
                        fetched_at=fetched_at,
                        calc_version=CALC_VERSION,
                    )
                )
            )
        summary = run_station(
            name,
            issue,
            stn_id,
            d,
            weather,
            col,
            collector,
            err_all,
            result,
            soil_backfill=soil_backfill,
            use_scenarios=use_scen,
        )
        if collector is not None:
            result.raw_files.update(collector.raw_files())
        summary["asos_ok"] = res.get("status") == "ok" if res else True
        summary["asos_last"] = str(weather[-1]["date"]) if weather else None
        summary["asos_status"] = res.get("status") if res else "조회 안 함"
        result.stations.append(summary)
        result.fc_seconds += (clock.now() - t_fc).total_seconds()
        result.fc_n += 1
        _progress(progress, result, clock, t_slot, t_stn, n_log, n_done, len(ids), stn_id, st, "예보")
    if obs_set:
        _obs_warnings(d, result, skipped, prev - dt.timedelta(days=SOIL_UPLOAD_DAYS))
    if result.slot_skipped:
        names = {k: str(v.get("name_ko") or "") for k, v in d.stations.items()}
        # 알림 칸(brief)이 앞 5개 경고만 보여 주므로 맨 앞에 둔다
        result.warnings.insert(
            0,
            f"회차 시간 상한({int(limit_s // 60)}분)을 넘어 {len(result.slot_skipped)}곳을 건너뜀 — "
            f"{named(result.slot_skipped, names)}: 끝낸 지점만 DB에 씀, 다음 회차가 이어서 받음",
        )
    return result


def print_progress(line: str) -> None:
    """진행 로그를 표준출력으로 바로 내보낸다.
    워크플로가 표준오류(stderr)는 끝나야 보여 주므로 표준출력을 쓴다."""
    print(line, flush=True)


def _progress(
    emit: Callable[[str], None] | None,
    result: SlotResult,
    clock: Clock,
    t_slot: pd.Timestamp,
    t_stn: pd.Timestamp,
    n_log: int,
    n_done: int,
    n_all: int,
    stn_id: str,
    st: Mapping[str, Any],
    kind: str,
) -> None:
    """지점 하나를 끝낼 때의 한 줄(이슈 #156). 어느 요청이 느린지 알 수 있게
    이 지점의 요청 수·합계·가장 긴 시간을 적는다. 키·응답 원문은 쓰지 않는다."""
    if emit is None:
        return
    mine = result.log.entries[n_log:]
    fcst = sum(1 for e in mine if e["kind"] == "fcst")
    asos = sum(1 for e in mine if e["kind"] == "asos")
    times = [float(e["elapsed_s"]) for e in mine if e.get("elapsed_s") is not None]
    now = clock.now()
    this_s = _duration((now - t_stn).total_seconds())
    total_s = _duration((now - t_slot).total_seconds())
    emit(
        f"[진행] {n_done}/{n_all} {stn_id} {st.get('name_ko') or ''} {kind} · "
        f"이 지점 {this_s} · 누적 {total_s} · 요청 예보 {fcst}번·ASOS {asos}번 "
        f"(응답 합계 {sum(times):.0f}초, 가장 긴 {max(times, default=0):.0f}초)"
    )


# ── 파일로 남기기 ───────────────────────────────────────────────────────
def summary_text(r: SlotResult) -> str:
    lines = [f"# 물 수집 {r.run_name} {r.issue:%Y-%m-%d %H:%M} (계산 {CALC_VERSION})", ""]
    for s in r.stations:
        head = f"- {s['stn_id']} {s.get('name') or ''}: ASOS {s['asos_status']} (마지막 {s['asos_last']})"
        if "result" in s:
            head += f", 예보 {s['result']} (정시 {s['on_time']}, 시도 {s['attempts']})"
        if s.get("error"):
            head += f", 오류: {s['error']}"
        lines.append(head)
        if (
            not s.get("asos_ok", True) or s.get("result") == "실패"
        ):  # 실패한 조회의 응답을 한 줄씩 (원인 찾기용)
            for kind in ("asos", "fcst"):
                e = next(
                    (e for e in reversed(r.log.entries) if e["kind"] == kind and e["status"] != "ok"), None
                )
                if e is not None and (
                    kind == "asos" and e["target"].startswith(s["stn_id"]) or kind == "fcst"
                ):
                    lines.append(
                        f"  ! {kind} {e['target']} 시도 {e['attempt']}: {e['status']} "
                        f"HTTP {e['http']} 코드 {e['code']} {e['msg'] or ''} {e['note'] or ''}".rstrip()
                    )
        for c in s["scenarios"]:
            # 시설 재배는 Dr 이 없고 쓰는 물(마지막 날 ETc)만 있다
            water = f"쓰는 물 {c.get('etc_mm')} mm" if c.get("protected") else f"Dr {c.get('dr_mm')} mm"
            lines.append(
                f"  - {c['scenario_id']}: {c.get('last_date')} {water} {c.get('status')}"
                + (f", 전망 출발 {c['start_dr_mm']} mm, 관수 필요 예상 {c['need']}" if "need" in c else "")
                + f" (Kc 중기 {c['kc_mid']}, 후기 {c['kc_end']})"
            )
    if r.problems:
        lines += ["", "## 문제"] + [f"- {x}" for x in r.problems]
    if r.warnings:
        lines += ["", "## 경고"] + [f"- {x}" for x in r.warnings]
    lines += [
        "",
        timing_text(r),
        *([r.egress_line] if r.egress_line else []),
        f"DB 올리기: {'완료' if r.uploaded else '안 함'}",
        *(["계약 검사: 통과 (쓰지 않고 미리 검사함)"] if r.contract_checked and not r.problems else []),
        f"줄 수: forecast_runs {len(r.forecast_runs)}, weather_daily {len(r.weather_daily)}, "
        f"water_balance_daily {len(r.water_balance_daily)}, soil_water_daily {len(r.soil_water_daily)}, "
        f"water_outlook {len(r.water_outlook)}, water_outlook_summary {len(r.water_outlook_summary)}",
        growth_text(r),
    ]
    return "\n".join(lines) + "\n"


def _duration(seconds: float) -> str:
    s = int(round(seconds))
    return f"{s // 60}분 {s % 60}초"


def timing_text(r: SlotResult) -> str:
    """한 회차의 단계별 시간·지점 수·호출 수. 예보 지점을 20곳씩 켤 때 회차 시간·호출 수를 실측하는 근거다."""
    fcst = sum(1 for e in r.log.entries if e["kind"] == "fcst")
    asos = sum(1 for e in r.log.entries if e["kind"] == "asos")
    line = (
        f"단계: 예보 지점 {r.fc_n}곳 {_duration(r.fc_seconds)}"
        f" · 관측 지점 {r.obs_n}곳 {_duration(r.obs_seconds)}"
        f" · 시나리오 {r.calc_n}개 계산 {_duration(r.calc_seconds)}"
        f" · 예보 요청 {fcst}번(발표 단위, 쪽 수 제외) · ASOS {asos}번"
    )
    # 지연 재실행의 서비스 발표 재시도(이슈 #118). 쓰지 않은 회차는 문구가 하나도 안 붙는다
    b = r.retry_budget
    if b.retries:
        line += f" · 지연 재시도 {b.retries}번 (대기·요청 {b.spent_s:.0f}초)"
    if r.slot_skipped:
        line += f" · 상한으로 건너뜀 {len(r.slot_skipped)}곳"
    if b.skipped:
        line += (
            f"\n지연 재시도 상한({b.limit_s:.0f}초) 도달: "
            f"{len(b.skipped)}곳은 서비스 발표 재시도를 하지 못함 — " + ", ".join(b.skipped)
        )
    return line


def growth_text(r: SlotResult) -> str:
    """관측 물 상태 줄이 DB를 얼마나 늘리나(전부 새 줄일 때의 상한, 줄당 실측 크기 × 줄 수). 소급
    dry-run 보고용.
    이미 있는 줄은 덮어쓰므로 실제 증가는 이보다 작거나 같다."""
    if r.wb_backfill:  # 물수지 소급(결정 0030): water_balance_daily 줄만
        n_wb = len(r.water_balance_daily)
        mb = n_wb * ROW_BYTES["water_balance_daily"] / 1024 / 1024
        return f"예상 DB 증가(전부 새 줄일 때의 상한): {mb:.1f}MB (water_balance_daily {n_wb}줄)"
    n_soil, n_wx = len(r.soil_water_daily), len(r.weather_daily)
    mb = (n_soil * ROW_BYTES["soil_water_daily"] + n_wx * ROW_BYTES["weather_daily"]) / 1024 / 1024
    return (
        f"예상 DB 증가(전부 새 줄일 때의 상한): {mb:.1f}MB "
        f"(soil_water_daily {n_soil}줄, weather_daily {n_wx}줄)"
    )


# 작형 이름이 없을 때 대신 쓰는 작물 이름
CROP_KO = {"apple": "사과", "kimchi_cabbage": "배추", "grape": "포도"}


def brief_text(r: SlotResult) -> str:
    """짧은 요약: 지점마다 한 줄, 기본 조건(작물마다 기본 재배 방식)만. 실행 화면 알림(annotation)은
    약 4KB 에서 잘리므로, 지점이 10곳이어도 들어가게 한다. 전체는 summary.md 에 있다."""
    lines = [f"# 물 수집 {r.run_name} {r.issue:%Y-%m-%d %H:%M} (계산 {CALC_VERSION})"]
    if r.problems:
        lines += [f"! {x}"[:300] for x in r.problems[:5]]
    if r.warnings:
        lines += [f"? {x}"[:300] for x in r.warnings[:5]]
    obs = [s for s in r.stations if s.get("obs_only")]
    # 예보 지점이 97곳이 되면(S4) 대표 밖도 지점마다 한 줄은 알림 칸(약 4KB)에 안 들어간다 → 한 줄로 모으고
    # 정시 성공이 아닌 지점만 따로 적는다(결정 0030). 대표 10곳은 지점마다 한 줄 그대로.
    nonrep = [s for s in r.stations if not s.get("obs_only") and not s.get("representative", True)]
    for s in r.stations:
        if (
            s.get("obs_only") or s in nonrep
        ):  # 97곳이 되면 지점마다 한 줄은 알림 칸(약 4KB)에 안 들어간다 → 한 줄로 모음
            continue
        last = str(s.get("asos_last") or "")[5:] or "없음"
        parts = [s.get("result", "관측만"), f"ASOS ~{last}"]
        for c in s.get("scenarios", []):
            if not c.get("is_default"):
                continue
            # 작형 이름(crop_seasons.name_ko)으로 적는다: 포도 비가림·시설가온처럼
            # 한 작물의 작형이 둘 이상이어도 구별된다. 이름이 없으면 작물 이름(CROP_KO)
            crop = c.get("season_name") or CROP_KO.get(c.get("crop_id"), c.get("crop_id") or "")
            if c.get("status") == "etc_only" and c.get("etc_mm") is not None:
                p = f"{crop} 쓰는 물 {c['etc_mm']:.1f}mm"  # 시설 재배: 판정 없이 쓰는 물만
            else:
                p = f"{crop} {c.get('status', '?')}"
                if c.get("dr_mm") is not None and c.get("status") != "dormant":
                    p += f" {c['dr_mm']:.0f}mm"
            need = (c.get("need") or {}).get("center")
            if need is not None:
                p += f" 예상일 {need}"
            parts.append(p)
        head = f"- {s['stn_id']} {s.get('name') or ''}: " + " · ".join(parts)
        if s.get("error"):
            head += f" · 오류: {s['error']}"[:200]
        lines.append(head)
    if nonrep and r.wb_backfill:
        bad = sum(1 for s in nonrep if not s.get("asos_ok", True))
        lines.append(
            f"- 물수지 소급 {len(nonrep)}곳: ASOS 성공 {len(nonrep) - bad} · 실패 {bad} · "
            f"물수지 {len(r.water_balance_daily)}줄"
        )
    elif nonrep:
        not_ok = [s for s in nonrep if s.get("result") != "정시 성공"]
        lines.append(
            f"- 대표 밖 예보 지점 {len(nonrep)}곳: 정시 성공 {len(nonrep) - len(not_ok)}"
            f" · 그 밖 {len(not_ok)}"
        )
        for s in not_ok[:10]:
            head = f"  - {s['stn_id']} {s.get('name') or ''}: {s.get('result', '?')}"
            if s.get("error"):
                head += f" · 오류: {s['error']}"[:160]
            lines.append(head)
        if len(not_ok) > 10:
            lines.append(f"  - … 외 {len(not_ok) - 10}곳(전체는 실행 요약)")
    if obs:
        bad = sum(1 for s in obs if not s.get("asos_ok", True))
        lines.append(
            f"- 관측 전용 {len(obs)}곳: ASOS 성공 {len(obs) - bad} · 실패 {bad} · "
            f"토양 {sum(s.get('n_soil', 0) for s in obs)}줄"
        )
    lines.append(timing_text(r))
    if r.egress_line:
        lines.append(r.egress_line)
    lines.append(
        f"DB 올리기: {'완료' if r.uploaded else '안 함'} · 전망 {len(r.water_outlook)}줄 · "
        f"요약 {len(r.water_outlook_summary)}줄 · 물수지 {len(r.water_balance_daily)}줄"
    )
    return "\n".join(lines) + "\n"


def write_outputs(r: SlotResult, out_dir: Path) -> Path:
    d = out_dir / f"{r.issue:%Y%m%d_%H%M}"
    d.mkdir(parents=True, exist_ok=True)
    for t in (
        "forecast_runs",
        "weather_daily",
        "water_balance_daily",
        "soil_water_daily",
        "water_outlook",
        "water_outlook_summary",
    ):
        (d / f"{t}.json").write_text(
            json.dumps(getattr(r, t), ensure_ascii=False, indent=1), encoding="utf-8"
        )
    (d / "collect_log.jsonl").write_text(
        "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in r.log.entries), encoding="utf-8"
    )
    (d / "summary.md").write_text(summary_text(r), encoding="utf-8")
    (d / "brief.md").write_text(brief_text(r), encoding="utf-8")
    raw = d / "raw"
    raw.mkdir(exist_ok=True)
    for name, body in r.log.raw:
        with gzip.open(raw / f"{name}.json.gz", "wb") as f:
            f.write(body if isinstance(body, bytes | bytearray) else str(body).encode("utf-8"))
    return d


# ── DB에 올리기 (물3) ───────────────────────────────────────────────────
RUN_KEY = ("run_at", "stn_id", "collector")  # water_outlook 줄에 run_id 대신 붙여 둔 회차 열쇠


def check_contract(
    r: SlotResult, taw_by_scenario: dict[str, float], rs_source_column: bool = True
) -> list[str]:
    """여섯 표를 계약 v1.5로 검사. 어긋난 곳 설명 목록.
    rs_source_column: DB에 weather_daily.rs_source 칸이 있나. 없으면 그 칸은 검사에서 뺀다(올리기 전에
    빼므로)."""
    return (
        check_rows("forecast_runs", r.forecast_runs)
        + check_rows("weather_daily", r.weather_daily, ignore=() if rs_source_column else ("rs_source",))
        + check_rows("water_balance_daily", r.water_balance_daily, taw_by_scenario)
        + check_rows("soil_water_daily", r.soil_water_daily)
        + check_rows("water_outlook", r.water_outlook, taw_by_scenario, ignore=("run_id",), extra=RUN_KEY)
        + check_rows(
            "water_outlook_summary",
            r.water_outlook_summary,
            taw_by_scenario,
            ignore=("run_id",),
            extra=RUN_KEY,
        )
    )


def _run_key(row: dict) -> tuple:
    return (pd.Timestamp(row["run_at"]), str(row["stn_id"]), row["collector"])


def precheck_contract(
    r: SlotResult, taw_by_scenario: dict[str, float], rs_source_column: bool = True
) -> SlotResult:
    """시험 실행(DB에 쓰지 않음)에서 쓰기 직전과 같은 계약 검사를 미리 돌린다(결정 0028).
    어긋나면 `r.problems`에 남겨 요약의 "## 문제"와 실패 종료로 알린다. 아무것도 쓰지 않는다.
    rs_source_column=True(칸 있음)로 검사하므로 DB에 칸이 없을 때 쓰기가 그 칸만 빼는 것은 보지 않는다."""
    r.problems += check_contract(r, taw_by_scenario, rs_source_column)
    r.contract_checked = True
    return r


def publish(
    r: SlotResult,
    writer: Any,
    taw_by_scenario: dict[str, float],
    rs_source_column: bool = True,
    rs_source_note: str = "",
) -> SlotResult:
    """계약 검사 → 원자료(Storage) → weather_daily → water_balance_daily → soil_water_daily
    → forecast_runs → water_outlook(·요약).
    rs_source_column=False(DB에 칸이 없거나 있는지 모름)이면 weather_daily 에서 그 칸만 빼고 올리고
    경고를 남긴다
    (칸이 없는 채로 올리면 PostgREST 가 알 수 없는 칸이라며 거절해 weather_daily 쓰기 전체가 실패한다).
    계약 검사에 걸리면 계산 결과는 올리지 않고, 회차 기록만 '실패'와 이유를 담아 올린다.
    원자료 올리기가 실패하면 기록에 남기고 raw_path를 비운 채 계속한다(계산 결과가 더 중요)."""
    problems = check_contract(r, taw_by_scenario, rs_source_column)
    if problems:
        r.problems += problems
        reason = ("계약 검사: " + problems[0])[:500]
        runs = [dict(x, result="실패", on_time=False, error=reason) for x in r.forecast_runs]
        if runs and not check_rows("forecast_runs", runs):
            writer.upsert("forecast_runs", runs, SPECS["forecast_runs"].key)
        return r
    for path, data in sorted(r.raw_files.items()):
        try:
            writer.upload("raw", path, data)
        except RuntimeError as e:
            r.problems.append(str(e)[:300])
            for x in r.forecast_runs:
                if x["raw_path"] == path:
                    x["raw_path"] = None
    weather = r.weather_daily
    if not rs_source_column:
        weather = [{k: v for k, v in w.items() if k != "rs_source"} for w in r.weather_daily]
        r.warnings.append(
            rs_source_note or "weather_daily.rs_source 칸을 빼고 올림 (DB에 칸이 없다고 알려 줌)"
        )
    writer.upsert("weather_daily", weather, SPECS["weather_daily"].key)
    writer.upsert("water_balance_daily", r.water_balance_daily, SPECS["water_balance_daily"].key)
    if r.soil_water_daily:
        writer.upsert("soil_water_daily", r.soil_water_daily, SPECS["soil_water_daily"].key)
    saved = writer.upsert("forecast_runs", r.forecast_runs, SPECS["forecast_runs"].key, returning=True)
    run_id = {_run_key(x): x["run_id"] for x in saved}
    for table in ("water_outlook", "water_outlook_summary"):
        rows = []
        for o in getattr(r, table):
            k = _run_key(o)
            if k not in run_id:
                raise RuntimeError(f"{table} 의 회차 {k} 가 forecast_runs 에 없습니다")
            rows.append({"run_id": run_id[k], **{c: v for c, v in o.items() if c not in RUN_KEY}})
        writer.upsert(table, rows, SPECS[table].key)
    r.uploaded = True
    return r


def taw_map(d: Dictionaries) -> dict[str, float]:
    return {s["scenario_id"]: float(s["taw_mm"]) for s in d.scenarios}


def slot_done(base: str, key: str, d: Dictionaries, issue: Any, http=rest_get) -> bool:
    """이 회차가 이미 '정시 성공'으로 끝났나 (예보 지점 모두).
    예약을 여러 번 걸어 둔 실행이 같은 일을 다시 하지 않게 한다.
    정시 성공이 아니면(지연·백업·실패) 다시 돈다 — 늦게라도 서비스 발표를 받으면 결과가 나아진다.
    **관측만 하는 지점(OBS_ALL_STATIONS)은 보지 않는다**(사용자 확정 2026-11-08, 결정 0026): 그 지점의 ASOS가
    계속 안 돼도 회차를 되풀이하지 않고, 감시의 "N일째" 경고(`obs`)로만 알린다."""
    return bool(forecast_stations(d)) and not pending_forecast_stations(base, key, d, issue, http)


def forecast_stations(d: Dictionaries) -> list[str]:
    """회차 완료를 기다리는 예보 지점: has_forecast 이면서 예보를 할 수 있는(DB 격자 있음) 곳.
    격자가 비어 있는 지점은 예보를 건너뛰므로 그 지점 때문에
    같은 회차가 반복되면 안 된다(#28 문제 ④, 결정 0025)."""
    return [s for s in collect_stations(d) if forecast_ready(d.stations[s])]


# 다시 돌 때의 순서(작은 것 먼저). 이 회차 기록이 없는 지점이 0
RERUN_ORDER = {"실패": 1, "백업: 직전 발표": 2, "백업: S3": 2, "지연 수집": 3}


def pending_forecast_stations(base: str, key: str, d: Dictionaries, issue: Any, http=rest_get) -> list[str]:
    """이 회차에서 아직 '정시 성공'이 아닌 예보 지점(실패·지연·백업·기록 없음). 재실행은 이 지점만 다시 돈다
    (사용자 확정 2026-11-09, 결정 0029 ③): 지점 하나가 실패해도 예보 지점 전부를 다시 돌지 않는다.
    순서는 급한 것부터(RERUN_ORDER): 이미 「지연 수집」으로 받은 지점이 앞을 막으면 느린 날 상한에 걸려
    뒤쪽 지점은 한 번도 차례가 오지 않는다(이슈 #159, 결정 0047)."""
    stations = forecast_stations(d)
    if not stations:
        return []
    run_at = urllib.parse.quote(_iso(issue), safe="")
    rows = read_table(
        base, key, "forecast_runs", http, f"select=stn_id,result&run_at=eq.{run_at}&collector=eq.{COLLECTOR}"
    )
    result = {str(r["stn_id"]): r["result"] for r in rows}
    pending = [s for s in stations if result.get(s) != "정시 성공"]
    return sorted(pending, key=lambda s: RERUN_ORDER.get(result.get(s), 0))  # 같은 순위는 원래 순서 그대로


def slot_limit_s(out_dir: Path, issue: Any, clock: Clock) -> float:
    """이번 실행이 새 지점을 시작할 수 있는 시간(초). 첫 실행이면 시작 시각을 결과 폴더에 남기고 SLOT_MAX_S.
    같은 작업의 다시 실행이면 첫 실행 시작부터 JOB_MAX_S 까지 남은 시간(0 이하면 남은 시간이 없음).
    기록이 다른 회차 것이거나 JOB_LIMIT_S 보다 오래됐으면 첫 실행으로 본다."""
    path, now, slot = out_dir / START_FILE, clock.now(), _iso(issue)
    if path.exists():
        rec = json.loads(path.read_text(encoding="utf-8"))
        elapsed = (now - pd.Timestamp(rec["started"])).total_seconds()
        if rec["slot"] == slot and 0 <= elapsed <= JOB_LIMIT_S:
            return min(SLOT_MAX_S, JOB_MAX_S - elapsed)
    out_dir.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"slot": slot, "started": f"{now:%Y-%m-%d %H:%M:%S}"}), encoding="utf-8")
    return SLOT_MAX_S


def _env(name: str) -> str:
    v = os.environ.get(name, "").strip()
    if not v:
        raise SystemExit(f"환경변수 {name}가 없습니다 (GitHub Secrets 또는 .env)")
    return v


def _write_or_check(r: SlotResult, d: Dictionaries, base: str, svc: str, write: bool) -> None:
    """쓰는 실행은 계약 검사 뒤 DB에 쓰고(publish), 쓰지 않는 실행은 같은 검사만 미리 돌린다(결정 0028)."""
    if write:
        from croplib_dp.io.supabase_write import SupabaseWriter

        rs_ok, rs_note = rs_source_state(base, svc)
        publish(
            r,
            SupabaseWriter(base, svc),
            taw_map(d),
            rs_source_column=rs_ok,
            rs_source_note=rs_note,
        )
    else:
        precheck_contract(r, taw_map(d))


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="물 수집기 한 회차 (결과는 파일로, DB 쓰기는 물3)")
    p.add_argument("--slot", help="발표시각 '2026-10-24 02' (없으면 지금 회차)")
    p.add_argument("--out", default="out", help="결과 폴더")
    p.add_argument("--stations", help="지점 번호 쉼표 목록 (없으면 수집 지점 has_forecast)")
    p.add_argument("--no-wait", action="store_true", help="재시도 없이 지금 한 번만 받기 (시험 실행)")
    p.add_argument("--write", action="store_true", help="계약 검사를 통과하면 Supabase에 쓰기")
    p.add_argument(
        "--soil-backfill",
        action="store_true",
        help="작물 공통 토양 물 상태(soil_water_daily)를 그해 3/1부터 전체 올리기",
    )
    p.add_argument(
        "--skip-if-done", action="store_true", help="이 회차가 이미 '정시 성공'이면 아무것도 하지 않고 끝내기"
    )
    p.add_argument(
        "--event",
        help="워크플로 실행 방식(github.event_name). 주면 --stations·--soil-backfill·--write·"
        "--skip-if-done 대신 아래 --input-* 값을 dispatch_options 로 판단한다(schedule 이면 입력은 무시)",
    )
    p.add_argument(
        "--input-stations", default="", help="(--event 와 함께) 수동 실행 입력: 지점 번호 쉼표 목록"
    )
    p.add_argument("--input-backfill", default="", help="(--event 와 함께) 수동 실행 입력: 소급(true)")
    p.add_argument(
        "--input-dry-run", default="", help="(--event 와 함께) 수동 실행 입력: 시험 실행(true면 DB 안 씀)"
    )
    p.add_argument(
        "--wb-backfill",
        action="store_true",
        help="대표 밖 지점 water_balance_daily 소급(예보 없이 ASOS만, 20곳까지, --stations 필수)",
    )
    p.add_argument(
        "--input-wb-backfill", default="", help="(--event 와 함께) 수동 실행 입력: 물수지 소급(true)"
    )
    p.add_argument(
        "--input-nonrep-scenarios",
        default="",
        help="(--event 와 함께) 수동 실행 입력: 시험 실행에서만, 변수 없이 대표 밖 전망을 계산해 본다",
    )
    a = p.parse_args(argv)
    if a.event is not None:
        o = dispatch_options(
            a.event,
            a.input_stations,
            a.input_backfill,
            a.input_dry_run,
            a.input_wb_backfill,
            a.input_nonrep_scenarios,
        )
        stations, soil_backfill, write, skip_if_done = o.stations, o.soil_backfill, o.write, o.skip_if_done
        wb_backfill, nonrep_dry = o.wb_backfill, o.nonrep_dry
    else:
        stations = [s.strip() for s in a.stations.split(",")] if a.stations else None
        soil_backfill, write, skip_if_done = a.soil_backfill, a.write, a.skip_if_done
        wb_backfill, nonrep_dry = a.wb_backfill, False
    nonrep_on = nonrep_scenarios_enabled() or nonrep_dry
    clock = Clock()
    name, issue = parse_slot(a.slot) if a.slot else current_slot(clock.now())
    base, svc = _env("SUPABASE_URL"), _env("SUPABASE_SERVICE_ROLE_KEY")
    d = load_dictionaries(base, svc)
    if wb_backfill:  # 물수지 소급: 예보·전망 없이 ASOS만(결정 0030). 쓰려면 스위치가 켜져 있어야 한다
        check_wb_backfill_scope(d, stations, issue.year)
        if write and not nonrep_scenarios_enabled():
            raise SystemExit(
                f"물수지 소급을 DB에 쓰려면 Actions 변수 {NONREP_SWITCH}=true 가 켜져 있어야 합니다 "
                "(먼저 dry_run 으로 줄 수·예상 증가를 보세요)"
            )
        r = run_wb_backfill(name, issue, d, _env("DATA_GO_KR"), stations, clock=clock)
        if write and r.problems:
            r.warnings.append("문제가 있어 DB에 쓰지 않음 — 위 문제를 해결한 뒤 같은 입력으로 다시 실행")
        else:
            _write_or_check(r, d, base, svc, write)
        r.egress_line = egress.summary_line()
        out = write_outputs(r, Path(a.out))
        print(summary_text(r))
        print(f"결과 폴더: {out}")
        return 1 if r.failed else 0
    obs_all = obs_all_enabled()
    check_backfill_scope(d, stations, soil_backfill, obs_all)
    if skip_if_done:
        if slot_done(base, svc, d, issue):
            print(f"{name} {issue:%Y-%m-%d %H:%M} 회차는 이미 정시 성공으로 끝났습니다. 다시 하지 않습니다.")
            return 0
        # 일부만 정시 성공이면 나머지 지점만 다시 돈다(결정 0029 ③). 아무것도 못 했으면 지금처럼 전부 돈다.
        ready = forecast_stations(d)
        pending = pending_forecast_stations(base, svc, d, issue) if ready else []
        if stations is None and pending and len(pending) < len(ready):
            shown = ", ".join(pending[:10]) + (" …" if len(pending) > 10 else "")
            print(
                f"{name} {issue:%Y-%m-%d %H:%M} 회차: 정시 성공이 아닌 예보 지점만 다시 돕니다 — "
                f"다시 도는 지점 {len(pending)}곳({shown}), "
                f"이미 정시 성공한 {len(ready) - len(pending)}곳은 건너뜀"
            )
            stations = pending + (observation_only_stations(d) if obs_all else [])
        elif stations is None and pending and pending != ready:  # 전부 미완료여도 못 받은 지점부터
            print(
                f"{name} {issue:%Y-%m-%d %H:%M} 회차: 아직 받지 못한 지점부터 다시 돕니다 — "
                f"{', '.join(pending[:10])}{' …' if len(pending) > 10 else ''}"
            )
            stations = pending + (observation_only_stations(d) if obs_all else [])
    # 워크플로 실행(--event)만: 같은 작업의 다시 실행이 작업 제한을 넘기지 않게 한다
    max_s = SLOT_MAX_S if a.event is None else slot_limit_s(Path(a.out), issue, clock)
    if max_s <= 0:
        print(
            f"{name} {issue:%Y-%m-%d %H:%M} 회차: 작업 제한까지 남은 시간이 없어 다시 돌지 않습니다. "
            "못 받은 지점은 다음 실행이 이어서 받습니다."
        )
        return 1
    soil_prior = None
    if (
        obs_all and not soil_backfill
    ):  # 평소 회차: 관측만 하는 지점의 창 시작 전날 Dr 을 DB 줄에서 한 번에 읽는다
        ids = stations or (collect_stations(d) + observation_only_stations(d))
        only = set(observation_only_stations(d))
        obs_ids = [s for s in ids if s in only and has_calc_inputs(d.stations[s])]
        prev = (issue.normalize() - pd.Timedelta(days=1)).date()
        win_start = prev - dt.timedelta(days=SOIL_UPLOAD_DAYS - 1)
        if obs_ids and d.soils and window_needs_prior(win_start, prev):
            soil_prior = load_soil_prior(base, svc, obs_ids, win_start - dt.timedelta(days=1))
    r = run_slot(
        name,
        issue,
        d,
        _env("DATA_GO_KR"),
        clock=clock,
        stations=stations,
        wait=not a.no_wait,
        soil_backfill=soil_backfill,
        obs_all=obs_all,
        soil_prior=soil_prior,
        nonrep_scen=nonrep_on,
        progress=print_progress,
        max_s=max_s,
    )
    _write_or_check(r, d, base, svc, write)
    r.egress_line = egress.summary_line()  # 올리기 응답까지 센 뒤(결정 0031)
    out = write_outputs(r, Path(a.out))
    print(summary_text(r))
    print(f"결과 폴더: {out}")
    return 1 if r.failed else 0


if __name__ == "__main__":
    sys.exit(main())
