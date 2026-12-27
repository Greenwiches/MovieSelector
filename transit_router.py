"""高德地图 v3 与百度地图 v2 公共交通路径规划封装（含本地缓存与无 Key 降级）。

坐标约定：
- 本模块内部统一使用 GCJ-02 `(lon, lat)` 元组。
- 高德 Web 服务 API 参数格式为 `经度,纬度`。
- 百度 Web 服务 API 参数格式为 `纬度,经度`，并通过 `coord_type=gcj02` 直接兼容 GCJ-02。
"""

from __future__ import annotations

import json
import logging
import re
import time
from pathlib import Path
from typing import Any, Optional

import requests

from coord_utils import haversine_m

logger = logging.getLogger(__name__)

# 默认出发点：番禺区大学城广州大学生活区（菊苑/兰苑中心，近广大生活区总站，GCJ-02）
DEFAULT_ORIGIN_NAME = "广州大学生活区"
DEFAULT_ORIGIN_GCJ02: tuple[float, float] = (113.368800, 23.044500)
DEFAULT_CACHE_PATH = Path(__file__).resolve().parent / "cache" / "transit_cache.json"

_LONLAT_RE = re.compile(r"^\s*([+-]?\d+(?:\.\d+)?)\s*,\s*([+-]?\d+(?:\.\d+)?)\s*$")


def parse_lonlat(text: str) -> Optional[tuple[float, float]]:
    """解析 `经度,纬度` 文本（限制在广州及周边合理范围 112~115, 22~24.5）。"""
    m = _LONLAT_RE.match(text or "")
    if not m:
        return None
    lon, lat = float(m.group(1)), float(m.group(2))
    if 112.0 <= lon <= 115.0 and 22.0 <= lat <= 24.5:
        return lon, lat
    return None


def _short_line_name(name: str) -> str:
    """精简公交/地铁线路名称（去除括号内首末站冗长描述）。"""
    if not name:
        return ""
    return re.sub(r"\([^)]*\)|（[^）]*）", "", name).strip()


def _parse_amap_transit(data: dict[str, Any]) -> Optional[dict[str, Any]]:
    """解析高德 v3 `direction/transit/integrated` 响应 JSON。"""
    if str(data.get("status")) != "1":
        info = data.get("info") or "unknown"
        raise RuntimeError(f"高德公交规划 API 返回异常: status={data.get('status')}, info={info}")
    transits = (data.get("route") or {}).get("transits") or []
    if not transits:
        return None

    t = transits[0]
    distance_m = int(float(t.get("distance") or 0))
    duration_s = int(float(t.get("duration") or 0))
    raw_cost = t.get("cost")
    cost_yuan: Optional[float] = None
    if raw_cost not in (None, "", []):
        try:
            cost_yuan = round(float(raw_cost), 2)
        except (TypeError, ValueError):
            cost_yuan = None
    walking_m = int(float(t.get("walking_distance") or 0))

    steps: list[str] = []
    for seg in t.get("segments") or []:
        walk = seg.get("walking") or {}
        if isinstance(walk, dict) and walk.get("distance"):
            wd = int(float(walk["distance"]))
            if wd >= 50:
                steps.append(f"步行{wd}m")

        bus_lines = (seg.get("bus") or {}).get("buslines") or []
        if bus_lines:
            bl = bus_lines[0]
            lname = _short_line_name(str(bl.get("name") or ""))
            dep = str((bl.get("departure_stop") or {}).get("name") or "")
            arr = str((bl.get("arrival_stop") or {}).get("name") or "")
            if dep and arr:
                steps.append(f"{lname}({dep}-{arr})")
            elif lname:
                steps.append(lname)
            continue

        rail = seg.get("railway") or {}
        if isinstance(rail, dict) and rail.get("name"):
            rname = _short_line_name(str(rail["name"]))
            dep = str((rail.get("departure_stop") or {}).get("name") or "")
            arr = str((rail.get("arrival_stop") or {}).get("name") or "")
            steps.append(f"{rname}({dep}-{arr})" if dep and arr else rname)

    return {
        "provider": "amap",
        "distance_m": distance_m,
        "duration_s": duration_s,
        "cost_yuan": cost_yuan,
        "walking_m": walking_m,
        "route_summary": " → ".join(steps) if steps else "无详细换乘步骤",
    }


