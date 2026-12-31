"""广州 IMAX 选厅助手聚合业务层（双缓存管理、后台任务队列、综合评分与报表导出）。"""

from __future__ import annotations

import datetime
import io
import json
import logging
import os
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Optional

import pandas as pd

from cinema_specs import (
    DEFAULT_OVERRIDE_PATH,
    DEFAULT_SPECS_PATH,
    REFERENCE_MAX_SCREEN,
    compute_screen_envelope,
    load_cinema_specs,
    save_user_spec_override,
)
from coord_utils import DEFAULT_SHP_PATH, haversine_m, load_imax_cinemas_from_shp
from maoyan_crawler import (
    KNOWN_SHP_TO_MAOYAN_ID,
    MaoyanCrawler,
    RiskControlError,
    match_shp_to_maoyan,
)
from transit_router import (
    DEFAULT_ORIGIN_NAME,
    TransitRouter,
)

logger = logging.getLogger(__name__)

PROJECT_DIR = Path(__file__).resolve().parent
DEFAULT_ENV_PATH = PROJECT_DIR / ".env"
DEFAULT_PRICE_CACHE_PATH = PROJECT_DIR / "cache" / "price_cache.json"
DEFAULT_TRANSIT_CACHE_PATH = PROJECT_DIR / "cache" / "transit_cache.json"
DEFAULT_ORIGIN_CACHE_PATH = PROJECT_DIR / "cache" / "origin_cache.json"
DEFAULT_OUTPUT_DIR = PROJECT_DIR / "output"

# 粗略行政区提取（用于前端地区筛选）
_DISTRICT_RE = re.compile(r"(天河|海珠|越秀|荔湾|白云|番禺|黄埔|花都|南沙|增城|从化)区?")


def _mask_secret(val: str) -> str:
    s = (val or "").strip()
    if not s:
        return ""
    if len(s) <= 8:
        return s[:2] + "****"
    return f"{s[:4]}****{s[-4:]}"


def _extract_district(addr: str, name: str) -> str:
    for text in (addr or "", name or ""):
        m = _DISTRICT_RE.search(text)
        if m:
            return m.group(1) + "区"
    return "广州"


def _compute_value_score(item: dict[str, Any]) -> Optional[float]:
    """透明的 0~100 综合推荐分（仅当该影院当前有 IMAX 票价时计算）。

    权重：票价低廉 35%、通勤快/近 30%、硬件等级 20%、银幕面积 15%。
    """
    price = item.get("imax_min_price")
    if price is None or item.get("imax_show_count", 0) <= 0:
        return None

    # 票价：45元=100分，145元=0分
    price_score = max(0.0, min(100.0, (145.0 - float(price)) / 100.0 * 100.0))

    # 通勤：优先用公共交通最短时间（25min=100分，135min=0分）；未缓存则用直线距离（5km=100分，55km=0分）
    t_min = item.get("transit_min")
    s_km = item.get("straight_km")
    if t_min is not None:
        commute_score = max(0.0, min(100.0, (135.0 - float(t_min)) / 110.0 * 100.0))
    elif s_km is not None:
        commute_score = max(0.0, min(100.0, (55.0 - float(s_km)) / 50.0 * 100.0))
    else:
        commute_score = 50.0

    # 硬件等级：CoLa=100, Laser XT=80, 猫眼已标激光(原氙灯升级)=78, 氙灯=48
    tier = item.get("tier")
    if tier == "COLA_12CH":
        hw_score = 100.0
    elif tier == "LASER_XT":
        hw_score = 80.0
    elif item.get("maoyan_laser_detected"):
        hw_score = 78.0
    else:
        hw_score = 48.0

    # 银幕面积：100m²=0分，290m²=100分
    area = item.get("area_m2")
    if area is not None:
        size_score = max(0.0, min(100.0, (float(area) - 100.0) / 190.0 * 100.0))
    else:
        size_score = 50.0

    total = 0.35 * price_score + 0.30 * commute_score + 0.20 * hw_score + 0.15 * size_score
    return round(total, 1)


def _read_env_dict(env_path: Path) -> dict[str, str]:
    data: dict[str, str] = {}
    if not env_path.exists():
        return data
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        data[k.strip()] = v.strip().strip('"').strip("'")
    return data


def _write_env_dict(env_path: Path, values: dict[str, str]) -> None:
    lines = [
        "# 广州 IMAX 选厅助手配置文件（请勿提交到 Git）",
        f"MAP_PROVIDER={values.get('MAP_PROVIDER', 'amap')}",
        f"AMAP_KEY={values.get('AMAP_KEY', '')}",
        f"BAIDU_AK={values.get('BAIDU_AK', '')}",
        f"DEFAULT_ORIGIN={values.get('DEFAULT_ORIGIN', DEFAULT_ORIGIN_NAME)}",
        f"DEFAULT_DEPART_TIME={values.get('DEFAULT_DEPART_TIME', '14:00')}",
        f"COORD_SOURCE={values.get('COORD_SOURCE', 'auto')}",
        "",
    ]
    env_path.write_text("\n".join(lines), encoding="utf-8")


