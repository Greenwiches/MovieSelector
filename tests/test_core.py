"""核心模块与 Web 应用单元测试（离线可跑）。"""

from __future__ import annotations

import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

import openpyxl

PROJECT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_DIR))

from app import create_app
from app_service import ImaxAppService
from cinema_specs import compute_screen_envelope, load_cinema_specs, save_user_spec_override
from coord_utils import (
    DEFAULT_SHP_PATH,
    bd09_to_gcj02,
    gcj02_to_bd09,
    gcj02_to_wgs84,
    haversine_m,
    load_imax_cinemas_from_shp,
    wgs84_to_gcj02,
)
from font_decoder import StoneFontDecoder
from maoyan_crawler import RiskControlError, match_shp_to_maoyan
from transit_router import TransitRouter, _parse_amap_transit, _parse_baidu_transit


class TestCoordUtils(unittest.TestCase):
    def test_wgs84_gcj02_roundtrip(self) -> None:
        pts = [(113.3688, 23.0445), (113.32712, 23.132975), (113.593708, 23.529339)]
        for lon, lat in pts:
            g_lon, g_lat = wgs84_to_gcj02(lon, lat)
            w_lon, w_lat = gcj02_to_wgs84(g_lon, g_lat)
            self.assertLess(haversine_m(lon, lat, w_lon, w_lat), 1.0)
            shift = haversine_m(lon, lat, g_lon, g_lat)
            self.assertTrue(200.0 < shift < 800.0, f"Unexpected shift: {shift}")

    def test_gcj02_bd09_roundtrip(self) -> None:
        lon, lat = 113.3688, 23.0445
        b_lon, b_lat = gcj02_to_bd09(lon, lat)
        g_lon, g_lat = bd09_to_gcj02(b_lon, b_lat)
        self.assertLess(haversine_m(lon, lat, g_lon, g_lat), 1.0)

    def test_load_shp_auto_correction(self) -> None:
        cinemas = load_imax_cinemas_from_shp(DEFAULT_SHP_PATH, coord_mode="auto")
        self.assertEqual(len(cinemas), 32)
        wgs_rows = {c["row_index"] for c in cinemas if c["coord_note"] == "shp_geom(WGS84->GCJ02)"}
        gcj_rows = {c["row_index"] for c in cinemas if c["coord_note"] == "shp_geom(GCJ02)"}
        self.assertEqual(wgs_rows, {0, 1, 2, 3, 4, 5, 7})
        self.assertEqual(len(gcj_rows), 25)


class TestFontDecoder(unittest.TestCase):
    def test_decode_price_html(self) -> None:
        dec = StoneFontDecoder()
        cmap = {0xE111: "1", 0xE222: "2", 0xE999: "9"}
        html_str = '<span class="stonefont">¥&#xe111;&#xe111;&#xe222;.&#xe999;</span>'
        self.assertAlmostEqual(dec.decode_price_html(html_str, cmap), 112.9)
        self.assertAlmostEqual(dec.decode_price_html("100.9", cmap), 100.9)
        self.assertIsNone(dec.decode_price_html('<span class="stonefont">&#xFFFF;</span>', cmap))


class TestCinemaMatching(unittest.TestCase):
    def test_known_edge_cases(self) -> None:
        fake_maoyan = [
            {"id": 26277, "nm": "金逸影城（白云万象汇IMAX店）"},
            {"id": 13388, "nm": "万达影城（萝岗万达广场IMAX店）"},
            {"id": 36068, "nm": "万达影城（广州黄埔南岗IMAX店）"},
            {"id": 16407, "nm": "百丽宫IMAX影城（猎德igc店）"},
        ]
        m1, _, _ = match_shp_to_maoyan("广州金逸影城(百信西区IMAX店)", fake_maoyan)
        m2, _, _ = match_shp_to_maoyan("广州万达影城(南岗万达广场店)", fake_maoyan)
        m3, _, _ = match_shp_to_maoyan("广州百丽言影城(IMAX猎德igc店)", fake_maoyan)
        self.assertEqual(m1["id"], 26277)
        self.assertEqual(m2["id"], 36068)
        self.assertEqual(m3["id"], 16407)


