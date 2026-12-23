"""따릉이 현황, 주차 현황, 기상 예보를 한 번 수집해 Postgres에 저장한다.

실행: python collector/collect.py
"""
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

import psycopg

KST = timezone(timedelta(hours=9))
SEOUL_URL = "http://openapi.seoul.go.kr:8088"
KMA_URL = "https://apis.data.go.kr/1360000/VilageFcstInfoService_2.0/getVilageFcst"
KOTSA_URL = "https://apis.data.go.kr/B553881/Parking_v1/PrkRealtimeInfo_v1"
PAGE = 1000
GRID = (60, 127)  # 종로구 청운효자동이 속한 격자. 다른 격자는 기상자료개방포털에서 과거 예보로 받을 수 있다
RETRY_WAIT = 5
ALERT_AFTER = 3  # 연속 실패가 이 횟수가 되는 순간에만 워크플로를 실패시켜 메일을 한 번만 받는다


class ApiError(Exception):
    """메시지에 URL이나 키를 넣지 않는다. 공개 저장소의 로그와 DB에 그대로 남기 때문이다."""


class NoData(ApiError):
    pass


def load_env():
    path = Path(__file__).parent.parent / ".env"
    if path.exists():
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            name, sep, value = line.partition("=")
            if sep and not name.startswith("#"):
                os.environ.setdefault(name.strip(), value.strip().strip("\"'"))


def env(name):
    value = os.environ.get(name, "").strip()
    if not value:
        raise ApiError(f"환경 변수 {name}이(가) 없음")
    return value


def fetch(url, parse):
    """받아서 parse까지 성공해야 끝난다. 실패하면 두 번 더 시도한다."""
    for attempt in range(3):
        if attempt:
            time.sleep(RETRY_WAIT)
        try:
            with urllib.request.urlopen(url, timeout=20) as res:
                return parse(res.read().decode("utf-8"))
        except NoData:
            raise
        except ApiError as e:
            error = str(e)
        except Exception as e:  # 네트워크 오류 메시지에는 URL이 섞일 수 있어 종류만 남긴다
            error = type(e).__name__
    raise ApiError(error)


# --- 서울 열린데이터광장 ---

def parse_seoul(body):
    if not body.strip():
        raise ApiError("빈 응답")
    code = re.search(r"(?:INFO|ERROR)-\d+", body)
    code = code.group() if code else "코드 없음"
    if code == "INFO-200":
        raise NoData(code)
    if code != "INFO-000":
        raise ApiError(code)
    return next(v["row"] for v in json.loads(body).values() if "row" in v)


def fetch_seoul(service):
    # list_total_count는 전체 건수가 아닐 수 있어(bikeList) 덜 찬 페이지가 나올 때까지 넘긴다
    key = urllib.parse.quote(env("SEOUL_API_KEY"), safe="")
    rows = []
    while True:
        start = len(rows) + 1
        try:
            page = fetch(f"{SEOUL_URL}/{key}/json/{service}/{start}/{start + PAGE - 1}/", parse_seoul)
        except NoData:
            page = []
        rows += page
        if len(page) < PAGE:
            break
    if not rows:
        raise ApiError(f"{service} 0건")
    return rows


