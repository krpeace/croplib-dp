# 구조

## 층
```
수집(collectors) → 계산(core) → 쓰기(io) → [DB: Supabase] → CropMon 화면
```
- `core/`는 바깥을 모르는 순수 함수라서 테스트가 쉽다.
- `io/`는 API 조회와 DB 쓰기를 맡고, 쓰기 전에 계약 검사를 한다.
- `collectors/`는 둘을 이어 주는 출처별 진입점이다.

## core 모듈
| 모듈 | 하는 일 | 원본 (cropwater) |
|---|---|---|
| `core/fao56.py` | FAO-56 식: ETo(식6), 풍속 환산, 일사, Kc 곡선·기후보정, 하루 물수지(식84~88), 결측일 | `fao56_core.py` |
| `core/daily_weather.py` | ASOS 하루 값 → 일 기상값·ETo, 빠진 날 채우기 (`weather_daily` 한 줄) | `cropwater_multi.compute_station` |
| `core/water_balance.py` | 관측 물수지와 상태 판정, 계약 상태 코드, 빠진 날은 아침 D+0 예보로 채움 (`water_balance_daily` 한 줄). 시설 재배(`protected=True`)는 비를 넣지 않고 Dr 없이 `etc_only`/`dormant`와 ETc만(결정 0039) | `fcst_wb.observed_wb`, `soil_status` |
| `core/soil_water.py` | 작물 공통(흙만 본 물 상태, 계약 v1.5): 고정 조건(Zr 0.5 m, Kc 1.0, p 0.40), 해마다 3/1 Dr = 0 재시작(12~2월 `winter`), 남은 물 비율(`aw_pct`), 상태 코드 6종(`winter`·`pool`·`ample`·`fair`·`dry`·`very_dry`), `days_to_dry` (`soil_water_daily` 한 줄) | `cropwater_multi` + 결정 0014 |
| `core/kc.py` | Kc 기후보정: 생육 중기·후기 평균 풍속·최저습도 (10일 미만이면 기본값) | `cropwater_station` Kc 자동집계 |
| `core/forecast_daily.py` | 단기예보 항목 → 대상일별 하루 입력, 받은 발표 확인, 직전 발표로 대신하기 | `fcst_archive`, `kma_fcst.check_issue` |
| `core/solar.py` | 예보로 일사량 추정 (S1·S3·S4) | `rs_model` |
| `core/forecast_eto.py` | 예보 ETo·ETc (S4 고정 계수, 안 되면 S3) | `cropwater_fcst.forecast_table` |
| `core/farm_water.py` | 농장 한 곳의 물수지 · 3일 전망(순수 함수): 작기 고르기(`farm_seasons` 날짜), 관수 기록 mm, 시설의 첫 기록 날 · `etc_only`, 공개 전망 줄에서 예보표 되살리기(`rebuild_ft`), 농장 전망(`farm_outlook`, 오늘 기록 반영), 줄 정리 대상(`stale_dates`) (결정 0040), 회원 설정: 관수 방식 효율(`irrigation_efficiency`) · 단계 일수 덮어쓰기(`with_stage_days`) · 작기 끝(`season_last_day`) (결정 0043), 물 계수 곡선 값(`kc_curve` · `empty_curve`: 꼭짓점 · 확정 · 단계 경계) (결정 0044) | 공개 계산 함수를 그대로 부름 |
| `core/outlook.py` | 시설 재배 전망 `service_outlook_etc_only`(Dr 없이 ETc · 3일 합만, 결정 0039), 3일 전망: 오차표, 세 경로(중심·빠르면·늦으면), 아침·저녁 출발, 관측 지연 (`water_outlook` 한 줄), 요약: 관수 필요 예상일(주 지표 3일)·권장 관수량·3일 합 (`water_outlook_summary` 한 줄) | `fcst_wb.service_outlook`, 서비스 엑셀 "관수 전망" |
| `core/heat_sun.py` | 적산온도(GDD, maxmin)·도달일, 같은 날 평균 평년, 누적 시작(기본 1/1)~12/31 한 해 표(`year_table(start=)`, 결측은 평년으로 채움), 평년보다 며칠 빠른가 (적산 계열 새 표 `heat_series_daily`·`sun_series_daily`, 옛 표 쓰기는 결정 0041로 멈춤), 적산 계열 묶기(`group_heat_series`·`group_sun_series`, 기준온도는 Decimal로 비교, 결정 0038), 기온 없는 빈 줄 판정(`is_blank_row`)·건너뛰기 판정(`required_dates`·`pending_stations`, 결정 0033) | cropweather `temp_core.calc_gdd`·`gdd_reaching_dates` |
| `core/grid.py` | 예보 격자(순수 함수): 위경도 → 기상청 단기예보 격자(Lambert 정각원추, `kma_lcc_5km_v1`), 반올림 경계 근접 판정, 지점 격자 점검(`ok`·`differs`·`missing`·`unchecked`), `forecast_ready`(has_forecast + DB 격자 있음, DB 값이 기준), 운영 지점 격자 표·겹침 (결정 0025) |
| `core/retention.py` | 전망 표 월 보관·원문 보관 기간 규칙(순수 함수): 14일 기준(한국 날짜)·월·보관 파일 경로·열·합치기·결정적 csv.gz, 대표 밖 원문 90일 판정(`fcst-ext/`만), gzip·xz 원문 읽기, xz 절감 추정 (결정 0022) | 새로 만듦 |
| `core/coast.py` | 해안선까지 거리(km)·섬 판정·해상도 보정(땅 밖 3 km 이내는 거리 0, 표시). 육지 = 가장 큰 땅 다각형 (결정 0021) | 새로 만듦 (Natural Earth 10m 자료를 읽는 것은 `io/coast_data.py`) |
| `core/radiation_report.py` | 일사 점검 결과 + 해안선 거리 → 실태표 csv·보고서 md·관계 그림 svg(문자열 생성) (결정 0021) | 새로 만듦 |
| `core/radiation_audit.py` | 일사 점검 계산(순수 함수): 분류·실측 kRs(전체·계절별)·ETo 오차(관측 일사 대비 기온차식 kRs 0.16·0.19)·의심 일조·해안 경계 후보 비교 (결정 0021) | 새로 만듦 (cropwater 원본 없음) |
| `core/krei.py` | KREI 농업관측 XML 파싱(`reportItem`·`montlyReport`·`newsReport`), 품목 동기화(`is_listed`), `pdf_link` 파일번호 추출, 이번 달+다음 달·기간 계산, 재수집 판정(`mod_date`), 1쪽 통권·발행일 추출, 글자 좌표(`pages.json.gz`) 반올림·압축 (`krei.item`·`krei.report`, 결정 0019) | 신규 |
| `core/krei_parse.py` | KREI 농업관측 2단계 표·헤드라인 파서(순수 함수): 글자 좌표 단어 재구성, 중점 기반 열 격자 분할, 생산/출하/가격/생육 4대 표 정형화 (결정 0023) | 신규 |
| `core/krei_check.py` | KREI 농업관측 통계 정합성 검사(순수 함수): 구간 연산 기반 YoY% 증감률 재계산, 면적×단수≈생산량 1% 오차 검증, 생육분포 합 100±0.3% 검증 (결정 0023) | 신규 |