def _parse_baidu_transit(data: dict[str, Any]) -> Optional[dict[str, Any]]:
    """解析百度 v2 `direction/v2/transit` 响应 JSON。"""
    if int(data.get("status", -1)) != 0:
        msg = data.get("message") or "unknown"
        raise RuntimeError(f"百度公交规划 API 返回异常: status={data.get('status')}, message={msg}")
    routes = (data.get("result") or {}).get("routes") or []
    if not routes:
        return None

    r = routes[0]
    distance_m = int(float(r.get("distance") or 0))
    duration_s = int(float(r.get("duration") or 0))
    raw_price = r.get("price")
    cost_yuan: Optional[float] = None
    if raw_price not in (None, ""):
        try:
            cost_yuan = round(float(raw_price), 2)
        except (TypeError, ValueError):
            cost_yuan = None

    walking_m = 0
    steps: list[str] = []
    for step_group in r.get("steps") or []:
        if not isinstance(step_group, list) or not step_group:
            continue
        sub = step_group[0]
        vinfo = sub.get("vehicle_info") or {}
        vtype = vinfo.get("type")
        sub_dist = int(float(sub.get("distance") or 0))
        if vtype == 5:  # 步行
            walking_m += sub_dist
            if sub_dist >= 50:
                steps.append(f"步行{sub_dist}m")
        elif vtype == 3:  # 公交/地铁
            detail = vinfo.get("detail") or {}
            lname = _short_line_name(str(detail.get("name") or ""))
            dep = str(detail.get("on_station") or "")
            arr = str(detail.get("off_station") or "")
            if dep and arr:
                steps.append(f"{lname}({dep}-{arr})")
            elif lname:
                steps.append(lname)
        else:
            instr = re.sub(r"<[^>]+>", "", str(sub.get("instructions") or "")).strip()
            if instr:
                steps.append(instr[:28])

    return {
        "provider": "baidu",
        "distance_m": distance_m,
        "duration_s": duration_s,
        "cost_yuan": cost_yuan,
        "walking_m": walking_m,
        "route_summary": " → ".join(steps) if steps else "无详细换乘步骤",
    }


