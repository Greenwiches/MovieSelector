"""猫眼电影爬虫模块：影片查询、广州 IMAX 影院精确匹配、IMAX 厅场次与票价抓取。"""

from __future__ import annotations

import logging
import random
import re
import time
from difflib import SequenceMatcher
from typing import Any, Optional

import requests

from font_decoder import StoneFontDecoder, extract_woff_url

logger = logging.getLogger(__name__)

GUANGZHOU_CITY_ID = 20
IMAX_HALL_TYPE_ID = 2

_BASE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (iPhone; CPU iPhone OS 16_0 like Mac OS X) "
        "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.0 Mobile/15E148 Safari/604.1"
    ),
    "Referer": "https://m.maoyan.com/",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-CN,zh;q=0.9",
}

# 经实测核验的全部 32 家广州 IMAX 影院 SHP 名称 -> 猫眼影院 ID 精确映射表
# （单家按需刷新与全量刷新可直接命中 ID，免去反复拉取 cinemaList，减少触发风控概率）
KNOWN_SHP_TO_MAOYAN_ID: dict[str, int] = {
    "广州美亚影城(云门店)": 26972,
    "广州飞扬影城(IMAX激光乐峰店)": 7256,
    "广州金逸影城(海珠城激光IMAX店)": 15069,
    "广州寰映影城(天河环贸店)": 37842,
    "广州寰映影城(金茂广场店)": 38216,
    "广州CGV影城(永旺店)": 15803,
    "广州金逸影城(从化远达汇聚IMAX店)": 39085,
    "广州横店电影城(荔湾健康港店)": 39723,
    "广州金逸影城(百信西区IMAX店)": 26277,  # 已更名为 金逸影城（白云万象汇IMAX店），距原址约380m
    "广州金逸·永汉影城(荔胜广百广场IMAX店)": 26858,
    "广州万达影城(天河智慧城广百广场店)": 26902,
    "广州万达影城(花都融創茂店)": 27374,  # 繁转简：花都融创茂
    "广州中影南方影城(IMAX科韵路店)": 35845,
    "广州万达影城(南岗万达广场店)": 36068,  # 万达影城（广州黄埔南岗IMAX店），防止误配为萝岗万达 13388
    "广州金逸影城(光美三溪IMAX店)": 36359,
    "广州CGV影城(悦汇城店]": 36373,  # 清洗右方括号
    "广州金逸影城(三溪美林天地IMAX店)": 37692,
    "广州万达影城(白云万达广场店)": 59,
    "广州博纳UAIMAX花城汇电影城原广州UA花城汇影城": 1676,  # 去除历史别名后缀
    "广州万达影城(增城万达广场店)": 9600,
    "广州万达影城(番禺万达广场店)": 10602,
    "广州万达影城(南沙万达广场店)": 14443,
    "广州飞扬影城(正佳IMAX店)": 207,
    "广州百丽言影城(IMAX猎德igc店)": 16407,  # 百丽宫IMAX影城（猎德igc店）
    "广州金逸影城(太阳城IMAX店)": 106,
    "广州金逸影城(光美沙湾IMAX店)": 8277,
    "广州万达影城(万胜围店)": 16769,
    "广州卢米埃影城(合生店)": 17312,
    "广州金逸影城(光美大石IMAX店)": 8608,
    "广州万达影城(亚运城广场店)": 24637,
    "广州飞扬影城(北京路IMAX店)": 25313,
    "广州万达影城(新塘万达广场店)": 26106,
}


class RiskControlError(RuntimeError):
    """检测到猫眼风控/验证码/访问受限时抛出，严禁绕过验证。"""


def normalize_cinema_name(name: str) -> str:
    """清洗并归一化影院名称以便模糊匹配。"""
    s = (name or "").replace("\r", "").replace("\n", "").replace(" ", "")
    s = s.replace("（", "(").replace("）", ")").replace("]", ")")
    s = s.replace("百丽言", "百丽宫").replace("融創茂", "融创茂")
    s = re.sub(r"原广州.*", "", s)
    s = re.sub(r"^广州", "", s)
    s = re.sub(r"IMAX|激光|电影城|影城|广场|店|\(|\)|·", "", s, flags=re.I)
    return s.lower()


