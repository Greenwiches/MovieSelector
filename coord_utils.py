"""坐标系转换、测地距离计算及广州 IMAX 影院 Shapefile 读取纠偏工具。

说明：
- 原始 Shapefile (`广州市IMAX影院经纬度.shp`) 的 .prj 声明为 WGS84，但实测记录混杂：
  行 0~5 与行 7 的 geometry 经人工在 WGS84 底图下纠偏移动（与原 CSV 字段 Field3/Field4 相差 > 100m）；
  其余记录直接继承了高德/国内 GCJ-02 坐标。
- 高德 Web 服务 API 使用 GCJ-02；百度 API 通过 `coord_type="gcj02"` 亦直接接收 GCJ-02。
"""

from __future__ import annotations

import math
import os
from pathlib import Path
from typing import Any

# 默认使用项目内置 32 家广州 IMAX 影院 JSON；如需读取自定义 Shapefile，可传入 --shp 或设置 IMAX_SHP_PATH
_ENV_SHP = os.environ.get("IMAX_SHP_PATH", "").strip()
DEFAULT_SHP_PATH = Path(_ENV_SHP) if _ENV_SHP else Path("")
DEFAULT_FALLBACK_JSON_PATH = (
    Path(__file__).resolve().parent / "data" / "gz_imax_cinemas_fallback.json"
)

# WGS84 椭球常数（火星坐标系标准参数）
_PI = math.pi
_A = 6378245.0
_EE = 0.00669342162296594323
_X_PI = _PI * 3000.0 / 180.0
_EARTH_RADIUS_M = 6371000.0


def _out_of_china(lon: float, lat: float) -> bool:
    """判断经纬度是否位于中国境外（粗略矩形边界）。"""
    return not (73.66 < lon < 135.05 and 3.86 < lat < 53.55)


def _transform_lat(lon: float, lat: float) -> float:
    ret = (
        -100.0
        + 2.0 * lon
        + 3.0 * lat
        + 0.2 * lat * lat
        + 0.1 * lon * lat
        + 0.2 * math.sqrt(abs(lon))
    )
    ret += (20.0 * math.sin(6.0 * lon * _PI) + 20.0 * math.sin(2.0 * lon * _PI)) * 2.0 / 3.0
    ret += (20.0 * math.sin(lat * _PI) + 40.0 * math.sin(lat / 3.0 * _PI)) * 2.0 / 3.0
    ret += (160.0 * math.sin(lat / 12.0 * _PI) + 320.0 * math.sin(lat * _PI / 30.0)) * 2.0 / 3.0
    return ret


def _transform_lon(lon: float, lat: float) -> float:
    ret = (
        300.0
        + lon
        + 2.0 * lat
        + 0.1 * lon * lon
        + 0.1 * lon * lat
        + 0.1 * math.sqrt(abs(lon))
    )
    ret += (20.0 * math.sin(6.0 * lon * _PI) + 20.0 * math.sin(2.0 * lon * _PI)) * 2.0 / 3.0
    ret += (20.0 * math.sin(lon * _PI) + 40.0 * math.sin(lon / 3.0 * _PI)) * 2.0 / 3.0
    ret += (150.0 * math.sin(lon / 12.0 * _PI) + 300.0 * math.sin(lon / 30.0 * _PI)) * 2.0 / 3.0
    return ret


def wgs84_to_gcj02(lon: float, lat: float) -> tuple[float, float]:
    """将 WGS84 坐标转换为 GCJ-02（火星坐标）。"""
    if _out_of_china(lon, lat):
        return lon, lat
    dlat = _transform_lat(lon - 105.0, lat - 35.0)
    dlon = _transform_lon(lon - 105.0, lat - 35.0)
    radlat = lat / 180.0 * _PI
    magic = math.sin(radlat)
    magic = 1.0 - _EE * magic * magic
    sqrtmagic = math.sqrt(magic)
    dlat = (dlat * 180.0) / ((_A * (1.0 - _EE)) / (magic * sqrtmagic) * _PI)
    dlon = (dlon * 180.0) / (_A / sqrtmagic * math.cos(radlat) * _PI)
    return lon + dlon, lat + dlat


def gcj02_to_wgs84(lon: float, lat: float) -> tuple[float, float]:
    """将 GCJ-02 坐标转换为 WGS84 坐标（迭代法保证亚米级精度）。"""
    if _out_of_china(lon, lat):
        return lon, lat
    # 两次不动点迭代可使往返误差 < 0.01 m
    w_lon, w_lat = lon, lat
    for _ in range(3):
        g_lon, g_lat = wgs84_to_gcj02(w_lon, w_lat)
        w_lon += lon - g_lon
        w_lat += lat - g_lat
    return w_lon, w_lat


def gcj02_to_bd09(lon: float, lat: float) -> tuple[float, float]:
    """将 GCJ-02 坐标转换为 BD-09（百度坐标）。"""
    z = math.sqrt(lon * lon + lat * lat) + 0.00002 * math.sin(lat * _X_PI)
    theta = math.atan2(lat, lon) + 0.000003 * math.cos(lon * _X_PI)
    bd_lon = z * math.cos(theta) + 0.0065
    bd_lat = z * math.sin(theta) + 0.006
    return bd_lon, bd_lat


def bd09_to_gcj02(lon: float, lat: float) -> tuple[float, float]:
    """将 BD-09（百度坐标）转换为 GCJ-02 坐标。"""
    x = lon - 0.0065
    y = lat - 0.006
    z = math.sqrt(x * x + y * y) - 0.00002 * math.sin(y * _X_PI)
    theta = math.atan2(y, x) - 0.000003 * math.cos(x * _X_PI)
    gg_lon = z * math.cos(theta)
    gg_lat = z * math.sin(theta)
    return gg_lon, gg_lat