`io/coefficients.py`는 패키지 안 `data/`의 춘천 계수 파일(S3·S4 일사 계수, 예보 ETo 오차표)을 읽는다.

### 한 회차 계산 순서 (물1-3에서 수집기가 이 순서로 부른다)
1. ASOS 일자료 → `daily_weather` → 지점 일 기상값
2. 작물·재배 방식마다 `stage_climate` + `adjust_crop` → 기후보정 Kc
3. 단기예보(서비스 발표 + 앞선 24시간 발표) → `ForecastArchive` → `service_table` → `forecast_table`
4. `observed_water_balance(forecast_fill=fill_from_forecast(...), end=발표일 전날)` → 관측 물수지
5. `service_outlook` → `outlook_rows` → 3일 전망
6. (예보 지점) 토성 12종마다 `soil_water_rows` → 작물 공통 흙 물 상태 (`soil_water_daily`)
7. (관측만 하는 지점, `OBS_ALL_STATIONS=true`일 때) 1~2번은 ASOS 1/1~어제 한 번, 6번은 창 시작 전날 DB 줄에서 이어 계산(`soil_water_rows(window_start, prior)`). 3·4·5번(예보·작물별 물수지·전망)은 하지 않는다 (결정 0026)

계산 결과에는 `core.CALC_VERSION`(패키지 버전)을 붙인다. 수집기(물1-3)는 다음 PR에서 더한다.

## cropwater에서 가져올 때 달라지는 것
cropwater 운영 수집기(`cropwater_ops.py`)는 현장 PC의 파일(엑셀·CSV·폴더)에 상태를 둔다. 서버(GitHub Actions)는 매번 빈 컴퓨터에서 시작하므로 상태를 DB로 옮겨야 한다.

| cropwater (현장 PC) | croplib-dp (서버) |
|---|---|
| 01-Cycle 관측 엑셀(`obs`)에서 관측 ETo·Kc 읽기 | DB `weather_daily`에서 읽기 |
| `slot_log.csv` 슬롯 기록 | DB `forecast_runs` |
| `data/ops/` 원자료 보관 | Supabase Storage 압축 파일 |
| 서비스 엑셀 파일 생성 | 일 단위 결과를 DB에 쓰기 (엑셀은 11월 중 추가) |
| 작업 스케줄러 02:10·17:10 | GitHub Actions 02:20·17:20, 실패 시 1회 재시도 |

계산 코드(`fao56_core`, `rs_model`, `fcst_wb` 등)는 core로, API 조회(`kma_fcst`, `kma_grid`)는 io로 나눠 옮긴다. 현장 PC 수집기는 H3 시험이 끝날 때(11/20)까지 그대로 두고, 이후 두 결과를 비교해 서버로 일원화한다.