def _check_risk_response(resp: requests.Response) -> None:
    """检查响应是否命中风控或人机验证页。"""
    if resp.status_code in (403, 429):
        raise RiskControlError(
            f"猫眼接口返回 HTTP {resp.status_code}（疑似触发访问频率限制或风控），请稍后再试。"
        )
    if resp.url and any(k in resp.url.lower() for k in ("verify", "captcha", "passport")):
        raise RiskControlError(
            f"猫眼请求被重定向到验证页面 ({resp.url})，请稍后重试或切换网络环境。"
        )
    content_type = (resp.headers.get("Content-Type") or "").lower()
    if "html" in content_type:
        head = resp.text[:600]
        if any(k in head for k in ("验证", "captcha", "美团安全", "请完成")):
            raise RiskControlError(
                "猫眼返回了人机验证/安全验证页面，已立即中止抓取（不绕过验证）。"
            )


def _safe_float(val: Any) -> Optional[float]:
    if val in (None, "", []):
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def match_shp_to_maoyan(
    shp_name: str,
    maoyan_cinemas: list[dict[str, Any]],
    min_ratio: float = 0.65,
) -> tuple[Optional[dict[str, Any]], float, str]:
    """将一条 SHP 影院名称精确匹配到猫眼广州 IMAX 影院列表。

    返回: `(匹配到的猫眼影院字典或 None, 相似度, 匹配方式说明)`
    """
    clean_shp = shp_name.replace("\r", "").replace("\n", "").strip()
    by_id = {int(c["id"]): c for c in maoyan_cinemas if "id" in c}

    # 1. 优先命中经过人工校验的精确 ID 映射
    known_id = KNOWN_SHP_TO_MAOYAN_ID.get(clean_shp)
    if known_id is not None and known_id in by_id:
        return by_id[known_id], 1.0, "exact_alias_id"

    # 2. 归一化名称相似度匹配
    norm_shp = normalize_cinema_name(clean_shp)
    best_cinema: Optional[dict[str, Any]] = None
    best_ratio = 0.0
    for c in maoyan_cinemas:
        norm_c = normalize_cinema_name(c.get("nm", ""))
        ratio = SequenceMatcher(None, norm_shp, norm_c).ratio()
        if ratio > best_ratio:
            best_ratio = ratio
            best_cinema = c

    # 特殊别名补充：北京路飞扬影城IMAX店（归一化后相似度约 0.60）
    if best_cinema is not None and best_ratio < min_ratio:
        if "北京路" in clean_shp and "飞扬" in clean_shp and "北京路" in best_cinema.get("nm", "") and "飞扬" in best_cinema.get("nm", ""):
            return best_cinema, best_ratio, "keyword_fallback"
        logger.warning(
            "SHP 影院 [%s] 最高匹配度仅 %.2f (候选: %s)，未采纳",
            clean_shp,
            best_ratio,
            best_cinema.get("nm") if best_cinema else "无",
        )
        return None, best_ratio, "unmatched"

    return best_cinema, best_ratio, "fuzzy_name"