def haversine_m(lon1: float, lat1: float, lon2: float, lat2: float) -> float:
    """计算两点之间的球面直线距离（单位：米）。"""
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlam = math.radians(lon2 - lon1)
    a = (
        math.sin(dphi / 2.0) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(dlam / 2.0) ** 2
    )
    c = 2.0 * math.atan2(math.sqrt(a), math.sqrt(1.0 - a))
    return _EARTH_RADIUS_M * c


def _safe_float(val: Any) -> float | None:
    if val is None or val == "":
        return None
    try:
        v = float(val)
        return None if math.isnan(v) else v
    except (TypeError, ValueError):
        return None


def _clean_text(val: Any) -> str:
    if val is None:
        return ""
    return str(val).replace("\r", "").replace("\n", "").strip()


def _resolve_record_coords(
    geom_lon: float,
    geom_lat: float,
    field3: float | None,
    field4: float | None,
    coord_mode: str,
) -> tuple[float, float, str]:
    """根据坐标策略解析单条记录的目标 GCJ-02 经纬度。"""
    if coord_mode == "shp_wgs84":
        lon, lat = wgs84_to_gcj02(geom_lon, geom_lat)
        return lon, lat, "shp_geom(WGS84->GCJ02)"
    if coord_mode == "shp_gcj02":
        return geom_lon, geom_lat, "shp_geom(GCJ02)"
    if coord_mode in ("auto", "maoyan"):
        # 当 geometry 与原 CSV 字段 Field3/Field4 相距 > 100m 时，
        # 说明该点已在 WGS84 底图下经人工纠偏，需转回 GCJ-02；否则原样视作 GCJ-02。
        if field3 is not None and field4 is not None:
            shift_m = haversine_m(geom_lon, geom_lat, field3, field4)
            if shift_m > 100.0:
                lon, lat = wgs84_to_gcj02(geom_lon, geom_lat)
                return lon, lat, "shp_geom(WGS84->GCJ02)"
        return geom_lon, geom_lat, "shp_geom(GCJ02)"
    raise ValueError(f"不支持的 coord_mode: {coord_mode}")


def load_imax_cinemas_from_shp(
    shp_path: str | Path = DEFAULT_SHP_PATH,
    coord_mode: str = "auto",
    fallback_json_path: str | Path = DEFAULT_FALLBACK_JSON_PATH,
) -> list[dict[str, Any]]:
    """只读加载广州 IMAX 影院 Shapefile（缺失时自动回退内置 JSON），并执行混杂坐标系纠偏。

    优先使用 geopandas；若不可用或只读打开失败则回退 pyshp (shapefile)；
    若 Shapefile 路径不存在（例如脱机移动项目后），自动回退 `data/gz_imax_cinemas_fallback.json`。
    """
    import json

    path = Path(shp_path) if shp_path else None
    fb_path = Path(fallback_json_path)
    raw_rows: list[dict[str, Any]] = []

    if path is not None and str(path) not in ("", ".") and path.is_file():
        try:
            import geopandas as gpd

            gdf = gpd.read_file(str(path))
            for idx, row in gdf.iterrows():
                geom = row.geometry
                if geom is None or geom.is_empty:
                    continue
                raw_rows.append(
                    {
                        "row_index": int(idx),
                        "shp_name": _clean_text(row.get("影院全") or row.get("影院")),
                        "imax_system": _clean_text(row.get("IMAX制式")),
                        "sca": _safe_float(row.get("sca")),
                        "field3_lon": _safe_float(row.get("Field3")),
                        "field4_lat": _safe_float(row.get("Field4")),
                        "geom_lon": float(geom.x),
                        "geom_lat": float(geom.y),
                    }
                )
        except Exception:
            import shapefile

            with shapefile.Reader(str(path), encoding="utf-8") as sf:
                field_names = [f[0] for f in sf.fields[1:]]
                for idx, sr in enumerate(sf.iterShapeRecords()):
                    if not sr.shape.points:
                        continue
                    rec = dict(zip(field_names, sr.record))
                    geom_lon, geom_lat = sr.shape.points[0][:2]
                    raw_rows.append(
                        {
                            "row_index": idx,
                            "shp_name": _clean_text(rec.get("影院全") or rec.get("影院")),
                            "imax_system": _clean_text(rec.get("IMAX制式")),
                            "sca": _safe_float(rec.get("sca")),
                            "field3_lon": _safe_float(rec.get("Field3")),
                            "field4_lat": _safe_float(rec.get("Field4")),
                            "geom_lon": float(geom_lon),
                            "geom_lat": float(geom_lat),
                        }
                    )
    elif fb_path.exists():
        raw_rows = json.loads(fb_path.read_text(encoding="utf-8"))
    else:
        raise FileNotFoundError(f"Shapefile 与兜底 JSON 均不存在: {path} | {fb_path}")

    cinemas: list[dict[str, Any]] = []
    for item in raw_rows:
        gcj_lon, gcj_lat, coord_note = _resolve_record_coords(
            item["geom_lon"],
            item["geom_lat"],
            item["field3_lon"],
            item["field4_lat"],
            coord_mode=coord_mode,
        )
        shift_from_csv_m = (
            round(
                haversine_m(
                    item["geom_lon"],
                    item["geom_lat"],
                    item["field3_lon"],
                    item["field4_lat"],
                ),
                1,
            )
            if item["field3_lon"] is not None and item["field4_lat"] is not None
            else None
        )
        cinemas.append(
            {
                **item,
                "gcj_lon": gcj_lon,
                "gcj_lat": gcj_lat,
                "coord_note": coord_note,
                "geom_csv_shift_m": shift_from_csv_m,
            }
        )
    return cinemas
