"""실행: python -m unittest discover tests
TEST_DATABASE_URL을 주면 임시 스키마에서 DB 테스트도 돌린다."""
import io
import json
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT / "collector"))
import collect
import health
import psycopg


def bike(n, count="3"):
    return {"stationId": f"ST-{n}", "stationName": f"{n}번", "parkingBikeTotCnt": count,
            "rackTotCnt": "10", "stationLatitude": "37.5", "stationLongitude": "127.0"}


def lot(code, parked=5.0, live="1", at="2026-12-22 17:20:21"):
    return {"PKLT_CD": code, "PKLT_NM": code, "ADDR": "종로구", "TPKCT": 10.0, "PRK_STTS_YN": live,
            "NOW_PRK_VHCL_CNT": parked, "NOW_PRK_VHCL_UPDT_TM": at}


def gu_lot(code, name="구청", address="서울특별시 중구 신당동  9-1", total="10", free="4", sido="서울특별시"):
    return {"prk_center_id": code, "prk_plce_nm": name, "prk_plce_adres": address, "prk_plce_adres_sido": sido,
            "pkfc_ParkingLots_total": total, "pkfc_Available_ParkingLots_total": free}


def seoul_body(rows, code="INFO-000"):
    return json.dumps({"x": {"RESULT": {"CODE": code}, "row": rows}})


def kma_items():
    return [{"category": c, "fcstDate": "20261223", "fcstTime": t, "fcstValue": v}
            for t in ("0000", "0100") for c, v in (("TMP", "-3"), ("POP", "60"), ("PCP", "1mm 미만"))]


def kma_body(total=6):
    return json.dumps({"response": {"header": {"resultCode": "00"},
                                    "body": {"items": {"item": kma_items()}, "totalCount": total}}})


class ParseTest(unittest.TestCase):
    def setUp(self):
        for p in (patch.object(collect, "RETRY_WAIT", 0),
                  patch.dict(os.environ, SEOUL_API_KEY="secret-key", KMA_API_KEY="k")):
            p.start()
            self.addCleanup(p.stop)

    def test_empty_body_is_an_error(self):
        with self.assertRaisesRegex(collect.ApiError, "빈 응답"):
            collect.parse_seoul("")

    def test_xml_error_code(self):
        with self.assertRaisesRegex(collect.ApiError, "ERROR-335"):
            collect.parse_seoul("<RESULT><CODE>ERROR-335</CODE></RESULT>")

    def test_pages_until_short_page(self):
        bodies = [seoul_body([bike(1), bike(2)]), seoul_body([bike(3)])]
        with patch.object(collect, "PAGE", 2), patch("urllib.request.urlopen",
                side_effect=[io.BytesIO(b.encode()) for b in bodies]) as opened:
            self.assertEqual(len(collect.fetch_seoul("bikeList")), 3)
        self.assertTrue(opened.call_args.args[0].endswith("/bikeList/3/4/"))

    def test_retries_then_hides_key(self):
        with patch("urllib.request.urlopen", side_effect=OSError("http://x/secret-key/")) as opened:
            with self.assertRaises(collect.ApiError) as caught:
                collect.fetch_seoul("bikeList")
        self.assertEqual(opened.call_count, 3)
        self.assertNotIn("secret-key", str(caught.exception))

    def test_array_position_is_station_number(self):
        self.assertEqual(collect.bikes_to_array([bike(3, "7"), bike(1, "0")]), [0, None, 7])

    def test_only_live_parking(self):
        rows = [lot("a"), lot("b", live="0"), lot("c", at="")]
        self.assertEqual([r["PKLT_CD"] for r in collect.live_parking(rows)], ["a"])

    def test_new_lots_drops_only_the_same_lot(self):
        known = [("동대문 공영주차장(시)", "중구 신당동 251-7", 1090), ("세종로 공영주차장(시)", "종로구 세종로 80-1", 1260)]
        rows = [gu_lot("same_address", "을지로119안전센터", "서울특별시 중구 신당동  251-7", "1090"),
                gu_lot("same_name", "세종로", "서울특별시 종로구 세종대로 지하189", "1260"),
                gu_lot("tagged", "청계1(북) 공영주차장(시)"),
                gu_lot("other_city", sido="대구광역시"), gu_lot("no_city", sido=""),
                gu_lot("other_size", "세종로", total="40"), gu_lot("new")]
        self.assertEqual([r["prk_center_id"] for r in collect.new_lots(rows, known)], ["other_size", "new"])

    def test_kotsa_pages_and_errors(self):
        body = lambda *codes: json.dumps({"resultCode": "0", "totalCount": "3",
                                          "PrkRealtimeInfo": [gu_lot(c) for c in codes]}).encode()
        with patch.dict(os.environ, PARKING_API_KEY="k"), patch.object(collect, "PAGE", 2), \
                patch("urllib.request.urlopen", side_effect=[io.BytesIO(body("a", "b")), io.BytesIO(body("c"))]) as opened:
            self.assertEqual(len(collect.fetch_kotsa()), 3)
        self.assertIn("pageNo=2&", opened.call_args.args[0])
        for bad, message in (("<errMsg>NO_KEY</errMsg>", "NO_KEY"), (body().decode(), "빈 페이지")):
            with self.assertRaisesRegex(collect.ApiError, message):
                collect.parse_kotsa(bad)

    def test_latest_issue(self):
        for now, expected in (("12-22 17:14", "12-22 14"), ("12-22 17:15", "12-22 17"),
                              ("12-22 01:00", "12-21 23"), ("12-22 02:20", "12-22 02")):
            got = collect.latest_issue(collect.parse_kst("2026-" + now, "%Y-%m-%d %H:%M"))
            self.assertEqual(got.strftime("%m-%d %H"), expected, now)

    def test_forecast(self):
        rows = collect.forecast_rows(collect.parse_kma(kma_body()))
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0][0].astimezone(timezone.utc).strftime("%d %H"), "22 15")
        self.assertEqual((rows[0][1], rows[0][3], rows[0][7]), ("-3", None, "1mm 미만"))
        with self.assertRaisesRegex(collect.ApiError, "일부"):
            collect.parse_kma(kma_body(total=7))


