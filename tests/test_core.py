"""核心模块单元测试（离线可跑）。"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

PROJECT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_DIR))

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
from maoyan_crawler import match_shp_to_maoyan
from transit_router import TransitRouter, _parse_amap_transit, _parse_baidu_transit


class TestCoordUtils(unittest.TestCase):
    def test_wgs84_gcj02_roundtrip(self) -> None:
        pts = [(113.3688, 23.0445), (113.32712, 23.132975), (113.593708, 23.529339)]
        for lon, lat in pts:
            g_lon, g_lat = wgs84_to_gcj02(lon, lat)
            w_lon, w_lat = gcj02_to_wgs84(g_lon, g_lat)
            self.assertLess(haversine_m(lon, lat, w_lon, w_lat), 1.0)
            # 广州地区偏移应在数百米量级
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
        # 实测核查：行 0~5 和行 7 为人工纠偏后的 WGS84，其余继承自 GCJ-02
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
        self.assertEqual(m2["id"], 36068)  # 不得误配萝岗 13388
        self.assertEqual(m3["id"], 16407)


class TestTransitRouter(unittest.TestCase):
    def test_amap_parse_and_coord_order_and_cache(self) -> None:
        sample_amap = {
            "status": "1",
            "info": "OK",
            "route": {
                "transits": [
                    {
                        "distance": "12450",
                        "duration": "2460",
                        "cost": "4.0",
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
                    }
                ]
            },
        }
        parsed = _parse_amap_transit(sample_amap)
        self.assertEqual(parsed["distance_m"], 12450)
        self.assertEqual(parsed["duration_s"], 2460)
        self.assertEqual(parsed["cost_yuan"], 4.0)
        self.assertEqual(parsed["walking_m"], 820)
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
            res1 = router.plan_transit((113.3688, 23.0445), (113.382445, 23.097072), target_date="2026-12-28")
            self.assertEqual(res1["transit_km"], 12.45)
            self.assertEqual(res1["transit_min"], 41.0)
            self.assertEqual(res1["transit_cost_yuan"], 4.0)
            # 断言高德参数为 经度,纬度
            called_params = mock_sess.get.call_args.kwargs["params"]
            self.assertEqual(called_params["origin"], "113.368800,23.044500")
            self.assertEqual(called_params["destination"], "113.382445,23.097072")

            # 第二次命中缓存，不再发起网络请求
            res2 = router.plan_transit((113.3688, 23.0445), (113.382445, 23.097072), target_date="2026-12-28")
            self.assertEqual(mock_sess.get.call_count, 1)
            self.assertEqual(res2["transit_km"], 12.45)

    def test_baidu_parse_and_coord_order(self) -> None:
        sample_baidu = {
            "status": 0,
            "result": {
                "routes": [
                    {
                        "distance": 13100,
                        "duration": 2700,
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
                    }
                ]
            },
        }
        parsed = _parse_baidu_transit(sample_baidu)
        self.assertEqual(parsed["distance_m"], 13100)
        self.assertEqual(parsed["duration_s"], 2700)
        self.assertEqual(parsed["cost_yuan"], 5.0)
        self.assertEqual(parsed["walking_m"], 900)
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
            res = router.plan_transit((113.3688, 23.0445), (113.382445, 23.097072))
            self.assertEqual(res["transit_km"], 13.1)
            self.assertEqual(res["transit_min"], 45.0)
            # 断言百度参数为 纬度,经度 且声明 coord_type=gcj02
            called_params = mock_sess.get.call_args.kwargs["params"]
            self.assertEqual(called_params["origin"], "23.044500,113.368800")
            self.assertEqual(called_params["destination"], "23.097072,113.382445")
            self.assertEqual(called_params["coord_type"], "gcj02")

    def test_no_key_degradation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            router = TransitRouter(provider="amap", api_key="", cache_path=Path(td) / "empty.json")
            origin, label = router.resolve_origin("广州大学生活区")
            self.assertIn("内置默认坐标", label)
            res = router.plan_transit(origin, (113.382445, 23.097072))
            self.assertEqual(res["provider"], "straight_only")
            self.assertIsNone(res["transit_km"])
            self.assertGreater(res["straight_km"], 5.0)


if __name__ == "__main__":
    unittest.main()