class TransitRouter:
    """支持高德/百度双通道的公共交通路径规划器。"""

    def __init__(
        self,
        provider: str = "amap",
        api_key: str = "",
        strategy: int | str = 0,
        depart_time: str = "14:00",
        cache_path: str | Path = DEFAULT_CACHE_PATH,
        timeout: int = 10,
        min_interval_s: float = 0.25,
        session: Optional[requests.Session] = None,
    ) -> None:
        self.provider = provider.lower().strip()
        if self.provider not in ("amap", "baidu"):
            raise ValueError(f"不支持的地图服务商: {provider}（仅支持 amap / baidu）")
        self.api_key = (api_key or "").strip()
        self.strategy = str(strategy)
        self.depart_time = depart_time
        self.cache_path = Path(cache_path)
        self.timeout = timeout
        self.min_interval_s = min_interval_s
        self.session = session or requests.Session()
        self._last_req_ts = 0.0
        self._cache: dict[str, dict[str, Any]] = self._load_cache()

    @property
    def has_key(self) -> bool:
        return bool(self.api_key)

    def _load_cache(self) -> dict[str, dict[str, Any]]:
        if not self.cache_path.exists():
            return {}
        try:
            data = json.loads(self.cache_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _save_cache(self) -> None:
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        self.cache_path.write_text(
            json.dumps(self._cache, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def _throttle(self) -> None:
        if self._last_req_ts > 0 and self.min_interval_s > 0:
            elapsed = time.monotonic() - self._last_req_ts
            if elapsed < self.min_interval_s:
                time.sleep(self.min_interval_s - elapsed)
        self._last_req_ts = time.monotonic()

    def _cache_key(
        self,
        origin_lonlat: tuple[float, float],
        dest_lonlat: tuple[float, float],
    ) -> str:
        o_lon, o_lat = origin_lonlat
        d_lon, d_lat = dest_lonlat
        return (
            f"{self.provider}|{o_lon:.5f},{o_lat:.5f}|{d_lon:.5f},{d_lat:.5f}"
            f"|{self.strategy}|{self.depart_time}"
        )

    def resolve_origin(self, origin: str = DEFAULT_ORIGIN_NAME) -> tuple[tuple[float, float], str]:
        """将出发点名称或 `lon,lat` 解析为 GCJ-02 坐标 `(lon, lat)` 及说明文本。"""
        parsed = parse_lonlat(origin)
        if parsed is not None:
            return parsed, f"自定义坐标({parsed[0]:.6f},{parsed[1]:.6f})"

        if not self.has_key:
            if "广州大学" in origin and "生活区" in origin:
                logger.warning("未配置 API Key，使用内置广州大学生活区坐标计算直线距离")
                return DEFAULT_ORIGIN_GCJ02, f"{origin}[内置默认坐标]"
            raise ValueError(
                f"未配置 {self.provider.upper()} API Key，无法对地名 [{origin}] 进行地理编码；"
                f"请配置 Key，或直接传入 '经度,纬度' 坐标。"
            )

        if self.provider == "amap":
            self._throttle()
            resp = self.session.get(
                "https://restapi.amap.com/v3/place/text",
                params={
                    "key": self.api_key,
                    "keywords": origin,
                    "city": "广州",
                    "citylimit": "true",
                    "offset": 1,
                },
                timeout=self.timeout,
            )
            resp.raise_for_status()
            data = resp.json()
            pois = data.get("pois") or []
            if str(data.get("status")) == "1" and pois and pois[0].get("location"):
                lon_s, lat_s = pois[0]["location"].split(",")
                return (float(lon_s), float(lat_s)), f"{pois[0].get('name', origin)}[高德POI]"

            # 回退地理编码
            self._throttle()
            g_resp = self.session.get(
                "https://restapi.amap.com/v3/geocode/geo",
                params={"key": self.api_key, "address": origin, "city": "广州"},
                timeout=self.timeout,
            )
            g_resp.raise_for_status()
            g_data = g_resp.json()
            geos = g_data.get("geocodes") or []
            if str(g_data.get("status")) == "1" and geos and geos[0].get("location"):
                lon_s, lat_s = geos[0]["location"].split(",")
                return (float(lon_s), float(lat_s)), f"{geos[0].get('formatted_address', origin)}[高德Geo]"
        else:
            self._throttle()
            resp = self.session.get(
                "https://api.map.baidu.com/place/v2/search",
                params={
                    "query": origin,
                    "region": "广州",
                    "city_limit": "true",
                    "output": "json",
                    "ak": self.api_key,
                    "ret_coordtype": "gcj02ll",
                },
                timeout=self.timeout,
            )
            resp.raise_for_status()
            data = resp.json()
            results = data.get("results") or []
            if int(data.get("status", -1)) == 0 and results and results[0].get("location"):
                loc = results[0]["location"]
                return (float(loc["lng"]), float(loc["lat"])), f"{results[0].get('name', origin)}[百度POI]"

        if "广州大学" in origin and "生活区" in origin:
            logger.warning("POI 解析 [%s] 未命中，回退内置默认坐标", origin)
            return DEFAULT_ORIGIN_GCJ02, f"{origin}[内置默认坐标]"
        raise RuntimeError(f"无法解析出发点 [{origin}] 的坐标，请尝试更精确名称或直接传入 '经度,纬度'")

    def plan_transit(
        self,
        origin_lonlat: tuple[float, float],
        dest_lonlat: tuple[float, float],
        target_date: str = "",
        refresh: bool = False,
    ) -> dict[str, Any]:
        """计算公共交通行程；若未配置 API Key 则优雅降级为仅返回直线距离。"""
        straight_m = haversine_m(
            origin_lonlat[0], origin_lonlat[1], dest_lonlat[0], dest_lonlat[1]
        )
        base_result: dict[str, Any] = {
            "provider": self.provider if self.has_key else "straight_only",
            "straight_km": round(straight_m / 1000.0, 2),
            "transit_km": None,
            "transit_min": None,
            "transit_cost_yuan": None,
            "walking_m": None,
            "route_summary": "",
        }
        if not self.has_key:
            base_result["route_summary"] = "未配置API Key（仅直线距离）"
            return base_result

        key = self._cache_key(origin_lonlat, dest_lonlat)
        if not refresh and key in self._cache:
            cached = self._cache[key]
            return {
                **base_result,
                "provider": cached.get("provider", self.provider),
                "transit_km": round(cached["distance_m"] / 1000.0, 2) if cached.get("distance_m") is not None else None,
                "transit_min": round(cached["duration_s"] / 60.0, 1) if cached.get("duration_s") is not None else None,
                "transit_cost_yuan": cached.get("cost_yuan"),
                "walking_m": cached.get("walking_m"),
                "route_summary": cached.get("route_summary", ""),
            }

        o_lon, o_lat = origin_lonlat
        d_lon, d_lat = dest_lonlat
        self._throttle()
        if self.provider == "amap":
            params = {
                "key": self.api_key,
                "origin": f"{o_lon:.6f},{o_lat:.6f}",
                "destination": f"{d_lon:.6f},{d_lat:.6f}",
                "city": "020",
                "cityd": "020",
                "strategy": self.strategy,
                "time": self.depart_time,
                "nightflag": "0",
            }
            if target_date:
                params["date"] = target_date
            resp = self.session.get(
                "https://restapi.amap.com/v3/direction/transit/integrated",
                params=params,
                timeout=self.timeout,
            )
            resp.raise_for_status()
            parsed = _parse_amap_transit(resp.json())
        else:
            # 严格注意：百度 API 坐标顺序为 纬度,经度
            params = {
                "ak": self.api_key,
                "origin": f"{o_lat:.6f},{o_lon:.6f}",
                "destination": f"{d_lat:.6f},{d_lon:.6f}",
                "coord_type": "gcj02",
                "tactics_incity": self.strategy,
            }
            resp = self.session.get(
                "https://api.map.baidu.com/direction/v2/transit",
                params=params,
                timeout=self.timeout,
            )
            resp.raise_for_status()
            parsed = _parse_baidu_transit(resp.json())

        if not parsed:
            base_result["route_summary"] = "未查询到公共交通方案"
            return base_result

        self._cache[key] = parsed
        self._save_cache()
        return {
            **base_result,
            "provider": parsed["provider"],
            "transit_km": round(parsed["distance_m"] / 1000.0, 2),
            "transit_min": round(parsed["duration_s"] / 60.0, 1),
            "transit_cost_yuan": parsed["cost_yuan"],
            "walking_m": parsed["walking_m"],
            "route_summary": parsed["route_summary"],
        }