def _export_excel_bytes(summary_df: pd.DataFrame, detail_df: pd.DataFrame) -> bytes:
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as writer:
        summary_df.to_excel(writer, sheet_name="影院汇总对比", index=False)
        detail_df.to_excel(writer, sheet_name="IMAX场次明细", index=False)
        for sheet_name in ("影院汇总对比", "IMAX场次明细"):
            ws = writer.sheets[sheet_name]
            ws.freeze_panes = "A2"
            for col_cells in ws.columns:
                max_len = 0
                col_letter = col_cells[0].column_letter
                for cell in col_cells[:80]:
                    txt = str(cell.value) if cell.value is not None else ""
                    width = sum(2 if ord(ch) > 127 else 1 for ch in txt)
                    if width > max_len:
                        max_len = width
                ws.column_dimensions[col_letter].width = min(max(max_len + 2, 10), 48)
    return buf.getvalue()


class TaskManager:
    """线程安全的后台进度任务管理器（防止重复并发触发抓价或 API 批量调用）。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._tasks: dict[str, dict[str, Any]] = {}

    def has_running(self, kind: str) -> Optional[dict[str, Any]]:
        with self._lock:
            for t in self._tasks.values():
                if t["kind"] == kind and t["status"] == "running":
                    return dict(t)
        return None

    def create(self, kind: str, total: int = 0, message: str = "准备中...") -> str:
        tid = uuid.uuid4().hex[:12]
        with self._lock:
            self._tasks[tid] = {
                "id": tid,
                "kind": kind,
                "status": "running",
                "done": 0,
                "total": total,
                "api_calls": 0,
                "message": message,
                "error": None,
                "result": None,
                "started_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "finished_at": None,
            }
        return tid

    def update(self, tid: str, **kwargs: Any) -> None:
        with self._lock:
            if tid in self._tasks:
                self._tasks[tid].update(kwargs)

    def finish(self, tid: str, result: Any = None, message: str = "已完成") -> None:
        self.update(
            tid,
            status="done",
            result=result,
            message=message,
            finished_at=time.strftime("%Y-%m-%d %H:%M:%S"),
        )

    def fail(self, tid: str, error: str) -> None:
        self.update(
            tid,
            status="error",
            error=error,
            message=error,
            finished_at=time.strftime("%Y-%m-%d %H:%M:%S"),
        )

    def get(self, tid: str) -> Optional[dict[str, Any]]:
        with self._lock:
            t = self._tasks.get(tid)
            return dict(t) if t else None


class ImaxAppService:
    """核心聚合服务：零消耗看板组装、猫眼票价缓存、公共交通最短时间缓存。"""

    def __init__(
        self,
        shp_path: str | Path = DEFAULT_SHP_PATH,
        env_path: str | Path = DEFAULT_ENV_PATH,
        price_cache_path: str | Path = DEFAULT_PRICE_CACHE_PATH,
        transit_cache_path: str | Path = DEFAULT_TRANSIT_CACHE_PATH,
        origin_cache_path: str | Path = DEFAULT_ORIGIN_CACHE_PATH,
        specs_path: str | Path = DEFAULT_SPECS_PATH,
        override_path: str | Path = DEFAULT_OVERRIDE_PATH,
    ) -> None:
        self.shp_path = Path(shp_path)
        self.env_path = Path(env_path)
        self.price_cache_path = Path(os.environ.get("IMAX_PRICE_CACHE_PATH") or price_cache_path)
        self.transit_cache_path = Path(os.environ.get("IMAX_TRANSIT_CACHE_PATH") or transit_cache_path)
        self.origin_cache_path = Path(os.environ.get("IMAX_ORIGIN_CACHE_PATH") or origin_cache_path)
        self.specs_path = Path(specs_path)
        self.override_path = Path(override_path)

        self._price_lock = threading.Lock()
        self._movies_lock = threading.Lock()
        self._hot_movies_cache: tuple[float, list[dict[str, Any]]] = (0.0, [])
        self.tasks = TaskManager()
        self._price_cache: dict[str, dict[str, Any]] = self._load_price_cache()

    # ---------- 配置管理 ----------

    def get_raw_config(self) -> dict[str, str]:
        file_vals = _read_env_dict(self.env_path)
        provider = (file_vals.get("MAP_PROVIDER") or os.environ.get("MAP_PROVIDER") or "amap").lower().strip()
        if provider not in ("amap", "baidu"):
            provider = "amap"
        return {
            "MAP_PROVIDER": provider,
            "AMAP_KEY": file_vals.get("AMAP_KEY") or os.environ.get("AMAP_KEY", ""),
            "BAIDU_AK": file_vals.get("BAIDU_AK") or os.environ.get("BAIDU_AK", ""),
            "DEFAULT_ORIGIN": file_vals.get("DEFAULT_ORIGIN") or os.environ.get("DEFAULT_ORIGIN") or DEFAULT_ORIGIN_NAME,
            "DEFAULT_DEPART_TIME": file_vals.get("DEFAULT_DEPART_TIME") or os.environ.get("DEFAULT_DEPART_TIME") or "14:00",
            "COORD_SOURCE": file_vals.get("COORD_SOURCE") or "auto",
        }

    def get_public_config(self) -> dict[str, Any]:
        cfg = self.get_raw_config()
        provider = cfg["MAP_PROVIDER"]
        active_key = cfg["AMAP_KEY"] if provider == "amap" else cfg["BAIDU_AK"]
        return {
            "provider": provider,
            "origin": cfg["DEFAULT_ORIGIN"],
            "depart_time": cfg["DEFAULT_DEPART_TIME"],
            "coord_source": cfg["COORD_SOURCE"],
            "amap_key_set": bool(cfg["AMAP_KEY"]),
            "amap_key_masked": _mask_secret(cfg["AMAP_KEY"]),
            "baidu_ak_set": bool(cfg["BAIDU_AK"]),
            "baidu_ak_masked": _mask_secret(cfg["BAIDU_AK"]),
            "active_key_set": bool(active_key),
        }

    def update_config(self, payload: dict[str, Any]) -> dict[str, Any]:
        cfg = self.get_raw_config()
        if "provider" in payload and payload["provider"] in ("amap", "baidu"):
            cfg["MAP_PROVIDER"] = str(payload["provider"])
        if payload.get("clear_amap_key"):
            cfg["AMAP_KEY"] = ""
        elif payload.get("amap_key") not in (None, ""):
            cfg["AMAP_KEY"] = str(payload["amap_key"]).strip()
        if payload.get("clear_baidu_ak"):
            cfg["BAIDU_AK"] = ""
        elif payload.get("baidu_ak") not in (None, ""):
            cfg["BAIDU_AK"] = str(payload["baidu_ak"]).strip()
        if payload.get("origin") not in (None, ""):
            cfg["DEFAULT_ORIGIN"] = str(payload["origin"]).strip()
        if payload.get("depart_time") not in (None, ""):
            dt_str = str(payload["depart_time"]).strip()
            if not re.match(r"^\d{2}:\d{2}$", dt_str):
                raise ValueError("出发时间格式需为 HH:MM（如 14:00）")
            cfg["DEFAULT_DEPART_TIME"] = dt_str
        if payload.get("coord_source") in ("auto", "shp_wgs84", "shp_gcj02", "maoyan"):
            cfg["COORD_SOURCE"] = str(payload["coord_source"])

        _write_env_dict(self.env_path, cfg)
        # 同步到当前进程环境变量
        for k, v in cfg.items():
            os.environ[k] = v

        router = self._build_router(cfg)
        origin_error = None
        if router.has_key:
            try:
                router.resolve_origin(cfg["DEFAULT_ORIGIN"], use_cache=True)
            except Exception as exc:
                origin_error = str(exc)

        origin_lonlat, origin_label, origin_resolved = router.resolve_origin_cached_only(cfg["DEFAULT_ORIGIN"])
        return {
            "config": self.get_public_config(),
            "origin_info": {
                "lon": origin_lonlat[0],
                "lat": origin_lonlat[1],
                "label": origin_label,
                "resolved": origin_resolved,
                "error": origin_error,
            },
        }

    def _build_router(self, cfg: Optional[dict[str, str]] = None) -> TransitRouter:
        c = cfg or self.get_raw_config()
        provider = c["MAP_PROVIDER"]
        api_key = c["AMAP_KEY"] if provider == "amap" else c["BAIDU_AK"]
        return TransitRouter(
            provider=provider,
            api_key=api_key,
            depart_time=c["DEFAULT_DEPART_TIME"],
            cache_path=self.transit_cache_path,
            origin_cache_path=self.origin_cache_path,
        )

    def test_map_api(self) -> dict[str, Any]:
        """仅消耗 1 次 API 请求验证当前地图 Key/AK 是否有效。"""
        cfg = self.get_raw_config()
        router = self._build_router(cfg)
        if not router.has_key:
            raise ValueError(f"请先填写 {cfg['MAP_PROVIDER'].upper()} 的 API Key / AK 并保存")
        lonlat, label = router.resolve_origin(cfg["DEFAULT_ORIGIN"], use_cache=False, refresh=True)
        return {
            "ok": True,
            "provider": cfg["MAP_PROVIDER"],
            "api_calls_used": 1,
            "origin_label": label,
            "lon": lonlat[0],
            "lat": lonlat[1],
        }

    # ---------- 票价缓存 ----------

    def _load_price_cache(self) -> dict[str, dict[str, Any]]:
        if not self.price_cache_path.exists():
            return {}
        try:
            data = json.loads(self.price_cache_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _save_price_cache(self) -> None:
        self.price_cache_path.parent.mkdir(parents=True, exist_ok=True)
        self.price_cache_path.write_text(
            json.dumps(self._price_cache, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    @staticmethod
    def _price_key(movie_id: int | str, date: str) -> str:
        return f"{movie_id}|{date}"

    def list_cached_movies(self) -> list[dict[str, Any]]:
        with self._price_lock:
            items = []
            for key, entry in self._price_cache.items():
                cinemas = entry.get("cinemas") or {}
                with_shows = sum(1 for v in cinemas.values() if v.get("imax_show_count", 0) > 0)
                items.append(
                    {
                        "key": key,
                        "movie_id": entry.get("movie_id"),
                        "movie_name": entry.get("movie_name", ""),
                        "date": entry.get("date", ""),
                        "fetched_at": entry.get("fetched_at", ""),
                        "cinema_count": len(cinemas),
                        "with_shows_count": with_shows,
                    }
                )
        items.sort(key=lambda x: x.get("fetched_at") or "", reverse=True)
        return items

    # ---------- 影片列表（带 10 分钟内存缓存） ----------

    def get_movies(self, keyword: str = "", refresh: bool = False) -> list[dict[str, Any]]:
        kw = (keyword or "").strip()
        if kw:
            crawler = MaoyanCrawler()
            return crawler.search_movie(kw)

        now = time.monotonic()
        with self._movies_lock:
            ts, cached = self._hot_movies_cache
            if not refresh and cached and (now - ts) < 600:
                return list(cached)

        crawler = MaoyanCrawler()
        hot = crawler.get_hot_movies()
        with self._movies_lock:
            self._hot_movies_cache = (now, hot)
        return list(hot)

    # ---------- 启动概览 & 零消耗看板 ----------

    def _get_shp_cinemas(self, coord_source: str = "auto") -> list[dict[str, Any]]:
        return load_imax_cinemas_from_shp(self.shp_path, coord_mode=coord_source)

    def _resolve_dest_coords(
        self,
        shp_c: dict[str, Any],
        price_entry: Optional[dict[str, Any]],
        coord_source: str,
    ) -> tuple[float, float, str, Optional[float]]:
        m_lng = price_entry.get("maoyan_lng") if price_entry else None
        m_lat = price_entry.get("maoyan_lat") if price_entry else None
        diff_m = None
        if m_lng is not None and m_lat is not None:
            diff_m = round(haversine_m(shp_c["gcj_lon"], shp_c["gcj_lat"], float(m_lng), float(m_lat)), 1)
        if coord_source == "maoyan" and m_lng is not None and m_lat is not None:
            return float(m_lng), float(m_lat), "maoyan(GCJ02)", diff_m
        return shp_c["gcj_lon"], shp_c["gcj_lat"], shp_c["coord_note"], diff_m

    def get_bootstrap(self) -> dict[str, Any]:
        cfg = self.get_raw_config()
        router = self._build_router(cfg)
        origin_lonlat, origin_label, origin_resolved = router.resolve_origin_cached_only(cfg["DEFAULT_ORIGIN"])
        shp_cinemas = self._get_shp_cinemas(cfg["COORD_SOURCE"])
        dest_coords = [(c["gcj_lon"], c["gcj_lat"]) for c in shp_cinemas]
        transit_stats = router.get_cache_stats(origin_lonlat, dest_coords)
        specs_map = load_cinema_specs(self.specs_path, self.override_path)
        envelope = compute_screen_envelope(specs_map)
        cached_movies = self.list_cached_movies()
        default_selection = cached_movies[0] if cached_movies else None

        return {
            "config": self.get_public_config(),
            "origin_info": {
                "lon": origin_lonlat[0],
                "lat": origin_lonlat[1],
                "label": origin_label,
                "resolved": origin_resolved,
            },
            "reference_screen": envelope,
            "transit_cache_stats": transit_stats,
            "cached_movies": cached_movies,
            "default_selection": default_selection,
        }

    def build_board(self, movie_id: Optional[int | str] = None, date: str = "") -> dict[str, Any]:
        """严格零外部网络调用：组装 32 家影院规格 + 票价缓存 + 公交最短时间缓存。"""
        cfg = self.get_raw_config()
        router = self._build_router(cfg)
        origin_lonlat, origin_label, origin_resolved = router.resolve_origin_cached_only(cfg["DEFAULT_ORIGIN"])
        shp_cinemas = self._get_shp_cinemas(cfg["COORD_SOURCE"])
        specs_map = load_cinema_specs(self.specs_path, self.override_path)
        envelope = compute_screen_envelope(specs_map)
        max_area_ref = float(envelope["max_area_m2"] or REFERENCE_MAX_SCREEN["area_m2"])

        # 计算所有有效影院的标准竞争排名（按面积降序，面积相同时并列名次）
        area_entries: list[tuple[str, float]] = []
        for shp_c in shp_cinemas:
            nm = shp_c["shp_name"]
            sp = specs_map.get(nm) or {}
            w_m = sp.get("width_m")
            h_m = sp.get("height_m")
            a_m2 = sp.get("area_m2")
            if a_m2 is None and w_m is not None and h_m is not None:
                a_m2 = round(float(w_m) * float(h_m), 2)
            if a_m2 is not None:
                area_entries.append((nm, round(float(a_m2), 2)))

        area_entries.sort(key=lambda pair: -pair[1])
        area_counts: dict[float, int] = {}
        for _, a_val in area_entries:
            area_counts[a_val] = area_counts.get(a_val, 0) + 1
        rank_map: dict[str, tuple[int, bool]] = {}
        prev_area: Optional[float] = None
        curr_rank = 0
        for pos, (nm, a_val) in enumerate(area_entries, start=1):
            if prev_area is None or a_val < prev_area:
                curr_rank = pos
                prev_area = a_val
            rank_map[nm] = (curr_rank, area_counts[a_val] > 1)
        ranked_total = len(area_entries)

        cached_entry: Optional[dict[str, Any]] = None
        if movie_id not in (None, "") and date:
            with self._price_lock:
                cached_entry = self._price_cache.get(self._price_key(movie_id, date))

        price_cinemas = (cached_entry or {}).get("cinemas") or {}
        dest_coords: list[tuple[float, float]] = []
        items: list[dict[str, Any]] = []
        districts: set[str] = set()

        for shp_c in shp_cinemas:
            name = shp_c["shp_name"]
            spec = specs_map.get(name) or {}
            p_info = price_cinemas.get(name)
            dest_lon, dest_lat, coord_note, coord_diff_m = self._resolve_dest_coords(
                shp_c, p_info, cfg["COORD_SOURCE"]
            )
            dest_coords.append((dest_lon, dest_lat))

            straight_km = round(
                haversine_m(origin_lonlat[0], origin_lonlat[1], dest_lon, dest_lat) / 1000.0,
                2,
            )
            t_info = router.get_cached_transit(origin_lonlat, (dest_lon, dest_lat))

            imax_shows = (p_info or {}).get("imax_shows") or []
            maoyan_laser = any("激光" in (s.get("hall") or "") for s in imax_shows)
            if p_info and p_info.get("maoyan_laser_detected"):
                maoyan_laser = True

            addr = (p_info or {}).get("maoyan_addr") or ""
            district = _extract_district(addr, name)
            districts.add(district)

            width_m = spec.get("width_m")
            height_m = spec.get("height_m")
            rect_area_m2 = (
                round(float(width_m) * float(height_m), 2)
                if width_m is not None and height_m is not None
                else None
            )
            area_m2 = spec.get("area_m2") if spec.get("area_m2") is not None else rect_area_m2
            area_pct = (
                round(float(area_m2) / max_area_ref * 100.0, 1)
                if area_m2 is not None
                else None
            )
            rank_info = rank_map.get(name)
            size_rank = rank_info[0] if rank_info else None
            size_rank_tied = rank_info[1] if rank_info else False

            # 显示等级标签：若猫眼已明确标激光而静态库仍为氙灯，则提示升级
            tier = spec.get("tier", "XENON")
            tier_label = spec.get("tier_label", "数字氙灯 Xenon")
            tier_rank = int(spec.get("tier_rank", 3))
            if tier == "XENON" and maoyan_laser:
                effective_tier_label = "已升级激光(猫眼实测)"
                effective_tier_rank = 2
            else:
                effective_tier_label = tier_label
                effective_tier_rank = tier_rank

            row: dict[str, Any] = {
                "shp_name": name,
                "row_index": shp_c["row_index"],
                "district": district,
                "imax_system_shp": shp_c["imax_system"],
                "sca": shp_c["sca"],
                # 规格
                "width_m": width_m,
                "height_m": height_m,
                "area_m2": area_m2,
                "rect_area_m2": rect_area_m2,
                "size_rank": size_rank,
                "size_ranked_total": ranked_total,
                "size_rank_tied": size_rank_tied,
                "area_pct_of_max": area_pct,
                "aspect_ratio": spec.get("aspect_ratio") or "",
                "tier": tier,
                "tier_rank": effective_tier_rank,
                "tier_label": effective_tier_label,
                "static_tier_label": tier_label,
                "sound": spec.get("sound") or "",
                "seats": spec.get("seats"),
                "upgrade_note": spec.get("upgrade_note") or "",
                "spec_source": spec.get("source") or "",
                "user_edited": bool(spec.get("user_edited")),
                "maoyan_laser_detected": maoyan_laser,
                # 猫眼票价
                "maoyan_cinema_id": (p_info or {}).get("cinema_id"),
                "maoyan_name": (p_info or {}).get("maoyan_name") or "",
                "maoyan_addr": addr,
                "price_loaded": p_info is not None,
                "imax_show_count": int((p_info or {}).get("imax_show_count") or 0),
                "imax_min_price": (p_info or {}).get("imax_min_price"),
                "imax_max_price": (p_info or {}).get("imax_max_price"),
                "imax_avg_price": (p_info or {}).get("imax_avg_price"),
                "imax_min_vip_price": (p_info or {}).get("imax_min_vip_price"),
                "show_times_summary": (p_info or {}).get("show_times_summary") or "",
                "available_dates": (p_info or {}).get("available_dates") or [],
                "imax_shows": imax_shows,
                # 坐标 & 距离
                "dest_lon": round(dest_lon, 6),
                "dest_lat": round(dest_lat, 6),
                "coord_note": coord_note,
                "coord_diff_m": coord_diff_m,
                "straight_km": straight_km,
                # 公交最短时间缓存
                "transit_cached": t_info is not None,
                "transit_provider": (t_info or {}).get("provider") or "",
                "transit_km": (t_info or {}).get("transit_km"),
                "transit_min": (t_info or {}).get("transit_min"),
                "transit_cost_yuan": (t_info or {}).get("transit_cost_yuan"),
                "walking_m": (t_info or {}).get("walking_m"),
                "transfer_count": (t_info or {}).get("transfer_count"),
                "candidate_count": (t_info or {}).get("candidate_count"),
                "route_summary": (t_info or {}).get("route_summary") or "",
                "transit_fetched_at": (t_info or {}).get("fetched_at"),
            }
            row["value_score"] = _compute_value_score(row)
            items.append(row)

        transit_stats = router.get_cache_stats(origin_lonlat, dest_coords)
        valid_prices = [x["imax_min_price"] for x in items if x["imax_min_price"] is not None]
        valid_times = [x["transit_min"] for x in items if x["transit_min"] is not None]
        valid_areas = [x["area_m2"] for x in items if x["area_m2"] is not None]

        return {
            "movie": {
                "movie_id": (cached_entry or {}).get("movie_id") or (int(movie_id) if str(movie_id or "").isdigit() else None),
                "movie_name": (cached_entry or {}).get("movie_name") or "",
                "date": date or (cached_entry or {}).get("date") or "",
                "price_cached": cached_entry is not None,
                "price_fetched_at": (cached_entry or {}).get("fetched_at"),
            },
            "config": self.get_public_config(),
            "origin_info": {
                "lon": origin_lonlat[0],
                "lat": origin_lonlat[1],
                "label": origin_label,
                "resolved": origin_resolved,
            },
            "reference_screen": envelope,
            "transit_cache_stats": transit_stats,
            "districts": sorted(districts),
            "summary": {
                "total_cinemas": len(items),
                "with_shows_count": sum(1 for x in items if x["imax_show_count"] > 0),
                "lowest_price": min(valid_prices) if valid_prices else None,
                "fastest_transit_min": min(valid_times) if valid_times else None,
                "largest_area_m2": max(valid_areas) if valid_areas else None,
                "laser_count": sum(
                    1 for x in items if x["tier"] in ("COLA_12CH", "LASER_XT") or x["maoyan_laser_detected"]
                ),
            },
            "cinemas": items,
        }

    # ---------- 后台抓价（同步可复用 + 异步任务） ----------

    def crawl_single_cinema_price(
        self,
        shp_name: str,
        movie_id: int,
        movie_name: str,
        date: str,
        crawler: Optional[MaoyanCrawler] = None,
    ) -> dict[str, Any]:
        """单家影院按需刷新猫眼 IMAX 票价并立即落盘（温和低频，减少触发风控概率）。"""
        name = (shp_name or "").strip()
        if not name:
            raise ValueError("影院名称不能为空")
        client = crawler or MaoyanCrawler()
        cid = KNOWN_SHP_TO_MAOYAN_ID.get(name)
        if cid is None:
            maoyan_cinemas = client.fetch_gz_imax_cinemas(date)
            mc, _ratio, _mtype = match_shp_to_maoyan(name, maoyan_cinemas)
            if mc is None:
                raise ValueError(f"未匹配到影院 [{name}] 的猫眼 ID")
            cid = int(mc["id"])

        info = client.fetch_cinema_imax_shows(int(cid), int(movie_id), date)
        info["maoyan_laser_detected"] = any(
            "激光" in (s.get("hall") or "") for s in info.get("imax_shows") or []
        )
        now_str = time.strftime("%Y-%m-%d %H:%M:%S")
        key = self._price_key(movie_id, date)
        with self._price_lock:
            entry = dict(self._price_cache.get(key) or {})
            cinemas_data = dict(entry.get("cinemas") or {})
            cinemas_data[name] = info
            entry.update(
                {
                    "movie_id": int(movie_id),
                    "movie_name": movie_name or entry.get("movie_name") or f"影片{movie_id}",
                    "date": date,
                    "fetched_at": now_str,
                    "cinemas": cinemas_data,
                }
            )
            self._price_cache[key] = entry
            self._save_price_cache()

        return {
            "shp_name": name,
            "cinema_id": int(cid),
            "imax_show_count": info.get("imax_show_count", 0),
            "imax_min_price": info.get("imax_min_price"),
            "fetched_at": now_str,
        }

    def crawl_prices_sync(
        self,
        movie_id: int,
        movie_name: str,
        date: str,
        on_progress: Optional[Any] = None,
        crawler: Optional[MaoyanCrawler] = None,
    ) -> dict[str, Any]:
        """抓取 32 家 SHP 影院某片指定日期的猫眼 IMAX 场次与票价（逐家立即落盘，断点不丢）。"""
        cfg = self.get_raw_config()
        shp_cinemas = self._get_shp_cinemas(cfg["COORD_SOURCE"])
        client = crawler or MaoyanCrawler()

        # 仅在存在未知影院时才请求 cinemaList，减少无谓请求
        need_list = any(c["shp_name"] not in KNOWN_SHP_TO_MAOYAN_ID for c in shp_cinemas)
        maoyan_cinemas = client.fetch_gz_imax_cinemas(date) if need_list else []

        key = self._price_key(movie_id, date)
        with self._price_lock:
            prev_entry = self._price_cache.get(key) or {}
            cinemas_data: dict[str, dict[str, Any]] = dict(prev_entry.get("cinemas") or {})

        total = len(shp_cinemas)
        matched_count = 0
        with_shows_count = 0

        for idx, shp_c in enumerate(shp_cinemas, start=1):
            name = shp_c["shp_name"]
            cid = KNOWN_SHP_TO_MAOYAN_ID.get(name)
            if cid is None:
                mc, _ratio, _mtype = match_shp_to_maoyan(name, maoyan_cinemas)
                cid = int(mc["id"]) if mc is not None else None

            if cid is None:
                info: dict[str, Any] = {
                    "cinema_id": None,
                    "maoyan_name": "",
                    "maoyan_addr": "",
                    "maoyan_lng": None,
                    "maoyan_lat": None,
                    "available_dates": [],
                    "imax_shows": [],
                    "imax_show_count": 0,
                    "imax_min_price": None,
                    "imax_max_price": None,
                    "imax_avg_price": None,
                    "imax_min_vip_price": None,
                    "maoyan_laser_detected": False,
                    "show_times_summary": "未匹配到猫眼影院",
                }
            else:
                matched_count += 1
                info = client.fetch_cinema_imax_shows(int(cid), int(movie_id), date)
                info["maoyan_laser_detected"] = any(
                    "激光" in (s.get("hall") or "") for s in info.get("imax_shows") or []
                )
                if info["imax_show_count"] > 0:
                    with_shows_count += 1

            # 每完成 1 家即刻写入本地缓存，遇到风控中止也不丢失前面已抓到的数据
            cinemas_data[name] = info
            now_str = time.strftime("%Y-%m-%d %H:%M:%S")
            with self._price_lock:
                self._price_cache[key] = {
                    "movie_id": int(movie_id),
                    "movie_name": movie_name,
                    "date": date,
                    "fetched_at": now_str,
                    "cinemas": cinemas_data,
                }
                self._save_price_cache()

            if on_progress:
                on_progress(idx, total, name, info)

        return {
            "movie_id": int(movie_id),
            "movie_name": movie_name,
            "date": date,
            "total": total,
            "matched": matched_count,
            "with_shows": with_shows_count,
            "fetched_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }

    def start_price_crawl_task(self, movie_id: int, movie_name: str, date: str) -> dict[str, Any]:
        running = self.tasks.has_running("price_crawl")
        if running:
            return running
        tid = self.tasks.create("price_crawl", total=32, message=f"准备抓取《{movie_name}》({date})...")

        def _worker() -> None:
            try:
                def _prog(done: int, total: int, name: str, info: dict[str, Any]) -> None:
                    cnt = info.get("imax_show_count", 0)
                    p_txt = f"¥{info['imax_min_price']}" if info.get("imax_min_price") is not None else "无排片"
                    self.tasks.update(
                        tid,
                        done=done,
                        total=total,
                        message=f"[{done}/{total}] {name} · {cnt}场 ({p_txt})",
                    )

                res = self.crawl_prices_sync(int(movie_id), movie_name, date, on_progress=_prog)
                self.tasks.finish(
                    tid,
                    result=res,
                    message=f"已完成抓取：《{movie_name}》共 {res['with_shows']}/{res['total']} 家影院有 IMAX 排片",
                )
            except RiskControlError as exc:
                self.tasks.fail(tid, str(exc))
            except Exception as exc:
                logger.exception("抓价任务失败")
                self.tasks.fail(tid, f"抓取失败: {exc}")

        threading.Thread(target=_worker, daemon=True).start()
        return self.tasks.get(tid) or {"id": tid}

    # ---------- 后台批量获取公共交通最短时间（省额度缓存） ----------

    def start_transit_fetch_task(self, mode: str = "missing") -> dict[str, Any]:
        cfg = self.get_raw_config()
        router = self._build_router(cfg)
        if not router.has_key:
            raise ValueError(
                f"尚未配置 {cfg['MAP_PROVIDER'].upper()} 的 API Key / AK，请先在右上角「设置」中填入。"
            )
        running = self.tasks.has_running("transit_fetch")
        if running:
            return running

        refresh = mode == "all"
        tid = self.tasks.create("transit_fetch", total=32, message="正在解析出发地并检查本地缓存...")

        def _worker() -> None:
            api_calls = 0
            try:
                origin_lonlat, origin_label, resolved = router.resolve_origin_cached_only(cfg["DEFAULT_ORIGIN"])
                if not resolved:
                    origin_lonlat, origin_label = router.resolve_origin(cfg["DEFAULT_ORIGIN"], use_cache=True)
                    api_calls += 1

                shp_cinemas = self._get_shp_cinemas(cfg["COORD_SOURCE"])
                # 若选了仅补齐缺失，先过滤出未命中缓存的目标，避免无效进度空转
                targets: list[dict[str, Any]] = []
                skipped = 0
                for c in shp_cinemas:
                    dc = (c["gcj_lon"], c["gcj_lat"])
                    if not refresh and router.has_cached_route(origin_lonlat, dc):
                        skipped += 1
                        continue
                    targets.append(c)

                total = len(targets)
                self.tasks.update(
                    tid,
                    done=0,
                    total=total,
                    api_calls=api_calls,
                    message=f"起点 {origin_label}：已命中缓存 {skipped} 家，待请求 {total} 家",
                )
                if total == 0:
                    self.tasks.finish(
                        tid,
                        result={"fetched": 0, "skipped": skipped, "api_calls": api_calls},
                        message=f"全部 {skipped} 家影院已命中本地缓存，本次消耗 {api_calls} 次 API",
                    )
                    return

                fetched = 0
                target_date = datetime.date.today().strftime("%Y-%m-%d")
                for idx, c in enumerate(targets, start=1):
                    dc = (c["gcj_lon"], c["gcj_lat"])
                    res = router.plan_transit(origin_lonlat, dc, target_date=target_date, refresh=refresh)
                    if not res.get("cached"):
                        api_calls += 1
                    fetched += 1
                    t_txt = f"{res['transit_min']}分钟" if res.get("transit_min") is not None else "无方案"
                    self.tasks.update(
                        tid,
                        done=idx,
                        total=total,
                        api_calls=api_calls,
                        message=f"[{idx}/{total}] {c['shp_name']} · 最短 {t_txt} (累计消耗 {api_calls} 次API)",
                    )

                self.tasks.finish(
                    tid,
                    result={"fetched": fetched, "skipped": skipped, "api_calls": api_calls},
                    message=f"公交最短时间已缓存：新增/更新 {fetched} 家，复用缓存 {skipped} 家（本次消耗 {api_calls} 次 API）",
                )
            except Exception as exc:
                logger.exception("公交缓存任务失败")
                self.tasks.fail(tid, f"请求中断（已完成部分已自动保存，已消耗 {api_calls} 次 API）: {exc}")

        threading.Thread(target=_worker, daemon=True).start()
        return self.tasks.get(tid) or {"id": tid}

    # ---------- 用户自定义影院规格 ----------

    def update_spec(self, payload: dict[str, Any]) -> dict[str, Any]:
        name = str(payload.get("shp_name") or "").strip()
        return save_user_spec_override(name, payload, override_path=self.override_path)

    # ---------- 报表导出 ----------

    def export_report(
        self,
        movie_id: Optional[int | str],
        date: str,
        fmt: str = "xlsx",
    ) -> tuple[bytes, str, str]:
        board = self.build_board(movie_id=movie_id, date=date)
        movie_name = board["movie"]["movie_name"] or "未选影片"
        safe_movie = re.sub(r'[\\/:*?"<>|\s]+', "", movie_name)[:40] or "未选影片"
        tag = datetime.date.today().strftime("%Y%m%d")

        summary_rows = []
        detail_rows = []
        for c in board["cinemas"]:
            rank_label = (
                f"#{c['size_rank']}{'(并列)' if c.get('size_rank_tied') else ''} / {c.get('size_ranked_total', 31)}"
                if c.get("size_rank") is not None
                else "待核实"
            )
            summary_rows.append(
                {
                    "影院名称(SHP)": c["shp_name"],
                    "行政区": c["district"],
                    "IMAX等级": c["tier_label"],
                    "声道": c["sound"],
                    "银幕尺寸排名": rank_label,
                    "银幕宽(m)": c["width_m"],
                    "银幕高(m)": c["height_m"],
                    "银幕面积(m²)": c["area_m2"],
                    "比例": c["aspect_ratio"],
                    "占最大幕比例(%)": c["area_pct_of_max"],
                    "综合推荐分": c["value_score"],
                    "猫眼影院名": c["maoyan_name"],
                    "猫眼地址": c["maoyan_addr"],
                    "目标电影": movie_name,
                    "观影日期": date,
                    "IMAX场次数": c["imax_show_count"],
                    "IMAX最低价(元)": c["imax_min_price"],
                    "IMAX最高价(元)": c["imax_max_price"],
                    "IMAX均价(元)": c["imax_avg_price"],
                    "IMAX最低会员价(元)": c["imax_min_vip_price"],
                    "IMAX场次明细": c["show_times_summary"],
                    "出发地": board["origin_info"]["label"],
                    "公交最短耗时(分钟)": c["transit_min"],
                    "公共交通距离(km)": c["transit_km"],
                    "公交预估票价(元)": c["transit_cost_yuan"],
                    "换乘次数": c["transfer_count"],
                    "步行距离(m)": c["walking_m"],
                    "推荐公交换乘路线": c["route_summary"],
                    "直线距离(km)": c["straight_km"],
                    "目标经度(GCJ02)": c["dest_lon"],
                    "目标纬度(GCJ02)": c["dest_lat"],
                    "坐标来源说明": c["coord_note"],
                    "规格来源/备注": f"{c['spec_source']} {c['upgrade_note']}".strip(),
                }
            )
            for sh in c["imax_shows"]:
                detail_rows.append(
                    {
                        "影院": c["shp_name"],
                        "IMAX等级": c["tier_label"],
                        "银幕尺寸排名": rank_label,
                        "银幕尺寸": f"{c['width_m']}×{c['height_m']}m" if c["width_m"] and c["height_m"] else "待核实",
                        "放映日期": sh["show_date"],
                        "开场时间": sh["show_time"],
                        "语言版本": f"{sh['lang']} {sh['version']}".strip(),
                        "影厅名": sh["hall"],
                        "普通售价(元)": sh["sell_price"],
                        "会员/折扣价(元)": sh["vip_price"],
                        "公交最短耗时(分钟)": c["transit_min"],
                        "公交距离(km)": c["transit_km"],
                        "直线距离(km)": c["straight_km"],
                    }
                )

        summary_df = pd.DataFrame(summary_rows)
        detail_df = pd.DataFrame(detail_rows)

        if fmt.lower() == "csv":
            csv_bytes = summary_df.to_csv(index=False).encode("utf-8-sig")
            filename = f"广州IMAX选厅对比_{tag}v1_{safe_movie}.csv"
            return csv_bytes, "text/csv; charset=utf-8", filename

        xlsx_bytes = _export_excel_bytes(summary_df, detail_df)
        filename = f"广州IMAX选厅对比_{tag}v1_{safe_movie}.xlsx"
        return (
            xlsx_bytes,
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            filename,
        )