class TestCinemaSpecs(unittest.TestCase):
    def test_all_32_specs_loaded_and_override(self) -> None:
        cinemas = load_imax_cinemas_from_shp(DEFAULT_SHP_PATH, coord_mode="auto")
        specs = load_cinema_specs()
        self.assertEqual(len(specs), 32)
        for c in cinemas:
            self.assertIn(c["shp_name"], specs)
        with_dims = [k for k, v in specs.items() if v.get("width_m") and v.get("height_m")]
        missing_dims = [k for k, v in specs.items() if not v.get("width_m") or not v.get("height_m")]
        self.assertEqual(len(with_dims), 31)
        self.assertEqual(missing_dims, ["广州万达影城(亚运城广场店)"])

        # 验证用户覆盖持久化并自动计算面积与比例
        with tempfile.TemporaryDirectory() as td:
            ov_path = Path(td) / "user_specs_override.json"
            save_user_spec_override(
                "广州万达影城(亚运城广场店)",
                {"width_m": 20.0, "height_m": 10.5, "tier": "LASER_XT"},
                override_path=ov_path,
            )
            merged = load_cinema_specs(override_path=ov_path)
            target = merged["广州万达影城(亚运城广场店)"]
            self.assertTrue(target["user_edited"])
            self.assertEqual(target["area_m2"], 210.0)
            self.assertEqual(target["aspect_ratio"], "1.90:1")
            self.assertEqual(target["tier"], "LASER_XT")

    def test_envelope_and_fallback_json(self) -> None:
        specs = load_cinema_specs()
        env = compute_screen_envelope(specs)
        self.assertEqual(env["envelope_width_m"], 23.55)
        self.assertEqual(env["envelope_height_m"], 12.50)
        self.assertEqual(env["ranked_total"], 31)
        self.assertEqual(env["max_area_m2"], 289.90)
        self.assertEqual(env["min_area_m2"], 107.08)

        # 模拟 Shapefile 不存在时自动回退内置 JSON 且纠偏一致
        direct = load_imax_cinemas_from_shp(DEFAULT_SHP_PATH, coord_mode="auto")
        fb = load_imax_cinemas_from_shp(r"Z:\nonexistent\missing.shp", coord_mode="auto")
        self.assertEqual(len(fb), 32)
        for a, b in zip(direct, fb):
            self.assertEqual(a["shp_name"], b["shp_name"])
            self.assertEqual(a["coord_note"], b["coord_note"])
            self.assertAlmostEqual(a["gcj_lon"], b["gcj_lon"], places=6)
            self.assertAlmostEqual(a["gcj_lat"], b["gcj_lat"], places=6)