@unittest.skipUnless(os.environ.get("TEST_DATABASE_URL"), "TEST_DATABASE_URL 없음")
class DbTest(unittest.TestCase):
    def setUp(self):
        self.conn = psycopg.connect(os.environ["TEST_DATABASE_URL"], autocommit=True)
        self.addCleanup(self.conn.close)
        self.conn.execute("create schema collect_test")
        self.addCleanup(self.conn.execute, "drop schema collect_test cascade")
        self.conn.execute("set search_path to collect_test")
        self.conn.execute((ROOT / "sql/schema.sql").read_text(encoding="utf-8"))

    def one(self, sql):
        return self.conn.execute(sql).fetchone()

    def test_same_slot_twice_keeps_one_row(self):
        now = datetime(2026, 12, 22, 8, 18, tzinfo=timezone.utc)
        for minutes, count in ((0, "3"), (6, "4")):
            with patch.object(collect, "fetch_seoul", return_value=[bike(1, count), bike(3)]):
                collect.collect_bike(self.conn, now + timedelta(minutes=minutes))
        rows = self.conn.execute("select station_id, bikes from bike_status order by 1").fetchall()
        self.assertEqual(rows, [("ST-1", 4), ("ST-3", 3)])
        self.assertEqual(self.one("select slot_at from bike_snapshot")[0], now.replace(minute=15))

    def test_parking_same_measured_at(self):
        for parked in (5.0, 6.0):
            with patch.object(collect, "fetch_seoul", return_value=[lot("a", parked)]):
                collect.collect_parking(self.conn, None)
        self.assertEqual(self.one("select count(*), max(parked) from parking_status"), (1, 6))
        self.assertEqual(self.one("select measured_at from parking_status")[0],
                         datetime(2026, 12, 22, 8, 20, 21, tzinfo=timezone.utc))

    def test_district_parking_is_stored_next_to_city_parking(self):
        now = datetime(2026, 12, 22, 8, 18, tzinfo=timezone.utc)
        with patch.object(collect, "fetch_seoul", return_value=[lot("a")]):
            collect.collect_parking(self.conn, None)
        for free in ("4", "3"):
            with patch.object(collect, "fetch_kotsa", return_value=[gu_lot("dup", "a"), gu_lot("b", free=free)]):
                self.assertEqual(collect.collect_parking_gu(self.conn, now), 1)
        self.assertEqual(self.conn.execute("select lot_id, source from parking_lot order by 1").fetchall(),
                         [("a", "seoul"), ("b", "kotsa")])
        self.assertEqual(self.one("select count(*), max(parked), max(measured_at) from parking_status where lot_id = 'b'"),
                         (1, 7, now.replace(minute=15)))

    def test_schema_upgrades_existing_database(self):
        self.conn.execute("alter table parking_lot drop column source")
        self.conn.execute("insert into parking_lot values ('old', 'x', null, null)")
        self.conn.execute((ROOT / "sql/schema.sql").read_text(encoding="utf-8"))
        self.assertEqual(self.one("select source from parking_lot")[0], "seoul")

    def test_forecast_fetched_once_per_issue(self):
        now = datetime(2026, 12, 22, 8, 30, tzinfo=timezone.utc)
        with patch.dict(os.environ, KMA_API_KEY="k"), \
                patch.object(collect, "fetch", return_value=kma_items()) as fetched:
            self.assertEqual(collect.collect_forecast(self.conn, now), 2)
            self.assertIsNone(collect.collect_forecast(self.conn, now))
        self.assertEqual(fetched.call_count, 1)

    def test_failure_rolls_back_and_alerts_once(self):
        def broken(conn, now):
            conn.execute("insert into parking_lot values ('half', 'x', null, null)")
            raise collect.ApiError("빈 응답")
        self.assertEqual([collect.run(self.conn, "bike", broken) for _ in range(4)],
                         [False, False, True, False])
        self.assertEqual(self.one("select count(*) from parking_lot")[0], 0)
        self.assertEqual(self.one("select count(*) from collection_run where not ok and error = '빈 응답'")[0], 4)

    def test_health_and_gap_query(self):
        self.conn.execute("""insert into collection_run (source, started_at, ok) values
            ('bike', now() - interval '27 minutes', true), ('bike', now() - interval '1 minute', true),
            ('parking', now() - interval '3 hours', true), ('parking_gu', now(), true), ('forecast', now(), true)""")
        self.assertEqual(health.find_problems(self.conn, 10**6), ["parking 수집이 2시간 넘게 멈춤"])
        self.assertIn("DB 용량이 70%를 넘음", health.find_problems(self.conn, 1))
        gaps = self.conn.execute((ROOT / "sql/gaps.sql").read_text(encoding="utf-8").split(";")[0]).fetchall()
        self.assertEqual(sorted(g[0] for g in gaps), ["bike", "parking"])


if __name__ == "__main__":
    unittest.main()