## 수집기 (물1-3)
| 모듈 | 하는 일 |
|---|---|
| `io/kma.py` | 단기예보·ASOS 조회: 키 인코딩, 여러 쪽 이어 받기, 응답 해석(JSON·XML 오류), 결과 구분(ok·nodata·retry·fatal), 기록에서 키 감추기 |
| `io/dictionaries.py` | Supabase에서 사전 자료 6개 표 읽기, 계산 입력(StationMeta·CropParams·Soil)으로 바꾸기 |
| `io/asos_cache.py` | 지난 해 ASOS 일자료 파일 캐시(`<폴더>/asos/<지점>/<해>.json`). 계산에 쓰는 5칸만 저장, 12/31까지 다 받은 해(또는 관측 없는 해)만 남김. 깨진 파일은 없는 것으로 보고, 쓰기 실패는 넘어감 (결정 0017) |
| `collectors/water.py` | 한 회차: 서비스 발표 재시도(발표 + 10분부터 0~80분, 마감 + 90분) → 앞선 24시간 발표 → 지점마다 ASOS(작기 시작 또는 3/1 ~ 어제) → 계산 → DB 표 모양의 줄. `--stations`가 없으면 **수집 지점(`has_forecast`)만** 돈다(결정 0017). Actions 변수 `OBS_ALL_STATIONS=true`면 운영 지점 중 예보 지점이 아닌 곳을 **관측만 하는 지점**으로 뒤에 더한다: 작물 공통 12토성만, `forecast_runs`·사과·배추·전망 없음, 평소 회차는 최근 14일 줄만 올림, ASOS 실패는 경고(결정 0026) 마감 뒤에 도는 지연 재실행은 서비스 발표 첫 시도가 일시 오류면 30초·90초 뒤 두 번 더 받고, 회차 전체 재시도 시간에 300초 상한을 둔다(요약 `단계:` 줄에 재시도 수·시간, 상한에 걸린 지점; 정시 회차·기존 재시도는 그대로, 결정 0036, #118). 조건마다 `crop_seasons.is_protected`를 읽어 시설 재배는 `etc_only`(쓰는 물) 갈래로 계산하고, 못 읽으면 그 조건은 계산하지 않고 문제로 남김. 알림은 작형 이름(`crop_seasons.name_ko`)으로 적음 (결정 0039). 한 회차는 `SLOT_MAX_S`(90분)를 넘기면 남은 지점을 건너뛰고(경고 맨 앞·`단계:` 줄에 남김, 회차 실패 아님) 끝낸 지점만 쓰며, 건너뛴 지점은 다음 회차가 이어서 함. 지점 하나를 끝낼 때마다 `[진행]` 한 줄을 표준출력에 바로 냄 (결정 0046, #156) |

- **끝난 작기의 지난 물수지 줄은 다시 쓰지 않는다**(결정 0042, #139): `scenarios.season_end`가 14일 창 시작일(어제 − 13일)보다 앞인 조건은 대표 · 대표 밖, `--soil-backfill` · `--wb-backfill`과 상관없이 `water_balance_daily`를 14일 창만 올린다(창은 모두 작기 끝 뒤). 그 창에서 `dormant`가 아닌 줄은 올리지 않고 경고(지점 · 조건 · 줄 수, 회차는 실패 아님). 작기 끝이 창 안 · 앞으로 · 빈 조건은 전과 같다. 계산(작기 시작부터 전체)과 3일 전망은 그대로. 고르는 규칙은 `core/wb_upload.py`.
- 회차 결과(`forecast_runs.result`): 정시 성공 / 백업: S3 / 백업: 직전 발표 / 지연 수집 / 실패. 예보 지점(`has_forecast`)만 회차 기록과 작물 공통(`soil_water_daily`, 12토성)을 남긴다. 기본 대상이 `has_forecast` 지점뿐이라 예보 없는 지점은 `--stations`로 따로 지정했을 때만 돌고, 그때는 관측 물수지만 계산하며 ASOS 결과는 수집 기록(`collect_log.jsonl`)과 요약에 남긴다. 수집 지점이 0곳이면 회차를 실패로 남긴다.
- **관측만 하는 지점**(결정 0026, 기본 꺼짐): 운영 지점 중 `has_forecast`가 아닌 곳. 대표 지점이 끝난 뒤 돈다. ASOS는 1/1~어제 한 번(재시도 30초·90초 2번, 단계 20분 상한, 실패는 회차 실패가 아니라 경고), 토성 12종 `soil_water_daily`와 `weather_daily`만 만든다. 평소 회차는 최근 14일만 올리고 창 시작 전날 Dr·DP·`filled`를 `soil_water_daily`에서 읽어(`load_soil_prior`) 이어 계산한다(없으면 1/1부터 전체 재계산 + 경고, 올리는 건 창만). 소급(`--soil-backfill`)은 한 번에 20곳까지. `slot_done`은 예보 지점만 보고 이 지점들은 기다리지 않는다(비면 감시 `obs` 경고 `N일째`로만 알림). `weather_daily.rs_source` 칸이 DB에 없으면 그 칸만 빼고 올린다(경고).
- 서버는 받은 예보를 쌓아 두지 않는다. 그래서 하루 넘게 지난 관측 결측일은 예보로 채우지 못하고 앞 7일 평균이 된다(연속 7일까지만, 8일째부터 ETo를 비운다). 물3에서 예보 원자료를 Storage에 쌓으면 현장 PC처럼 채운다.
- 일사(Rs)는 `core/radiation.py` 규칙으로 고른다(결정 0020): 0.01×Ra보다 작은 값(0.0 등)은 무효, 한 달(자료 10일 이상) 무효가 90% 이상이면 그 달 전체 무효 → 유효한 관측 일사 → 일조시간(식35) → 기온차(식50, `StationMeta.krs` 기본 0.16) → 비움. 어느 방식을 썼는지는 계산 결과의 `rs_source`에 있다(DB 칸이 있으면 올리고, 없으면 그 칸만 빼고 올림 — 결정 0026). 적산일사(`sun_series_daily`)는 관측 일사만 쓰고, 걸러진 날은 비운다. 평년선의 유효 일수가 100일 미만인 지점은 일사 미측정 지점으로 보고 빈 값 줄로 덮어쓴다.
- 실행: `python -m croplib_dp.collectors.water [--slot "2026-10-25 02"] [--stations 101] [--no-wait] [--soil-backfill] [--out out]`(워크플로는 `--event`·`--input-stations`·`--input-backfill`·`--input-dry-run`으로 `dispatch_options`가 판단: 새 입력은 수동 실행에서만). 환경변수 `DATA_GO_KR`, `SUPABASE_URL`, `SUPABASE_SERVICE_ROLE_KEY`. 결과는 `out/<발표시각>/`에 표(JSON), 수집 기록, 요약, 응답 원문(raw, 압축). DB 쓰기는 물3.
- ASOS 조회가 일시 오류(시간 초과·서버 오류)면 30초·90초·3분 뒤 세 번 더 시도한다(관측만 하는 지점은 30초·90초 두 번). 시험 실행에서 공공데이터포털이 몇 분 동안 모든 요청에 응답하지 않은 적이 두 번 있었다.
- 시험 실행: GitHub Actions → `collect-dryrun` → Run workflow. 손으로 누를 때만 돌고, 결과 파일은 그 실행의 Artifacts(7일 보관)에 올라간다. 요약과 오류는 실행의 알림(annotation)에도 남겨, API로 결과를 확인할 수 있다.

## DB에 올리기 (물3)
| 모듈 | 하는 일 |
|---|---|
| `io/contract.py` | 올리기 전 계약 검사(v1.5 + `krei`): 열 이름, 빈 칸, 값 범위(ETo 0~15, 기온 −40~50, 습도 0~100, Ks 0~1, Dr 0~TAW, 남은 물 0~100%, 선행일 0~4 등), 정해진 이름(상태 코드, 회차 결과), 키 중복 |
| `io/supabase_write.py` | PostgREST 덮어쓰기(같은 키는 새 값으로, 500줄씩, `schema` 지정 시 `Content-Profile` 헤더 포함), Storage 올리기 |
| `collectors/water.publish` | 계약 검사 → 원자료(Storage `raw`) → `weather_daily` → `water_balance_daily` → `soil_water_daily` → `forecast_runs`(번호 받기) → `water_outlook` → `water_outlook_summary` |

- 계약 검사에 걸리면 계산 결과는 올리지 않고, 회차 기록만 "실패"와 이유(`error`)를 담아 올린다. 종료 코드 1.
- 쓰지 않는 시험 실행(dry-run)도 같은 검사를 미리 돌린다(`precheck_contract`, 결정 0028): 어긋나면 요약 `## 문제`·종료 코드 1, 통과하면 `계약 검사: 통과 (쓰지 않고 미리 검사함)`. DB에는 쓰지 않는다.
- **예보 지점이 20곳씩 늘 때의 준비**(S4-a, 결정 0029): 대표 판별은 `stations.is_representative`. 대표 밖 예보 지점은 앞선 발표 2개·원문은 `fcst-ext/`에 서비스 발표만(대표는 8개·`fcst/` 전부). 재실행(`--skip-if-done`)은 '정시 성공'이 아닌 예보 지점만 다시 돈다(`pending_forecast_stations`; 관측만 하는 지점은 다시 받음). 계산 조건이 없는 예보 지점도 서비스 발표를 정시에 받으면 '정시 성공'. 요약에 `단계: 예보 지점 N곳 … · 관측 지점 M곳 … · 예보 요청 a번 · ASOS b번`.
- **느린 날 다시 도는 순서와 시간**(결정 0046·0047, 이슈 #156·#159): 한 실행은 90분이 지나면 새 지점을 시작하지 않고 끝낸 지점만 쓴다. 다시 돌 때는 이 회차 기록이 없는 지점 → 실패 → 백업 → 지연 수집 순서다. 같은 작업 안의 다시 실행은 첫 실행 시작부터 110분까지만 새 지점을 시작한다(작업 제한 130분). 기상청 연결은 5초까지만 기다리고, 시간 초과면 바로 한 번 더 붙어 본다(응답 대기 30초는 그대로).
- **대표 밖 지점 3일 전망·물수지**(S5-a, 결정 0030, 스위치 기본 꺼짐): Actions 변수 `NONREP_SCENARIOS=true`일 때만 대표 밖 예보 지점이 시드된 계산 조건(사과 k3·배추 k1)으로 `water_outlook`·`water_outlook_summary`·`water_balance_daily`를 만든다(꺼져 있으면 시드돼 있어도 무시). 대표 밖은 앞선 발표를 "필요한 것만"(02시 회차 3·24시간 전, 17시 회차 3·15시간 전) 받고, `weather_daily`·`soil_water_daily`·`water_balance_daily`는 모두 최근 14일 창만 올린다(계산은 작기 시작부터). 소급은 `--wb-backfill`(예보 없이 ASOS만, 20곳씩, dry-run 먼저, 쓰기는 스위치 필요). 알림 요약은 대표 밖 예보 지점을 한 줄로 모으고 `단계:` 줄에 시나리오 계산 시간을 남긴다. retention 주간 상한 40,000줄.
- **DB 읽기량(egress) 실측**(결정 0031): `io/egress.py`가 Supabase 응답 본문 바이트를 실행마다 합산해(`rest_get`·`SupabaseWriter`·`http_request_h`) 수집 요약(`단계:` 아래)과 감시 출력 끝에 `DB 읽기(이 실행): …MB (요청 N번) — 표별 상위` 한 줄을 남긴다. 이 저장소의 읽기만 센다(CropMon 화면 읽기는 제외).
- **어제 ASOS가 빈 줄로 올 때**(결정 0032, 이슈 #100): 일자료에서 기온·습도·풍속이 모두 빈 행은 행이 없는 날로 본다(끝의 빈 줄은 결과에서 빠져 가짜 줄이 DB에 안 써짐). 지연일의 아침 예보를 구할 수 없으면 대표 지점도 실패하지 않고 채운 줄(앞 7일 평균 ETo, 강수 0)로 전망을 출발해 `백업: 직전 발표`로 남긴다. 필요한 앞선 발표(3시간 전, 02시 회차 24시간 전·17시 회차 15시간 전)는 시간 초과 시 30초·90초 뒤 두 번 더 받는다.
- 원자료는 예보 발표마다 한 파일(`fcst/<격자>/<연>/<월>/<발표>.json.gz`)이고, 다시 받으면 덮어쓴다. ASOS 응답은 언제든 다시 받을 수 있어 보관하지 않는다. 원자료 올리기가 실패하면 문제로 남기고 `raw_path`를 비운 채 계속한다.
- 같은 회차를 다시 돌리면 줄이 늘지 않고 새 값으로 바뀐다. 회차 기록(`forecast_runs`)도 마지막 실행으로 바뀐다.
- 실행: 수집기에 `--write`. 시험 실행 버튼에서는 `write`를 켠다.

## 예약 실행 (물2)
| 파일 | 언제 | 하는 일 |
|---|---|---|
| `.github/workflows/collect.yml` | 매일 02:15·02:35·02:55, 17:15·17:35·17:55 (KST), 손으로도(수동 입력: 회차 `slot`, 소급용 `stations`·`soil_backfill`, 시험 실행 `dry_run`) | 회차 정하기 → 수집·계산·DB 쓰기(마감까지 재시도) → 실패하면 5분 뒤 한 번 더 → 요약·알림. 변수 `OBS_ALL_STATIONS=true`일 때만 관측 전 지점(결정 0026) |
| `.github/workflows/monitor.yml` | 매시 40분, 수집 끝날 때 | 수집 감시: 문제가 있으면 "수집 경고" 이슈를 열거나 댓글, 사라지면 닫음 |
| `.github/workflows/keepalive.yml` | 매달 1일 12:40 (KST) | 60일 무활동 자동 중지를 막으려고 예약 실행(collect, monitor, keepalive)을 API로 다시 켬 |
| `.github/workflows/collect-dryrun.yml` | 손으로만 | 시험 실행 (DB 쓰기는 선택) |
| `.github/workflows/krei.yml` | 매일 20:40 (KST), 손으로도(`from`·`to`·`write`) | KREI 농업관측 품목·목록(이번 달+다음 달)·PDF 글자 좌표(`pages.json.gz`) 수집 → 실패하면 5분 뒤 한 번 더 |

- 세 실행은 같은 `concurrency: collect` 묶음이라 동시에 돌지 않는다(앞 실행이 끝날 때까지 기다림).
- 회차는 시작 시각으로 한 번 정하고(`current_slot`), 다시 실행할 때도 같은 회차를 쓴다.
- GitHub 예약 실행은 몰리면 늦거나 건너뛴다(10/25 첫 실행 2시간 9분 지연). 그래서 회차마다 세 번 걸고, 이미 "정시 성공"인 회차는 바로 끝낸다(`--skip-if-done`). 지연·백업·실패면 다시 돌아 결과를 낫게 한다.
- 두 번 모두 실패하면 실행이 실패로 끝나고 GitHub가 저장소 주인에게 실패 메일을 보낸다. 회차 기록(`forecast_runs`)에도 "실패"와 이유가 남는다. 

## 수집 감시 (공3)
| 모듈 | 하는 일 |
|---|---|
| `core/monitor.py` | 경고 규칙: 마지막 회차가 17시간 넘게 지남(오류), 마지막 회차 실패(오류), 수집 지점 0곳(오류), 지연 수집·백업(경고), 18시 뒤에도 어제 ASOS 없음(경고), 18시 뒤에도 관측만 하는 지점의 어제 `soil_water_daily` 줄 없음(경고 `obs`, `N일째`, 결정 0026), 12시 뒤에도 어제 적산온도 없음(경고), 매달 9일 뒤에도 KREI 원예 4부류(과일·과채·엽근채소·양념채소) 이번 달 월보 미수집 또는 `failed` 건 있음(경고). 빠진 지점이 10곳을 넘으면 "N곳 — 앞 10곳 …"으로 줄임. DB 용량(정확 400/450MB, 추정 360/405MB, 조회 실패)(결정 0022) |
| `io/github_issue.py` | "수집 경고" 이슈 열기·댓글·닫기. 새 경고가 생길 때만 댓글(같은 경고로 메일이 쌓이지 않게). 제목·라벨을 바꿔 쓸 수 있음(알림 연습) |
| `collectors/farm_calc.py` · `io/farm_db.py` | 농장 계산 작업(`farm_calc.yml`): 대기 중 ∪ 오래된 농장을 골라 `weather_daily` · 공개 전망 줄로 계산해 `farm_water_*`에 쓰고 `farm_calc_status.done_at`을 남김. 공공 API 호출 없음, 한 농장 실패가 다른 농장을 막지 않음, 농장 정보는 로그에 없음, 삭제 조건에는 늘 `farm_id`, 읽기 주소에 넣는 시각 · 지점 번호는 `quote`로 인코딩(날것의 `+`는 400, 이슈 #133) (결정 0040). 회원의 관수 방식(`irrigation_methods`, 실행마다 한 번 읽음) · 뿌리 깊이 · 단계 일수를 계산에 넣고, 지금 작기 끝이 단계 일수와 다르면 그 농장은 실패 (결정 0043). 성공한 회차는 지금 작기의 물 계수 곡선을 `farm_calc_status`에 계산 상태와 한 요청으로 쓰고, 실패 회차는 곡선 열을 보내지 않음 (결정 0044). 지점 관측은 계산할 농장들의 가장 이른 작기 시작부터 지점마다 한 번 읽고, 농장에는 자기 시작일 이후만 넘김(읽은 것보다 이른 요청이면 다시 읽음, 이슈 #146). 농장 계산이 끝나면(0곳이어도) 물그릇 미리보기 표 `farm_bowl_lookup`을 사전 값으로 덮어씀(upsert만, 지우지 않고 표에만 있는 줄 수를 알림). TAW · RAW는 작물 줄 `_soil`, 작물 공통 줄 `common_soil`을 그대로 부름. 이 표를 못 써도 농장 계산 · 종료 코드는 그대로이고 요약과 `::warning::`에 남김 (이슈 #150, 결정 0045) | |
| `collectors/monitor.py` | DB에서 최근 서버 회차 기록, 수집 지점(`stations.has_forecast = true`)의 관측 마지막 날, 운영 지점(`is_active = true`)의 어제 적산온도 유무(`heat_series_daily`의 5℃·01-01 계열을 한 번에 조회, 결정 0041), KREI 이번 달 발행물·실패 건(`krei.report`)을 읽어 규칙을 돌리고 이슈에 반영. 관측은 수집 지점만(지점마다가 아니라 어제 이후 줄을 한 번에), 적산온도는 운영 지점 전부 본다. `OBS_ALL_STATIONS=true`면 관측만 하는 지점을 `soil_water_daily`(기본 토성 하나, 최근 5일)로 한 번에 본다(결정 0007 보충, 0017, 0019, 0026). DB 크기는 CropMon `db_size_bytes()` RPC, 없으면 표 10개 줄 수 × 줄당 크기로 추정(결정 0022, 0038에서 적산 계열 새 표 둘 추가) **회차 기록은 최신 20줄이 아니라 최신 2회차(발표 02시·17시, 쪽 나눠 읽음)로 지점별 최신 줄을 본다**(처음엔 48시간 4회차 388줄이었다가 egress 실측으로 줄임, 결정 0031 후속)(예보 지점이 늘어도 판정, 기록 없는 예보 지점은 경고, 결정 0029). **실행마다 `DB 크기: …MB (정확|추정)` 한 줄**을 남기고 추정이면 경고, 용량 경고에는 S6(#86) 번호. |
| `collectors/grid_table.py` | 사람이 손으로 한 번(워크플로 없음): 운영 지점 예보 격자 표 `docs/data/stations_grid_<날짜>.csv`·`.md`(겹침·경계 근접). `--source csv`(저장소 지점 목록) 또는 `db`(읽기 전용 키로 `stations`만 읽고 DB 격자와 비교). DB 쓰기 없음 (결정 0025) |
| `collectors/radiation_audit.py` | 사람이 누를 때만(`radiation-audit.yml`): 운영 지점 × 지난 365일 ASOS 일자료 → `core/radiation_audit` → 결과 파일. **DB 쓰기 없음**, 지점 목록만 읽음 (결정 0021) |
| `io/storage.py` | Supabase Storage: 목록(재귀·크기)·내려받기·올리기·지우기. 서버 키 사용, 지운 개수가 요청과 다르면 오류 (결정 0022) |
| `io/db_stats.py` | DB 읽기 도우미: 줄 수(`Prefer: count=exact`)·1,000줄씩 이어 읽기 (결정 0022) |
| `io/coastal.py` | 지점별 식50 kRs: `data/coastal_stations.csv`(해안선 10 km 이하 0.19, 그 밖·목록에 없음 0.16)를 읽음. `station_meta()`가 `StationMeta.krs`에 넣음 — 관측 결측일 대체에만 쓰이고 예보용 kRs와 무관 (결정 0021) |
| `io/coast_data.py` | Natural Earth 10m 해안선·땅(GeoJSON) 내려받기(커밋 고정 주소, sha256 확인)·읽기. 원본은 저장소에 넣지 않음 (결정 0021) |
| `collectors/radiation_report.py` | 오프라인: 점검 결과 폴더 + 해안선 → `docs/data/`에 실태표·보고서·그림. 키·DB를 쓰지 않음 (결정 0021) |
| `collectors/retention.py` | 수동(`retention.yml`): `plan`(dry-run, 읽기만) / `apply`(`--through`·`--confirm-rows`가 맞을 때만: 보관 → 다시 내려받아 확인 → 삭제) / `restore`(기본 보고만). `forecast_runs`는 지우지 않음 (결정 0022). `weekly`(일요일 05:10 KST 예약): 같은 실행에서 plan → 그 줄 수로 apply(기본 켜짐, 확인이 어긋나면 지우지 않고 별도 경고 이슈 + 실패, 비상 정지 변수 `RETENTION_AUTO_APPLY=false`(없으면 켜짐), 켜짐·꺼짐 판단과 이유는 `decide_auto`, 상한 8,000줄은 S4 때 함께 올림), 모든 버킷 합계 Storage 800/950MB 경고 (결정 0022) 올린 파일 확인·기존 보관 파일 읽기는 덮어쓴 직후 옛 내용이 내려올 수 있어 맞을 때까지 0·5·15·30·60초 간격으로 최대 5번 읽고 끝내 다르면 멈춘다(결정 0022, #117). |
| `collectors/heat_sun.py` | 하루 한 번(09:20, `heat-sun.yml`): **운영 지점(`is_active`) 전부**(폐지·휴지는 안 돎)에 대해 ASOS 일자료 평년 기간(지난 10년)·올해를 해마다 나눠 받기(일시 오류 재시도) → `core/heat_sun` 한 해 표 → 계약 검사 → 뷰 `crop_accum_series`에서 읽은 적산 계열마다 `heat_series_daily`·`sun_series_daily` 덮어쓰기(새 표가 유일한 출력: 계약 어긋남·올리기 실패·뷰 읽기 실패는 올리지 않거나 문제로 남겨 회차 실패, 같은 기준온도 일값은 한 번만 계산, 결정 0038. 3단계(#135, 결정 0041)부터 옛 표 `heat_daily`·`sun_daily`에는 쓰지 않음(두 표는 지워짐, 계약 v2.5·#137), 알림 요약은 옛 줄 모양 계산 결과를 메모리에서 냄). 지난 해 자료는 `--cache-dir` 파일 캐시(워크플로는 `actions/cache`)에서 읽고 올해만 새로 받음(목표 15분 이내). 기준온도는 `crops.t_base_c`(사과·배추 4℃, 작물 공통 `common` 5℃), 일사를 재지 않는 지점은 `sun_series_daily` 줄 없음. 받지 못한 지점은 빼고 실패로 남김. 새해 1월 1~3일(`PREV_YEAR_DAYS`)은 작년도 12/31까지 다시 계산해 마감하고, 시작 > 끝인 구간은 묻지 않음(`fetch_year`가 `[]`), 해마다 한 묶음(`blocks`). **기상청이 최고·최저기온 없는 줄(빈 줄 포함)로 준 날 중 마지막 관측일 뒤(끝 날)만 그 날 줄(heat·sun)을 올리지 않는다**(옛 값을 null 로 덮지 않음). 마지막 관측일 앞에 낀 빈 날은 평년 채움 줄로 쓴다(결정 0034). 줄 자체가 없는 날은 지금처럼 씀. 요약에 최근 7일 끝 날의 `빈 줄(기온 없음) 날 N곳` 한 줄. **`--skip-if-done`**(예약 실행만): 어제(1/2·1/3은 작년 12/31도) 작물 공통 적산온도(`heat_series_daily`의 `t_base_c=5`·`cum_start_mmdd=01-01`)가 운영 지점 전부에 관측 줄로 있고, 전날 일사가 있던 지점은 어제 일사도 있으면 받지도 쓰지도 않고 끝냄 — 한 곳이라도 비었거나 DB 읽기에 실패하면 평소처럼 실행 (결정 0017, 0018, 0033) |

**알림 연습** (`monitor.yml` 수동 실행의 `drill` 선택, 결정 0011): `start` 는 가짜 실패 회차를 진짜 감시 규칙에 넣어 "[수집 경고] 알림 연습 (실제 문제 아님)" 이슈를 열고(메일이 감), `end` 는 "정상 회복" 댓글과 함께 닫는다. DB를 읽지 않고, 라벨이 달라 열려 있는 진짜 경고 이슈는 건드리지 않는다.

알림은 GitHub 이슈로 한다. 저장소 주인에게 이슈·댓글이 메일로 가므로 메일 서버 키가 필요 없다. 다른 주소로 받으려면 메일 발송 서비스를 따로 붙인다(지금은 안 함).

## KREI 농업관측 수집기 (1단계: 품목·목록·글자 좌표, 2단계: 표·헤드라인 파싱 및 정합성 검사, 결정 0019, 0023)
| 모듈 | 하는 일 |
|---|---|
| `supabase/migrations/20261108000000_krei_schema.sql` | `krei.item`, `krei.report` 표(RLS: 누구나 읽기, 쓰기는 `service_role`), 공개 뷰 `krei_api.reports`(`fetch_status = 'fetched'`, `security_invoker = true`), 비공개 Storage 버킷 `krei-raw` |
| `supabase/migrations/20261108030000_krei_parse.sql` | 2단계 스키마: `krei.section_text`, `krei.table_raw`, `krei.observation`, `krei.survey_dist` 및 `krei.report` 상태 열(`parser_version`, `parsed_at`, `needs_review`), 공개 뷰 `krei_api.latest_outlook`, `outlook_history`, `headlines`, `growth_survey` |
| `core/krei.py` | `reportItem`·`montlyReport`·`newsReport` XML 파싱, 빠진 품목 `is_listed = false` 전환, `/download/(\d+)/` 파일번호 추출, 이번 달+다음 달·기간 계산, `mod_date` 재수집 판정, 1쪽 통권·발행일 추출, 쪽별 글자 좌표 반올림·gzip 압축 |
| `core/krei_parse.py` | 글자 좌표 단어 줄 재구성, 섹션 헤드라인/방향성/불릿 추출, 중점 기반 열 격자 분할, 4대 표(생산·출하·도매가격·생육조사) 파싱 및 observation 생성 |
| `core/krei_check.py` | 구간 연산 YoY% 증감률 재계산 검증, 면적×단수≈생산량 1% 오차 검증, 생육분포 합 100±0.3% 검증 (불합격 시 observation 0줄 + `needs_review`) |
| `io/krei.py` | KREI API 요청기(요청 사이 1초 쉼, `User-Agent: croplib-dp/<버전>`, 타임아웃 60초·PDF 120초, 실패 시 5초 뒤 1회 재시도), 임시 폴더에 PDF를 받아 `pdfplumber`로 글자 좌표 추출 후 원본 즉시 삭제 |
| `collectors/krei.py` | `reportItem` → `krei.item` 덮어쓰기, 이번 달+다음 달(또는 `--yyyy --mm`, `--from --to`) 목록 조회 및 원문 XML 보관(`krei-raw/list/{api}/{yyyy}-{mm}.xml`), 새 건·`mod_date` 변경 건만 PDF → `pages.json.gz`(`krei-raw/text/{ovr_item_code}/{yyyy}/{mm}/{file_id}.pages.json.gz`) 추출·보관 및 `krei.report` 기록, 5단계 표·헤드라인 파싱(25분 예산 공유, `--reparse` 완전 교체 멱등성 보장) |

- 실행: `python -m croplib_dp.collectors.krei [--yyyy 2026 --mm 11] [--from 2026-01 --to 2026-12] [--reparse] [--out out] [--write]`. 환경변수 `SUPABASE_URL`, `SUPABASE_SERVICE_ROLE_KEY`(KREI API는 별도 인증키 불필요).

## 지점 목록 현행화 (이슈 #27, 결정 0016)
| 모듈 | 하는 일 |
|---|---|
| `io/kma_hub.py` | 기상청 API허브 지점정보(`stn_inf`, 지상 SFC) 조회: 열 이름 줄로 글 표 읽기, EUC-KR 읽기, 비거나 형식이 다르면 실패, 키 감추기(`authKey=***`). 법정동코드·주소가 없을 때만 좌표 → 시·도(OpenStreetMap) |
| `core/stations.py` | 지점 줄 만들기(시·도 약칭, 결측은 빈 칸, 폐지·휴지는 `is_active=false`), 쓰기 전 검사, 시안 96곳·DB 사전 10곳과 비교(가·나·다), CSV·비교표 글 |
| `collectors/stations_sync.py` | 오늘 기준 + 1985년부터 해마다 1월 1일 기준 목록 받기 → `stations_kma_YYYYMMDD.csv`, `stations_diff.md` |

- 읽기·파일 만들기만 한다. DB에 쓰지 않고, 결과는 `docs/data/`에 두어 CropMon#38이 마이그레이션으로 반영한다.
- 실행: `python -m croplib_dp.collectors.stations_sync [--out docs/data] [--date 2026-10-28] [--since 1985]`. 환경변수 `KMA_HUB`. 하나라도 받지 못하면 파일을 쓰지 않고 종료 코드 1.
- 예약 실행은 없다. 지점은 자주 바뀌지 않아 필요할 때 손으로 돌린다.

## 자동 검사 (`.github/workflows/ci.yml`)
| job | 하는 일 |
|---|---|
| `check` | `ruff check .`, `ruff format --check .`, `pytest -q` |
| `secrets` | 비밀키 검사(gitleaks 8.30.1 고정, sha256 검사): 자체 시험(가짜 키를 종료 코드 1·규칙 이름으로 확인) 뒤 전체 커밋 이력 검사, 모든 실행에 `--redact`. 설정은 `.gitleaks.toml`, 이유는 결정 0013 |