class TestTransitRouter(unittest.TestCase):
    def test_amap_picks_shortest_duration_and_cache(self) -> None:
        sample_amap = {
            "status": "1",
            "info": "OK",
            "route": {
                "transits": [
                    {
                        "distance": "12000",
                        "duration": "3000",  # 50min，较慢但排第一
                        "cost": "4.0",
                        "walking_distance": "600",
                        "segments": [{"bus": {"buslines": [{"name": "慢线公交", "departure_stop": {"name": "A"}, "arrival_stop": {"name": "B"}}]}}],
                    },
                    {
                        "distance": "12450",
                        "duration": "2100",  # 35min，最短！
                        "cost": "5.0",
                        "walking_distance": "820",
                        "segments": [
                            {"walking": {"distance": "350"}},
                            {
                                "bus": {
                                    "buslines": [
                                        {
                                            "name": "地铁4号线(南沙客运港--黄村)",
                                            "departure_stop": {"name": "大学城北"},
                                            "arrival_stop": {"name": "万胜围"},
                                        }
                                    ]
                                }
                            },
                            {"walking": {"distance": "470"}},
                        ],
                    },
                ]
            },
        }
        parsed = _parse_amap_transit(sample_amap)
        self.assertEqual(parsed["duration_s"], 2100)
        self.assertEqual(parsed["distance_m"], 12450)
        self.assertEqual(parsed["cost_yuan"], 5.0)
        self.assertEqual(parsed["walking_m"], 820)
        self.assertEqual(parsed["candidate_count"], 2)
        self.assertEqual(parsed["transfer_count"], 0)
        self.assertIn("地铁4号线(大学城北-万胜围)", parsed["route_summary"])

        with tempfile.TemporaryDirectory() as td:
            cache_file = Path(td) / "cache.json"
            mock_sess = MagicMock()
            mock_resp = MagicMock()
            mock_resp.json.return_value = sample_amap
            mock_sess.get.return_value = mock_resp

            router = TransitRouter(
                provider="amap",
                api_key="test-amap-key",
                cache_path=cache_file,
                min_interval_s=0,
                session=mock_sess,
            )
            # 未命中时零 API 查询必须返回 None 且不发起请求
            self.assertIsNone(router.get_cached_transit((113.3688, 23.0445), (113.382445, 23.097072)))
            self.assertEqual(mock_sess.get.call_count, 0)

            res1 = router.plan_transit((113.3688, 23.0445), (113.382445, 23.097072), target_date="2026-12-28")
            self.assertEqual(res1["transit_km"], 12.45)
            self.assertEqual(res1["transit_min"], 35.0)
            self.assertFalse(res1["cached"])
            called_params = mock_sess.get.call_args.kwargs["params"]
            self.assertEqual(called_params["origin"], "113.368800,23.044500")
            self.assertEqual(called_params["destination"], "113.382445,23.097072")

            # 第二次命中缓存
            res2 = router.plan_transit((113.3688, 23.0445), (113.382445, 23.097072), target_date="2026-12-28")
            self.assertEqual(mock_sess.get.call_count, 1)
            self.assertTrue(res2["cached"])
            self.assertEqual(res2["transit_min"], 35.0)

    def test_baidu_picks_shortest_and_default_strategy_4(self) -> None:
        sample_baidu = {
            "status": 0,
            "result": {
                "routes": [
                    {
                        "distance": 13500,
                        "duration": 3300,  # 55min
                        "price": 4,
                        "steps": [[{"vehicle_info": {"type": 5}, "distance": 400}]],
                    },
                    {
                        "distance": 13100,
                        "duration": 2400,  # 40min 最短
                        "price": 5,
                        "steps": [
                            [{"vehicle_info": {"type": 5}, "distance": 400}],
                            [
                                {
                                    "vehicle_info": {
                                        "type": 3,
                                        "detail": {
                                            "name": "地铁4号线(南沙客运港-黄村)",
                                            "on_station": "大学城北",
                                            "off_station": "万胜围",
                                        },
                                    },
                                    "distance": 12200,
                                }
                            ],
                            [{"vehicle_info": {"type": 5}, "distance": 500}],
                        ],
                    },
                ]
            },
        }
        parsed = _parse_baidu_transit(sample_baidu)
        self.assertEqual(parsed["duration_s"], 2400)
        self.assertEqual(parsed["candidate_count"], 2)
        self.assertIn("地铁4号线(大学城北-万胜围)", parsed["route_summary"])

        with tempfile.TemporaryDirectory() as td:
            mock_sess = MagicMock()
            mock_resp = MagicMock()
            mock_resp.json.return_value = sample_baidu
            mock_sess.get.return_value = mock_resp

            router = TransitRouter(
                provider="baidu",
                api_key="test-baidu-ak",
                cache_path=Path(td) / "bcache.json",
                min_interval_s=0,
                session=mock_sess,
            )
            self.assertEqual(router.strategy, "4")
            res = router.plan_transit((113.3688, 23.0445), (113.382445, 23.097072))
            self.assertEqual(res["transit_min"], 40.0)
            called_params = mock_sess.get.call_args.kwargs["params"]
            self.assertEqual(called_params["origin"], "23.044500,113.368800")
            self.assertEqual(called_params["destination"], "23.097072,113.382445")
            self.assertEqual(called_params["coord_type"], "gcj02")
            self.assertEqual(called_params["tactics_incity"], "4")

    def test_amap_origin_v5_and_html_fallback(self) -> None:
        # 1. 验证优先调用高德 v5/place/text 并写入 origin_cache.json
        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            mock_sess = MagicMock()
            r_v5 = MagicMock()
            r_v5.json.return_value = {
                "status": "1",
                "info": "OK",
                "pois": [{"name": "广州大学大学城校区生活区", "location": "113.375652,23.041667"}],
            }
            mock_sess.get.return_value = r_v5

            router = TransitRouter(
                provider="amap",
                api_key="test-key",
                cache_path=tdir / "transit_cache.json",
                origin_cache_path=tdir / "origin_cache.json",
                min_interval_s=0,
                session=mock_sess,
            )
            lonlat, label = router.resolve_origin("广州大学生活区")
            self.assertIn("v5/place/text", mock_sess.get.call_args.args[0])
            self.assertEqual(lonlat, (113.375652, 23.041667))
            self.assertIn("广州大学大学城校区生活区", label)
            self.assertTrue((tdir / "origin_cache.json").exists())

            # 第二次命中缓存，不再请求网络
            lonlat2, _ = router.resolve_origin("广州大学生活区")
            self.assertEqual(lonlat2, lonlat)
            self.assertEqual(mock_sess.get.call_count, 1)

        # 2. 模拟首个接口返回 HTML 拦截页，验证不崩溃且自动回退 v3/geocode/geo
        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            mock_sess = MagicMock()
            r_html = MagicMock()
            r_html.status_code = 200
            r_html.headers = {"Content-Type": "text/html;charset=UTF-8"}
            r_html.text = "\r\n<a id='a-link' href='https://bixi.alicdn.com/punish'></a>"
            r_html.json.side_effect = ValueError("Expecting value: line 2 column 1 (char 2)")

            r_geo = MagicMock()
            r_geo.json.return_value = {
                "status": "1",
                "geocodes": [{"formatted_address": "广东省广州市番禺区广州大学(大学城校区)生活区", "location": "113.375652,23.041667"}],
            }
            mock_sess.get.side_effect = [r_html, r_geo]

            router = TransitRouter(
                provider="amap",
                api_key="test-key",
                cache_path=tdir / "transit_cache.json",
                origin_cache_path=tdir / "origin_cache.json",
                min_interval_s=0,
                session=mock_sess,
            )
            lonlat, label = router.resolve_origin("广州大学生活区")
            self.assertEqual(mock_sess.get.call_count, 2)
            self.assertIn("v3/geocode/geo", mock_sess.get.call_args.args[0])
            self.assertEqual(lonlat, (113.375652, 23.041667))
            self.assertIn("高德Geo", label)

    def test_amap_qps_limit_auto_backoff_retry(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            mock_sess = MagicMock()
            r_limit = MagicMock()
            r_limit.json.return_value = {
                "status": "0",
                "info": "CUQPS_HAS_EXCEEDED_THE_LIMIT",
                "infocode": "10021",
            }
            r_ok = MagicMock()
            r_ok.json.return_value = {
                "status": "1",
                "info": "OK",
                "route": {
                    "transits": [
                        {
                            "distance": "9500",
                            "duration": "1800",
                            "cost": "4.0",
                            "walking_distance": "400",
                            "segments": [],
                        }
                    ]
                },
            }
            mock_sess.get.side_effect = [r_limit, r_limit, r_ok]

            router = TransitRouter(
                provider="amap",
                api_key="test-key",
                cache_path=tdir / "transit_cache.json",
                origin_cache_path=tdir / "origin_cache.json",
                min_interval_s=0.0,
                retry_backoffs=(0.0, 0.0, 0.0),
                session=mock_sess,
            )
            res = router.plan_transit((113.375652, 23.041667), (113.382445, 23.097072))
            self.assertEqual(mock_sess.get.call_count, 3)
            self.assertEqual(res["transit_min"], 30.0)
            self.assertEqual(res["transit_km"], 9.5)
            # 两次触发限流后，请求间隔应自适应增大（0.0 -> 0.3 -> 0.6）
            self.assertGreater(router.min_interval_s, 0.0)
            self.assertAlmostEqual(router.min_interval_s, 0.6, places=2)

    def test_no_key_degradation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            router = TransitRouter(provider="amap", api_key="", cache_path=Path(td) / "empty.json")
            origin, label = router.resolve_origin("广州大学生活区")
            self.assertIn("内置默认坐标", label)
            res = router.plan_transit(origin, (113.382445, 23.097072))
            self.assertEqual(res["provider"], "straight_only")
            self.assertIsNone(res["transit_km"])
            self.assertGreater(res["straight_km"], 5.0)


class TestFlaskApp(unittest.TestCase):
    def test_api_endpoints_offline(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            svc = ImaxAppService(
                env_path=tdir / ".env",
                price_cache_path=tdir / "price_cache.json",
                transit_cache_path=tdir / "transit_cache.json",
                origin_cache_path=tdir / "origin_cache.json",
                override_path=tdir / "user_specs_override.json",
            )
            client = create_app(service=svc).test_client()

            r_home = client.get("/")
            self.assertEqual(r_home.status_code, 200)
            self.assertIn("广州 IMAX 选厅助手", r_home.get_data(as_text=True))

            r_boot = client.get("/api/bootstrap")
            self.assertEqual(r_boot.status_code, 200)
            self.assertEqual(r_boot.get_json()["transit_cache_stats"]["total"], 32)

            r_board = client.get("/api/board")
            self.assertEqual(r_board.status_code, 200)
            board = r_board.get_json()
            self.assertEqual(len(board["cinemas"]), 32)
            self.assertEqual(board["reference_screen"]["envelope_height_m"], 12.50)

            by_name = {c["shp_name"]: c for c in board["cinemas"]}
            self.assertEqual(by_name["广州美亚影城(云门店)"]["size_rank"], 1)
            self.assertEqual(by_name["广州万达影城(万胜围店)"]["size_rank"], 2)
            self.assertEqual(by_name["广州金逸影城(太阳城IMAX店)"]["size_rank"], 31)
            self.assertIsNone(by_name["广州万达影城(亚运城广场店)"]["size_rank"])
            # 三家 230.82 m² 应并列第 10 名
            for tied_nm in ("广州金逸影城(从化远达汇聚IMAX店)", "广州横店电影城(荔湾健康港店)", "广州万达影城(番禺万达广场店)"):
                self.assertEqual(by_name[tied_nm]["size_rank"], 10)
                self.assertTrue(by_name[tied_nm]["size_rank_tied"])
            self.assertEqual(by_name["广州金逸影城(百信西区IMAX店)"]["size_rank"], 13)

            r_spec = client.post(
                "/api/specs",
                json={"shp_name": "广州万达影城(亚运城广场店)", "width_m": 19.5, "height_m": 10.2, "tier": "XENON"},
            )
            self.assertEqual(r_spec.status_code, 200)
            self.assertEqual(r_spec.get_json()["spec"]["area_m2"], 198.9)

            r_xlsx = client.get("/api/export?format=xlsx")
            self.assertEqual(r_xlsx.status_code, 200)
            wb = openpyxl.load_workbook(io.BytesIO(r_xlsx.data), read_only=True)
            self.assertEqual(wb.sheetnames, ["影院汇总对比", "IMAX场次明细"])
            wb.close()

            r_csv = client.get("/api/export?format=csv")
            self.assertEqual(r_csv.status_code, 200)
            csv_txt = r_csv.data.decode("utf-8-sig")
            self.assertIn("影院名称(SHP)", csv_txt)
            self.assertIn("银幕尺寸排名", csv_txt)
            # 前面 POST /api/specs 已为亚运城补充尺寸，因此动态有效总数变为 32
            self.assertIn("#10(并列) / 32", csv_txt)

    def test_incremental_save_and_single_cinema_refresh(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            price_file = tdir / "price_cache.json"
            svc = ImaxAppService(
                env_path=tdir / ".env",
                price_cache_path=price_file,
                transit_cache_path=tdir / "transit_cache.json",
                origin_cache_path=tdir / "origin_cache.json",
                override_path=tdir / "user_specs_override.json",
            )

            # 1. 第 1 家成功、第 2 家触发风控 -> 断言第 1 家已立即落盘保存
            mock_crawler = MagicMock()
            mock_crawler.fetch_cinema_imax_shows.side_effect = [
                {
                    "cinema_id": 26972,
                    "maoyan_name": "美亚IMAX激光影城（云门店）",
                    "maoyan_addr": "白云区",
                    "maoyan_lng": 113.29,
                    "maoyan_lat": 23.23,
                    "available_dates": ["2026-12-31"],
                    "imax_shows": [{"hall": "IMAX厅(激光)", "show_date": "2026-12-31", "show_time": "14:00", "lang": "英语", "version": "IMAX2D", "sell_price": 120.0, "vip_price": 108.0, "extra_desc": ""}],
                    "imax_show_count": 1,
                    "imax_min_price": 120.0,
                    "imax_max_price": 120.0,
                    "imax_avg_price": 120.0,
                    "imax_min_vip_price": 108.0,
                    "show_times_summary": "14:00(¥120.0)",
                },
                RiskControlError("猫眼返回了人机验证页"),
            ]
            with self.assertRaises(RiskControlError):
                svc.crawl_prices_sync(1503101, "沙丘3", "2026-12-31", crawler=mock_crawler)

            self.assertTrue(price_file.exists())
            saved = svc.list_cached_movies()
            self.assertEqual(len(saved), 1)
            self.assertEqual(saved[0]["cinema_count"], 1)
            self.assertEqual(saved[0]["with_shows_count"], 1)
            # 内置 32 家精确 ID 后，不应再额外请求 cinemaList
            mock_crawler.fetch_gz_imax_cinemas.assert_not_called()

            # 2. 单家按需刷新 API
            mock_single = MagicMock()
            mock_single.fetch_cinema_imax_shows.return_value = {
                "cinema_id": 16769,
                "maoyan_name": "万达影城（万胜围IMAX店）",
                "maoyan_addr": "海珠区",
                "maoyan_lng": 113.38,
                "maoyan_lat": 23.09,
                "available_dates": ["2026-12-31"],
                "imax_shows": [],
                "imax_show_count": 0,
                "imax_min_price": None,
                "imax_max_price": None,
                "imax_avg_price": None,
                "imax_min_vip_price": None,
                "show_times_summary": "2026-12-31 无排片",
            }
            res = svc.crawl_single_cinema_price(
                "广州万达影城(万胜围店)", 1503101, "沙丘3", "2026-12-31", crawler=mock_single
            )
            self.assertEqual(res["cinema_id"], 16769)
            self.assertEqual(svc.list_cached_movies()[0]["cinema_count"], 2)

            # 3. Flask 接口在风控时返回 HTTP 429
            from unittest.mock import patch
            client = create_app(service=svc).test_client()
            with patch.object(svc, "crawl_single_cinema_price", side_effect=RiskControlError("触发验证")):
                r = client.post(
                    "/api/crawl-cinema",
                    json={"shp_name": "广州万达影城(万胜围店)", "movie_id": 1503101, "movie_name": "沙丘3", "date": "2026-12-31"},
                )
                self.assertEqual(r.status_code, 429)
                self.assertIn("触发验证", r.get_json()["error"])


if __name__ == "__main__":
    unittest.main()
