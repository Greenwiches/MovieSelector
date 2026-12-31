"""高德地图 v3 与百度地图 v2 公共交通路径规划封装（含最短时间择优与强持久化缓存）。

坐标约定：
- 本模块内部统一使用 GCJ-02 `(lon, lat)` 元组。
- 高德 Web 服务 API 参数格式为 `经度,纬度`。
- 百度 Web 服务 API 参数格式为 `纬度,经度`，并通过 `coord_type=gcj02` 直接兼容 GCJ-02。

省额度策略：
- 起点 POI / 地理编码结果持久化至 `cache/origin_cache.json`，同一起点不重复请求 API。
- 公共交通路线结果持久化至 `cache/transit_cache.json`，看板读取统一走 `get_cached_transit`（0 API 消耗）。
- 多条候选公交换乘方案中严格按 `(duration_s, walking_m, distance_m)` 取耗时最短方案。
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
DEFAULT_CACHE_DIR = Path(__file__).resolve().parent / "cache"
DEFAULT_CACHE_PATH = DEFAULT_CACHE_DIR / "transit_cache.json"
DEFAULT_ORIGIN_CACHE_PATH = DEFAULT_CACHE_DIR / "origin_cache.json"

_LONLAT_RE = re.compile(r"^\s*([+-]?\d+(?:\.\d+)?)\s*,\s*([+-]?\d+(?:\.\d+)?)\s*$")


class RateLimitError(RuntimeError):
    """地图 API 触发单秒 QPS/并发上限时抛出，供上层自动退避重试。"""


def parse_lonlat(text: str) -> Optional[tuple[float, float]]:
    """解析 `经度,纬度` 文本（限制在广州及周边合理范围 112~115, 22~24.5）。"""
    m = _LONLAT_RE.match(text or "")
    if not m:
        return None
    lon, lat = float(m.group(1)), float(m.group(2))
    if 112.0 <= lon <= 115.0 and 22.0 <= lat <= 24.5:
        return lon, lat
    return None


def _safe_json(resp: requests.Response, api_label: str) -> Optional[dict[str, Any]]:
    """安全解析响应 JSON；遇到 HTML 拦截页等非 JSON 响应时记录日志并返回 None。"""
    try:
        data = resp.json()
        return data if isinstance(data, dict) else None
    except ValueError:
        ct = resp.headers.get("Content-Type", "")
        snippet = (resp.text or "")[:120].replace("\r", " ").replace("\n", " ")
        logger.warning("%s 返回了非 JSON 内容 (status=%s, ct=%s): %s", api_label, resp.status_code, ct, snippet)
        return None


def _short_line_name(name: str) -> str:
    """精简公交/地铁线路名称（去除括号内首末站冗长描述）。"""
    if not name:
        return ""
    return re.sub(r"\([^)]*\)|（[^）]*）", "", name).strip()


def _parse_single_amap_transit(t: dict[str, Any]) -> dict[str, Any]:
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
    ride_segments = 0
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
            ride_segments += 1
            continue

        rail = seg.get("railway") or {}
        if isinstance(rail, dict) and rail.get("name"):
            rname = _short_line_name(str(rail["name"]))
            dep = str((rail.get("departure_stop") or {}).get("name") or "")
            arr = str((rail.get("arrival_stop") or {}).get("name") or "")
            steps.append(f"{rname}({dep}-{arr})" if dep and arr else rname)
            ride_segments += 1

    return {
        "provider": "amap",
        "distance_m": distance_m,
        "duration_s": duration_s,
        "cost_yuan": cost_yuan,
        "walking_m": walking_m,
        "transfer_count": max(0, ride_segments - 1),
        "route_summary": " → ".join(steps) if steps else "无详细换乘步骤",
    }


def _parse_amap_transit(data: dict[str, Any]) -> Optional[dict[str, Any]]:
    """解析高德 v3 `direction/transit/integrated` 响应 JSON，严格选择耗时最短方案。"""
    if str(data.get("status")) != "1":
        info = str(data.get("info") or "unknown")
        infocode = str(data.get("infocode") or "")
        if info == "CUQPS_HAS_EXCEEDED_THE_LIMIT" or infocode == "10021":
            raise RateLimitError(f"高德 API 触发单秒 QPS 限制 ({info}/{infocode})")
        raise RuntimeError(f"高德公交规划 API 返回异常: status={data.get('status')}, info={info}")
    transits = (data.get("route") or {}).get("transits") or []
    if not transits:
        return None

    parsed_list = [_parse_single_amap_transit(t) for t in transits]
    valid = [p for p in parsed_list if p["duration_s"] > 0]
    pool = valid if valid else parsed_list
    best = min(pool, key=lambda p: (p["duration_s"], p["walking_m"], p["distance_m"]))
    best["candidate_count"] = len(parsed_list)
    return best


def _parse_single_baidu_route(r: dict[str, Any]) -> dict[str, Any]:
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
    ride_segments = 0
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
            ride_segments += 1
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
        "transfer_count": max(0, ride_segments - 1),
        "route_summary": " → ".join(steps) if steps else "无详细换乘步骤",
    }


def _parse_baidu_transit(data: dict[str, Any]) -> Optional[dict[str, Any]]:
    """解析百度 v2 `direction/v2/transit` 响应 JSON，严格选择耗时最短方案。"""
    status_code = int(data.get("status", -1))
    if status_code != 0:
        msg = data.get("message") or "unknown"
        if status_code in (302, 401):
            raise RateLimitError(f"百度 API 触发并发限制 (status={status_code}, {msg})")
        raise RuntimeError(f"百度公交规划 API 返回异常: status={status_code}, message={msg}")
    routes = (data.get("result") or {}).get("routes") or []
    if not routes:
        return None

    parsed_list = [_parse_single_baidu_route(r) for r in routes]
    valid = [p for p in parsed_list if p["duration_s"] > 0]
    pool = valid if valid else parsed_list
    best = min(pool, key=lambda p: (p["duration_s"], p["distance_m"], p["walking_m"]))
    best["candidate_count"] = len(parsed_list)
    return best


class TransitRouter:
    """支持高德/百度双通道的公共交通路径规划器（最短时间择优 + 持久化缓存）。"""

    def __init__(
        self,
        provider: str = "amap",
        api_key: str = "",
        strategy: Optional[int | str] = None,
        depart_time: str = "14:00",
        cache_path: str | Path = DEFAULT_CACHE_PATH,
        origin_cache_path: Optional[str | Path] = None,
        timeout: int = 10,
        min_interval_s: float = 0.6,
        max_qps_retries: int = 3,
        retry_backoffs: tuple[float, ...] = (1.2, 2.4, 4.0),
        session: Optional[requests.Session] = None,
    ) -> None:
        self.provider = provider.lower().strip()
        if self.provider not in ("amap", "baidu"):
            raise ValueError(f"不支持的地图服务商: {provider}（仅支持 amap / baidu）")
        self.api_key = (api_key or "").strip()
        # 默认均采用“时间最短”策略：高德 0=最快捷，百度 4=时间短
        if strategy is None or str(strategy).strip() == "":
            self.strategy = "0" if self.provider == "amap" else "4"
        else:
            self.strategy = str(strategy).strip()
        self.depart_time = depart_time or "14:00"
        self.cache_path = Path(cache_path)
        if origin_cache_path is None:
            self.origin_cache_path = self.cache_path.parent / "origin_cache.json"
        else:
            self.origin_cache_path = Path(origin_cache_path)
        self.timeout = timeout
        self.min_interval_s = min_interval_s
        self.max_qps_retries = max_qps_retries
        self.retry_backoffs = retry_backoffs
        self.session = session or requests.Session()
        self._last_req_ts = 0.0
        self._cache: dict[str, dict[str, Any]] = self._load_json_file(self.cache_path)
        self._origin_cache: dict[str, dict[str, Any]] = self._load_json_file(self.origin_cache_path)

    @property
    def has_key(self) -> bool:
        return bool(self.api_key)

    @staticmethod
    def _load_json_file(path: Path) -> dict[str, dict[str, Any]]:
        if not path.exists():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    @staticmethod
    def _save_json_file(path: Path, data: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(data, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def _save_cache(self) -> None:
        self._save_json_file(self.cache_path, self._cache)

    def _save_origin_cache(self) -> None:
        self._save_json_file(self.origin_cache_path, self._origin_cache)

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

    def _origin_cache_key(self, origin: str) -> str:
        return f"{self.provider}|{(origin or '').strip()}"

    def _format_cached_entry(
        self,
        origin_lonlat: tuple[float, float],
        dest_lonlat: tuple[float, float],
        entry: dict[str, Any],
    ) -> dict[str, Any]:
        straight_m = haversine_m(
            origin_lonlat[0], origin_lonlat[1], dest_lonlat[0], dest_lonlat[1]
        )
        return {
            "provider": entry.get("provider", self.provider),
            "straight_km": round(straight_m / 1000.0, 2),
            "transit_km": (
                round(entry["distance_m"] / 1000.0, 2)
                if entry.get("distance_m") is not None
                else None
            ),
            "transit_min": (
                round(entry["duration_s"] / 60.0, 1)
                if entry.get("duration_s") is not None
                else None
            ),
            "transit_cost_yuan": entry.get("cost_yuan"),
            "walking_m": entry.get("walking_m"),
            "transfer_count": entry.get("transfer_count"),
            "candidate_count": entry.get("candidate_count"),
            "route_summary": entry.get("route_summary", ""),
            "cached": True,
            "fetched_at": entry.get("fetched_at"),
        }

    def has_cached_route(
        self,
        origin_lonlat: tuple[float, float],
        dest_lonlat: tuple[float, float],
    ) -> bool:
        """判断当前起点/终点/策略/出发时间是否已命中本地缓存。"""
        return self._cache_key(origin_lonlat, dest_lonlat) in self._cache

    def get_cached_transit(
        self,
        origin_lonlat: tuple[float, float],
        dest_lonlat: tuple[float, float],
    ) -> Optional[dict[str, Any]]:
        """零 API 消耗：仅查询本地公共交通缓存；未命中返回 None。"""
        key = self._cache_key(origin_lonlat, dest_lonlat)
        entry = self._cache.get(key)
        if entry is None:
            return None
        return self._format_cached_entry(origin_lonlat, dest_lonlat, entry)

    def get_cache_stats(
        self,
        origin_lonlat: tuple[float, float],
        dest_coords: list[tuple[float, float]],
    ) -> dict[str, int]:
        """统计给定终点列表中已命中本地缓存的数量与缺失数量。"""
        total = len(dest_coords)
        cached = sum(1 for dc in dest_coords if self.has_cached_route(origin_lonlat, dc))
        return {"total": total, "cached": cached, "missing": total - cached}

    def resolve_origin_cached_only(
        self, origin: str = DEFAULT_ORIGIN_NAME
    ) -> tuple[tuple[float, float], str, bool]:
        """零 API 消耗解析起点：仅用坐标解析、本地起点缓存或内置默认坐标。"""
        parsed = parse_lonlat(origin)
        if parsed is not None:
            return parsed, f"自定义坐标({parsed[0]:.6f},{parsed[1]:.6f})", True

        ck = self._origin_cache_key(origin)
        cached = self._origin_cache.get(ck)
        if cached and "lon" in cached and "lat" in cached:
            return (
                (float(cached["lon"]), float(cached["lat"])),
                str(cached.get("label") or origin),
                True,
            )

        if "广州大学" in (origin or "") and "生活区" in (origin or ""):
            return DEFAULT_ORIGIN_GCJ02, f"{origin}[内置默认坐标]", False

        return DEFAULT_ORIGIN_GCJ02, f"{origin}[未解析,暂用默认坐标]", False

    def resolve_origin(
        self,
        origin: str = DEFAULT_ORIGIN_NAME,
        use_cache: bool = True,
        refresh: bool = False,
    ) -> tuple[tuple[float, float], str]:
        """将出发点名称或 `lon,lat` 解析为 GCJ-02 坐标 `(lon, lat)` 及说明文本（自动持久化缓存）。"""
        parsed = parse_lonlat(origin)
        if parsed is not None:
            return parsed, f"自定义坐标({parsed[0]:.6f},{parsed[1]:.6f})"

        ck = self._origin_cache_key(origin)
        if use_cache and not refresh and ck in self._origin_cache:
            entry = self._origin_cache[ck]
            if "lon" in entry and "lat" in entry:
                return (float(entry["lon"]), float(entry["lat"])), str(
                    entry.get("label") or origin
                )

        if not self.has_key:
            if "广州大学" in origin and "生活区" in origin:
                logger.warning("未配置 API Key，使用内置广州大学生活区坐标计算直线距离")
                return DEFAULT_ORIGIN_GCJ02, f"{origin}[内置默认坐标]"
            raise ValueError(
                f"未配置 {self.provider.upper()} API Key，无法对地名 [{origin}] 进行地理编码；"
                f"请配置 Key，或直接传入 '经度,纬度' 坐标。"
            )

        resolved: Optional[tuple[tuple[float, float], str]] = None
        if self.provider == "amap":
            # 优先使用高德新版搜索 POI 2.0（v5/place/text，旧版 v3/place/text 可能返回 HTML 拦截页）
            self._throttle()
            resp = self.session.get(
                "https://restapi.amap.com/v5/place/text",
                params={
                    "key": self.api_key,
                    "keywords": origin,
                    "region": "广州",
                    "city_limit": "true",
                    "page_size": 1,
                },
                timeout=self.timeout,
            )
            resp.raise_for_status()
            data = _safe_json(resp, "高德POI 2.0")
            pois = (data or {}).get("pois") or []
            if data and str(data.get("status")) == "1" and pois and pois[0].get("location"):
                lon_s, lat_s = pois[0]["location"].split(",")
                resolved = (
                    (float(lon_s), float(lat_s)),
                    f"{pois[0].get('name', origin)}[高德POI]",
                )
            else:
                # 回退高德地理编码 v3/geocode/geo
                self._throttle()
                g_resp = self.session.get(
                    "https://restapi.amap.com/v3/geocode/geo",
                    params={"key": self.api_key, "address": origin, "city": "广州"},
                    timeout=self.timeout,
                )
                g_resp.raise_for_status()
                g_data = _safe_json(g_resp, "高德地理编码")
                geos = (g_data or {}).get("geocodes") or []
                if g_data and str(g_data.get("status")) == "1" and geos and geos[0].get("location"):
                    lon_s, lat_s = geos[0]["location"].split(",")
                    resolved = (
                        (float(lon_s), float(lat_s)),
                        f"{geos[0].get('formatted_address', origin)}[高德Geo]",
                    )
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
            data = _safe_json(resp, "百度POI搜索")
            results = (data or {}).get("results") or []
            if data and int(data.get("status", -1)) == 0 and results and results[0].get("location"):
                loc = results[0]["location"]
                resolved = (
                    (float(loc["lng"]), float(loc["lat"])),
                    f"{results[0].get('name', origin)}[百度POI]",
                )

        if resolved is not None:
            self._origin_cache[ck] = {
                "lon": resolved[0][0],
                "lat": resolved[0][1],
                "label": resolved[1],
                "fetched_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            }
            self._save_origin_cache()
            return resolved

        if "广州大学" in origin and "生活区" in origin:
            logger.warning("POI 解析 [%s] 未命中，回退内置默认坐标", origin)
            return DEFAULT_ORIGIN_GCJ02, f"{origin}[内置默认坐标]"
        raise RuntimeError(
            f"无法解析出发点 [{origin}] 的坐标，请尝试更精确名称或直接传入 '经度,纬度'"
        )

    def plan_transit(
        self,
        origin_lonlat: tuple[float, float],
        dest_lonlat: tuple[float, float],
        target_date: str = "",
        refresh: bool = False,
    ) -> dict[str, Any]:
        """计算最短时间公共交通行程；若未配置 API Key 则优雅降级为仅返回直线距离。"""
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
            "transfer_count": None,
            "candidate_count": None,
            "route_summary": "",
            "cached": False,
            "fetched_at": None,
        }
        if not self.has_key:
            base_result["route_summary"] = "未配置API Key（仅直线距离）"
            return base_result

        key = self._cache_key(origin_lonlat, dest_lonlat)
        if not refresh and key in self._cache:
            return self._format_cached_entry(origin_lonlat, dest_lonlat, self._cache[key])

        o_lon, o_lat = origin_lonlat
        d_lon, d_lat = dest_lonlat
        parsed: Optional[dict[str, Any]] = None
        for attempt in range(self.max_qps_retries + 1):
            self._throttle()
            try:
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
                    payload = _safe_json(resp, "高德公交规划")
                    if payload is None:
                        raise RuntimeError("高德公交规划接口返回了非 JSON 页面（可能触发临时风控或网络拦截），请稍后重试")
                    parsed = _parse_amap_transit(payload)
                else:
                    # 严格注意：百度 API 坐标顺序为 纬度,经度；strategy 默认为 "4"（时间短）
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
                    payload = _safe_json(resp, "百度公交规划")
                    if payload is None:
                        raise RuntimeError("百度公交规划接口返回了非 JSON 页面，请稍后重试")
                    parsed = _parse_baidu_transit(payload)
                break
            except RateLimitError as exc:
                self.min_interval_s = min(1.5, round(self.min_interval_s + 0.3, 2))
                if attempt >= self.max_qps_retries:
                    raise RuntimeError(
                        f"{exc}，已自动重试 {self.max_qps_retries} 次仍受限，已完成部分已自动保存，请稍后再点补齐。"
                    ) from exc
                wait_s = (
                    self.retry_backoffs[attempt]
                    if attempt < len(self.retry_backoffs)
                    else self.retry_backoffs[-1]
                )
                logger.warning(
                    "%s，已将间隔调至 %.1fs 并于 %.1fs 后重试 (%d/%d)",
                    exc,
                    self.min_interval_s,
                    wait_s,
                    attempt + 1,
                    self.max_qps_retries,
                )
                if wait_s > 0:
                    time.sleep(wait_s)

        if not parsed:
            base_result["route_summary"] = "未查询到公共交通方案"
            return base_result

        parsed["fetched_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        self._cache[key] = parsed
        self._save_cache()
        result = self._format_cached_entry(origin_lonlat, dest_lonlat, parsed)
        result["cached"] = False
        return result