class MaoyanCrawler:
    """猫眼移动端 AJAX 接口封装（含节流、重试与风控检测）。"""

    def __init__(
        self,
        city_id: int = GUANGZHOU_CITY_ID,
        timeout: int = 10,
        max_retries: int = 2,
        delay_range: tuple[float, float] = (1.2, 2.0),
        font_decoder: Optional[StoneFontDecoder] = None,
    ) -> None:
        self.city_id = city_id
        self.timeout = timeout
        self.max_retries = max_retries
        self.delay_range = delay_range
        self.session = requests.Session()
        self.session.headers.update(_BASE_HEADERS)
        self.font_decoder = font_decoder or StoneFontDecoder()
        self._last_req_ts = 0.0

    def _throttle(self) -> None:
        if self._last_req_ts > 0:
            gap = random.uniform(*self.delay_range)
            elapsed = time.monotonic() - self._last_req_ts
            if elapsed < gap:
                time.sleep(gap - elapsed)
        self._last_req_ts = time.monotonic()

    def _get_json(self, url: str, params: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        last_err: Optional[Exception] = None
        for attempt in range(self.max_retries + 1):
            self._throttle()
            try:
                resp = self.session.get(url, params=params, timeout=self.timeout)
                _check_risk_response(resp)
                resp.raise_for_status()
                return resp.json()
            except RiskControlError:
                raise
            except Exception as exc:
                last_err = exc
                if attempt < self.max_retries:
                    backoff = 0.8 * (attempt + 1)
                    logger.warning("请求失败(%s/%s): %s，%.1fs 后重试", attempt + 1, self.max_retries + 1, exc, backoff)
                    time.sleep(backoff)
        raise RuntimeError(f"猫眼接口请求失败: {url} | 最后错误: {last_err}") from last_err

    def get_hot_movies(self) -> list[dict[str, Any]]:
        """获取当前热映电影列表。"""
        data = self._get_json("https://m.maoyan.com/ajax/movieOnInfoList")
        movies = data.get("movieList") or []
        return [
            {
                "id": int(m["id"]),
                "name": str(m.get("nm") or "").strip(),
                "version": str(m.get("version") or "").strip(),
                "release_date": str(m.get("rt") or "").strip(),
                "score": m.get("sc"),
                "has_imax": "IMAX" in str(m.get("version") or "").upper(),
            }
            for m in movies
            if m.get("id") is not None
        ]

    def search_movie(self, keyword: str) -> list[dict[str, Any]]:
        """先查热映列表，未命中再调用猫眼搜索接口返回候选影片。"""
        kw = keyword.strip()
        if not kw:
            return []

        hot = self.get_hot_movies()
        exact = [m for m in hot if m["name"].lower() == kw.lower()]
        if exact:
            return exact
        contains = [m for m in hot if kw.lower() in m["name"].lower()]
        if contains:
            return contains

        data = self._get_json(
            "https://m.maoyan.com/ajax/search",
            params={"kw": kw, "cityId": self.city_id, "stype": -1},
        )
        raw_list = (data.get("movies") or {}).get("list") or []
        results: list[dict[str, Any]] = []
        for m in raw_list:
            if m.get("id") is None:
                continue
            ver = str(m.get("ver") or m.get("version") or "").strip()
            results.append(
                {
                    "id": int(m["id"]),
                    "name": str(m.get("nm") or "").strip(),
                    "version": ver,
                    "release_date": str(m.get("rt") or "").strip(),
                    "score": m.get("sc"),
                    "has_imax": "IMAX" in ver.upper(),
                }
            )
        return results

    def fetch_gz_imax_cinemas(self, day: str) -> list[dict[str, Any]]:
        """分页拉取广州全部支持 IMAX 厅的猫眼影院。"""
        cinemas: list[dict[str, Any]] = []
        seen_ids: set[int] = set()
        offset = 0
        limit = 20
        while True:
            data = self._get_json(
                "https://m.maoyan.com/ajax/cinemaList",
                params={
                    "day": day,
                    "offset": offset,
                    "limit": limit,
                    "cityId": self.city_id,
                    "hallType": IMAX_HALL_TYPE_ID,
                },
            )
            batch = data.get("cinemas") or []
            if not batch:
                break
            for c in batch:
                cid = int(c["id"])
                if cid not in seen_ids:
                    seen_ids.add(cid)
                    cinemas.append(c)
            paging = data.get("paging") or {}
            if not paging.get("hasMore"):
                break
            offset += len(batch)
            if offset > 200:
                break
        return cinemas

    def fetch_cinema_imax_shows(
        self,
        cinema_id: int,
        movie_id: int,
        target_date: str,
    ) -> dict[str, Any]:
        """抓取指定影院某部电影在目标日期的全部 IMAX 厅场次与精确票价。"""
        data = self._get_json(
            "https://m.maoyan.com/ajax/cinemaDetail",
            params={"cinemaId": cinema_id, "movieId": movie_id},
        )
        cdata = data.get("cinemaData") or {}
        cinema_info = {
            "cinema_id": int(cinema_id),
            "maoyan_name": str(cdata.get("nm") or "").strip(),
            "maoyan_addr": str(cdata.get("addr") or "").strip(),
            "maoyan_lng": _safe_float(cdata.get("lng")),
            "maoyan_lat": _safe_float(cdata.get("lat")),
        }

        css_source = (data.get("stone") or {}).get("cssSource") or ""
        woff_url = extract_woff_url(css_source)
        char_map: Optional[dict[int, str]] = None
        if woff_url:
            try:
                char_map = self.font_decoder.get_map_for_url(
                    woff_url, session=self.session, timeout=self.timeout
                )
            except Exception as exc:
                logger.warning("影院 %s 字体解析失败 (%s): %s", cinema_id, woff_url, exc)

        movies = (data.get("showData") or {}).get("movies") or []
        target_movie = next((m for m in movies if int(m.get("id", -1)) == int(movie_id)), None)
        if not target_movie:
            return {
                **cinema_info,
                "available_dates": [],
                "imax_shows": [],
                "imax_show_count": 0,
                "imax_min_price": None,
                "imax_max_price": None,
                "imax_avg_price": None,
                "imax_min_vip_price": None,
                "show_times_summary": "该影院当前无此影片排片",
            }

        shows_by_date = target_movie.get("shows") or []
        available_dates = [str(s.get("showDate")) for s in shows_by_date if s.get("showDate")]
        day_block = next((s for s in shows_by_date if s.get("showDate") == target_date), None)
        if not day_block:
            note = (
                f"{target_date} 无排片（可选日期: {', '.join(available_dates)}）"
                if available_dates
                else f"{target_date} 无排片"
            )
            return {
                **cinema_info,
                "available_dates": available_dates,
                "imax_shows": [],
                "imax_show_count": 0,
                "imax_min_price": None,
                "imax_max_price": None,
                "imax_avg_price": None,
                "imax_min_vip_price": None,
                "show_times_summary": note,
            }

        imax_shows: list[dict[str, Any]] = []
        for p in day_block.get("plist") or []:
            hall = str(p.get("th") or "").strip()
            version = str(p.get("tp") or "").strip()
            if "IMAX" not in hall.upper() and "IMAX" not in version.upper():
                continue
            sell_price = self.font_decoder.decode_price_html(p.get("sellPr"), char_map)
            if sell_price is None:
                sell_price = self.font_decoder.decode_price_html(p.get("baseSellPrice"), char_map)
            vip_price = _safe_float(p.get("vipPrice"))
            imax_shows.append(
                {
                    "show_date": str(p.get("dt") or target_date),
                    "show_time": str(p.get("tm") or "").strip(),
                    "lang": str(p.get("lang") or "").strip(),
                    "version": version,
                    "hall": hall,
                    "sell_price": round(sell_price, 2) if sell_price is not None else None,
                    "vip_price": round(vip_price, 2) if vip_price is not None else None,
                    "extra_desc": str(p.get("extraDesc") or "").strip(),
                }
            )

        sell_prices = [s["sell_price"] for s in imax_shows if s["sell_price"] is not None]
        vip_prices = [s["vip_price"] for s in imax_shows if s["vip_price"] is not None]
        summary_parts = []
        for s in imax_shows:
            p_txt = f"¥{s['sell_price']:.1f}" if s["sell_price"] is not None else "价格待核"
            summary_parts.append(f"{s['show_time']}({p_txt})")

        return {
            **cinema_info,
            "available_dates": available_dates,
            "imax_shows": imax_shows,
            "imax_show_count": len(imax_shows),
            "imax_min_price": round(min(sell_prices), 2) if sell_prices else None,
            "imax_max_price": round(max(sell_prices), 2) if sell_prices else None,
            "imax_avg_price": round(sum(sell_prices) / len(sell_prices), 2) if sell_prices else None,
            "imax_min_vip_price": round(min(vip_prices), 2) if vip_prices else None,
            "show_times_summary": " / ".join(summary_parts) if summary_parts else f"{target_date} 无 IMAX 场次",
        }