def floor_15min(t):
    return t.replace(minute=t.minute // 15 * 15, second=0, microsecond=0)


def bikes_to_array(rows):
    """bikes[N]이 대여소 ST-N이 되도록 배열을 만든다. Postgres 배열은 1부터 센다."""
    counts = {}
    for r in rows:
        m = re.fullmatch(r"ST-([1-9]\d{0,4})", r["stationId"])
        if not m:
            raise ApiError(f"예상과 다른 대여소 ID: {r['stationId'][:20]}")
        counts[int(m.group(1))] = int(r["parkingBikeTotCnt"])
    return [counts.get(n) for n in range(1, max(counts) + 1)]


def collect_bike(conn, now):
    rows = fetch_seoul("bikeList")
    bikes = bikes_to_array(rows)
    with conn.cursor() as cur:
        # 값이 달라진 대여소만 갱신한다. 매번 전부 갱신하면 테이블이 불어난다
        cur.executemany(
            """insert into bike_station values (%s, %s, %s, %s, %s)
               on conflict (station_id) do update set name = excluded.name, lat = excluded.lat,
                   lon = excluded.lon, rack_count = excluded.rack_count
               where (bike_station.name, bike_station.lat, bike_station.lon, bike_station.rack_count)
                   is distinct from (excluded.name, excluded.lat, excluded.lon, excluded.rack_count)""",
            [(r["stationId"], r["stationName"], float(r["stationLatitude"]),
              float(r["stationLongitude"]), int(r["rackTotCnt"])) for r in rows])
        cur.execute(
            """insert into bike_snapshot values (%s, %s, %s::smallint[])
               on conflict (slot_at) do update
               set collected_at = excluded.collected_at, bikes = excluded.bikes""",
            (floor_15min(now), now, bikes))
    return sum(b is not None for b in bikes)


def live_parking(rows):
    """실시간 값이 연계된 주차장만 고른다. 연계되지 않은 곳은 주차 대수가 의미 없다."""
    return [r for r in rows if r["PRK_STTS_YN"] == "1" and r["NOW_PRK_VHCL_UPDT_TM"]]


def collect_parking(conn, now):
    rows = live_parking(fetch_seoul("GetParkingInfo"))
    if not rows:
        raise ApiError("실시간 값을 주는 주차장 0곳")
    with conn.cursor() as cur:
        cur.executemany(
            """insert into parking_lot values (%s, %s, %s, %s)
               on conflict (lot_id) do update set name = excluded.name, address = excluded.address,
                   capacity = excluded.capacity
               where (parking_lot.name, parking_lot.address, parking_lot.capacity)
                   is distinct from (excluded.name, excluded.address, excluded.capacity)""",
            [(r["PKLT_CD"], r["PKLT_NM"], r["ADDR"], int(r["TPKCT"])) for r in rows])
        cur.executemany(
            """insert into parking_status values (%s, %s, %s)
               on conflict (lot_id, measured_at) do update set parked = excluded.parked
               where parking_status.parked <> excluded.parked""",
            [(r["PKLT_CD"], parse_kst(r["NOW_PRK_VHCL_UPDT_TM"], "%Y-%m-%d %H:%M:%S"),
              int(r["NOW_PRK_VHCL_CNT"])) for r in rows])
    return len(rows)


# --- 한국교통안전공단 (구영 주차장) ---

def parse_kotsa(body):
    try:
        data = json.loads(body)
        code = data["resultCode"]
    except (ValueError, KeyError, TypeError):  # 키 오류 등은 JSON을 요청해도 XML로 온다
        m = re.search(r"<errMsg>(\w+)<", body)
        raise ApiError(m.group(1) if m else "JSON이 아닌 응답") from None
    if code != "0":
        raise ApiError(f"교통안전공단 오류 코드 {code}")
    if not data["PrkRealtimeInfo"]:
        raise ApiError("교통안전공단 빈 페이지")
    return data["PrkRealtimeInfo"], int(data["totalCount"])


def fetch_kotsa():
    rows, total = [], 1
    while len(rows) < total:
        query = urllib.parse.urlencode({
            "serviceKey": urllib.parse.unquote(env("PARKING_API_KEY")),
            "pageNo": len(rows) // PAGE + 1, "numOfRows": PAGE, "format": 2})
        page, total = fetch(f"{KOTSA_URL}?{query}", parse_kotsa)
        rows += page
    return rows


def lot_keys(name, address):
    """같은 주차장인지 비교할 이름과 지번. 두 API의 표기 차이(띄어쓰기, "공영주차장(시)", 끝의 "-0")를 없앤다."""
    name = re.sub(r"\(시\)$|공영|관광버스전용|주차장|\s", "", name)
    lot = re.search(r"(\S+구)\s+(\S+)\s+(산?\d+(?:-\d+)?)", address or "")
    return name, lot and (lot[1], lot[2], re.sub(r"-0$", "", lot[3]))


def new_lots(rows, known):
    """서울시 API에 없는 서울 주차장만 고른다. known은 (이름, 주소, 면수) 목록이다.

    잘못 빼면 그 자료는 다시 받을 수 없으므로, 면수가 비슷하고 이름이나 지번까지 같을 때만 뺀다.
    """
    known = [(*lot_keys(name, address), capacity) for name, address, capacity in known]
    result = []
    for r in rows:
        if not r["prk_plce_adres_sido"].startswith("서울") or r["prk_plce_nm"].endswith("(시)"):
            continue
        name, lot = lot_keys(r["prk_plce_nm"], r["prk_plce_adres"])
        total = int(r["pkfc_ParkingLots_total"])
        if not any(abs(total - capacity) <= max(2, capacity * 0.05) and (name == n or (lot and lot == a))
                   for n, a, capacity in known):
            result.append(r)
    return result


def collect_parking_gu(conn, now):
    known = conn.execute("select name, address, capacity from parking_lot where source = 'seoul'").fetchall()
    rows = new_lots(fetch_kotsa(), known)
    if not rows:
        raise ApiError("구영 주차장 0곳")
    with conn.cursor() as cur:
        cur.executemany(
            """insert into parking_lot (lot_id, name, address, capacity, source) values (%s, %s, %s, %s, 'kotsa')
               on conflict (lot_id) do update set name = excluded.name, address = excluded.address,
                   capacity = excluded.capacity
               where (parking_lot.name, parking_lot.address, parking_lot.capacity)
                   is distinct from (excluded.name, excluded.address, excluded.capacity)""",
            [(r["prk_center_id"], r["prk_plce_nm"], r["prk_plce_adres"], int(r["pkfc_ParkingLots_total"]))
             for r in rows])
        # 이 API에는 측정 시각이 없어 받은 시각을 15분 단위로 내려 쓴다
        cur.executemany(
            """insert into parking_status values (%s, %s, %s)
               on conflict (lot_id, measured_at) do update set parked = excluded.parked
               where parking_status.parked <> excluded.parked""",
            [(r["prk_center_id"], floor_15min(now),
              int(r["pkfc_ParkingLots_total"]) - int(r["pkfc_Available_ParkingLots_total"])) for r in rows])
    return len(rows)


def parse_kst(text, fmt):
    return datetime.strptime(text, fmt).replace(tzinfo=KST)


# --- 기상청 단기예보 ---

def latest_issue(now):
    """지금 받을 수 있는 가장 최근 발표 시각. 02시부터 3시간마다 발표하고, 올라올 시간을 15분 준다."""
    t = now.astimezone(KST) - timedelta(minutes=15)
    t -= timedelta(hours=(t.hour - 2) % 3)
    return t.replace(minute=0, second=0, microsecond=0)


def parse_kma(body):
    try:
        response = json.loads(body)["response"]
        code = response["header"]["resultCode"]
    except (ValueError, KeyError, TypeError):  # 키 오류 등은 JSON을 요청해도 XML로 온다
        m = re.search(r"<returnAuthMsg>(\w+)<", body)
        raise ApiError(m.group(1) if m else "JSON이 아닌 응답") from None
    if code != "00":
        raise ApiError(f"기상청 오류 코드 {code}")
    items = response["body"]["items"]["item"]
    if len(items) != response["body"]["totalCount"]:
        raise ApiError("예보 일부만 받음")
    return items


def forecast_rows(items):
    """(항목별 한 줄) 응답을 예보 대상 시각별 한 줄로 모은다."""
    by_target = {}
    for i in items:
        target = parse_kst(i["fcstDate"] + i["fcstTime"], "%Y%m%d%H%M")
        by_target.setdefault(target, {})[i["category"]] = i["fcstValue"]
    names = ("TMP", "POP", "PTY", "SKY", "REH", "WSD", "PCP", "SNO")
    return [(target, *(v.get(n) for n in names)) for target, v in sorted(by_target.items())]


def collect_forecast(conn, now):
    issued = latest_issue(now)
    if conn.execute("select 1 from forecast where issued_at = %s limit 1", (issued,)).fetchone():
        return None  # 이 발표분은 이미 받았다
    query = urllib.parse.urlencode({
        # 포털은 인코딩된 키와 원래 키를 둘 다 보여준다. 어느 쪽을 넣어도 되게 맞춘다
        "serviceKey": urllib.parse.unquote(env("KMA_API_KEY")),
        "dataType": "JSON", "pageNo": 1, "numOfRows": 2000,
        "base_date": issued.strftime("%Y%m%d"), "base_time": issued.strftime("%H%M"),
        "nx": GRID[0], "ny": GRID[1]})
    rows = forecast_rows(fetch(f"{KMA_URL}?{query}", parse_kma))
    with conn.cursor() as cur:
        cur.executemany(
            """insert into forecast (nx, ny, issued_at, target_at, tmp, pop, pty, sky, reh, wsd, pcp, sno)
               values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
               on conflict do nothing""",
            [(*GRID, issued, *r) for r in rows])
    return len(rows)


# --- 실행 ---

def run(conn, source, collect):
    """한 소스를 수집하고 기록을 남긴다. 메일을 보내야 하면 True를 돌려준다."""
    started = datetime.now(timezone.utc)
    log = "insert into collection_run (source, started_at, ok, row_count, error) values (%s, %s, %s, %s, %s)"
    try:
        # 데이터와 성공 기록을 한 트랜잭션에 묶어, 기록만 남거나 데이터만 남는 일을 막는다
        with conn.transaction():
            count = collect(conn, started)
            if count is not None:
                conn.execute(log, (source, started, True, count, None))
        print(f"{source}: " + ("새 발표 없음" if count is None else f"{count}건 저장"))
        return False
    except psycopg.OperationalError:
        raise  # DB 연결이 끊기면 기록도 남길 수 없다
    except Exception as e:
        error = str(e) if isinstance(e, ApiError) else type(e).__name__
    conn.execute(log, (source, started, False, 0, error))
    failures = conn.execute(
        """select count(*) from collection_run where source = %(s)s and id > coalesce(
               (select max(id) from collection_run where source = %(s)s and ok), 0)""",
        {"s": source}).fetchone()[0]
    print(f"{source}: 실패 ({error}), 연속 {failures}회")
    return failures == ALERT_AFTER


def main():
    load_env()
    sources = {"bike": collect_bike, "parking": collect_parking,
               "parking_gu": collect_parking_gu, "forecast": collect_forecast}
    try:
        # prepare_threshold=None: 연결 풀러를 거쳐도 동작하게 한다
        with psycopg.connect(env("DATABASE_URL"), autocommit=True, connect_timeout=15,
                             prepare_threshold=None) as conn:
            alerts = [run(conn, name, collect) for name, collect in sources.items()]
    except psycopg.Error as e:  # 오류 메시지에 접속 주소가 섞일 수 있어 종류만 출력한다
        sys.exit(f"DB 오류: {type(e).__name__}")
    except ApiError as e:
        sys.exit(str(e))
    if any(alerts):
        sys.exit(f"연속 {ALERT_AFTER}회 실패한 소스가 있음")


if __name__ == "__main__":
    main()
