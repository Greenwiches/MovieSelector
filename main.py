"""广州 IMAX 影院票价与公共交通行程对比脚本（CLI 主入口）。"""

from __future__ import annotations

import argparse
import datetime
import logging
import os
import re
import sys
from pathlib import Path
from typing import Any, Optional

import pandas as pd

from coord_utils import DEFAULT_SHP_PATH, haversine_m, load_imax_cinemas_from_shp
from maoyan_crawler import MaoyanCrawler, RiskControlError, match_shp_to_maoyan
from transit_router import DEFAULT_ORIGIN_NAME, TransitRouter

PROJECT_DIR = Path(__file__).resolve().parent
DEFAULT_OUTPUT_DIR = PROJECT_DIR / "output"
DEFAULT_ENV_PATH = PROJECT_DIR / ".env"


def load_dotenv_simple(env_path: Path = DEFAULT_ENV_PATH) -> dict[str, str]:
    """零依赖读取本地 `.env` 键值文件（不覆盖已有环境变量）。"""
    loaded: dict[str, str] = {}
    if not env_path.exists():
        return loaded
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        key = k.strip()
        val = v.strip().strip('"').strip("'")
        if key:
            loaded[key] = val
            os.environ.setdefault(key, val)
    return loaded


def default_target_date(now: Optional[datetime.datetime] = None) -> str:
    """晚于 22:00 时默认查询明天日期，避免深夜查当天无场次。"""
    dt = now or datetime.datetime.now()
    if dt.hour >= 22:
        return (dt.date() + datetime.timedelta(days=1)).strftime("%Y-%m-%d")
    return dt.date().strftime("%Y-%m-%d")


def sanitize_filename_part(text: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\s]+', "", text or "未命名影片")
    return cleaned[:40] or "未命名影片"


def next_versioned_paths(output_dir: Path, movie_name: str, date_tag: Optional[str] = None) -> tuple[Path, Path]:
    """按 `广州IMAX票价与公交行程_YYYYMMDDvN_<电影名>.{xlsx,csv}` 生成不覆盖已有文件的路径。"""
    output_dir.mkdir(parents=True, exist_ok=True)
    tag = date_tag or datetime.date.today().strftime("%Y%m%d")
    safe_movie = sanitize_filename_part(movie_name)
    version = 1
    while True:
        stem = f"广州IMAX票价与公交行程_{tag}v{version}_{safe_movie}"
        xlsx_path = output_dir / f"{stem}.xlsx"
        csv_path = output_dir / f"{stem}.csv"
        if not xlsx_path.exists() and not csv_path.exists():
            return xlsx_path, csv_path
        version += 1


def print_movies(movies: list[dict[str, Any]]) -> None:
    print("\n当前广州热映电影列表：")
    print(f"{'序号':<4} {'ID':<10} {'IMAX':<6} {'上映日期':<12} {'片名'} ({'制式'})")
    print("-" * 72)
    for idx, m in enumerate(movies, start=1):
        flag = "是" if m.get("has_imax") else "否"
        print(f"{idx:<4} {m['id']:<10} {flag:<6} {m.get('release_date',''):<12} {m['name']} ({m.get('version','')})")


def select_movie(
    crawler: MaoyanCrawler,
    movie_kw: Optional[str],
    auto_first: bool = False,
) -> dict[str, Any]:
    if movie_kw:
        candidates = crawler.search_movie(movie_kw)
        if not candidates:
            raise SystemExit(f"未在猫眼找到与 [{movie_kw}] 匹配的电影。")
        if len(candidates) == 1 or auto_first:
            return candidates[0]
        # 若首个完全匹配，直接选用
        exact = [m for m in candidates if m["name"].lower() == movie_kw.strip().lower()]
        if len(exact) == 1:
            return exact[0]
        if not sys.stdin.isatty():
            return candidates[0]
        print(f"\n找到 {len(candidates)} 部相关影片：")
        for idx, m in enumerate(candidates, start=1):
            print(f"  [{idx}] {m['name']} (ID={m['id']}, 上映={m.get('release_date','')}, 制式={m.get('version','')})")
        raw = input("请输入序号选择影片 [默认1]: ").strip()
        choice = int(raw) if raw.isdigit() and 1 <= int(raw) <= len(candidates) else 1
        return candidates[choice - 1]

    hot = crawler.get_hot_movies()
    if not hot:
        raise SystemExit("未获取到猫眼热映电影列表。")
    imax_hot = [m for m in hot if m.get("has_imax")] or hot
    if auto_first or not sys.stdin.isatty():
        return imax_hot[0]
    print_movies(hot)
    raw = input("\n请输入要查询的电影序号 [默认首个IMAX影片]: ").strip()
    if not raw:
        return imax_hot[0]
    if raw.isdigit() and 1 <= int(raw) <= len(hot):
        return hot[int(raw) - 1]
    raise SystemExit("输入序号无效。")


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="按广州 IMAX 影院爬取指定电影 IMAX 厅票价，并计算公共交通行程距离与耗时。"
    )
    p.add_argument("--movie", type=str, default=None, help="电影名关键词（省略则列出热映影片供选择）")
    p.add_argument("--list-movies", action="store_true", help="仅列出当前广州热映电影后退出")
    p.add_argument("--auto-first", action="store_true", help="非交互模式下自动选择第一部热映 IMAX 影片")
    p.add_argument("--date", type=str, default=None, help="观影日期 YYYY-MM-DD（22:00 后默认明天）")
    p.add_argument("--origin", type=str, default=None, help="出发地地名或 '经度,纬度'（默认广州大学生活区）")
    p.add_argument("--provider", choices=["amap", "baidu"], default=None, help="地图 API 服务商: amap 或 baidu")
    p.add_argument("--api-key", type=str, default=None, help="高德 Key 或百度 AK（覆盖环境变量与 .env）")
    p.add_argument("--strategy", type=str, default="0", help="公交偏好策略代码（默认 0: 最快捷/推荐）")
    p.add_argument("--depart-time", type=str, default=None, help="公交查询参考出发时间 HH:MM（默认 14:00）")
    p.add_argument("--shp", type=str, default=str(DEFAULT_SHP_PATH) if str(DEFAULT_SHP_PATH) not in ("", ".") else "", help="可选：自定义广州 IMAX 影院 Shapefile 路径（留空则使用内置数据）")
    p.add_argument(
        "--coord-source",
        choices=["auto", "maoyan", "shp_wgs84", "shp_gcj02"],
        default="auto",
        help="影院目标坐标来源策略（默认 auto 自动纠偏混杂坐标系）",
    )
    p.add_argument(
        "--sort-by",
        choices=["price", "duration", "distance", "straight"],
        default="price",
        help="排序字段（默认 price: IMAX最低价）",
    )
    p.add_argument("--include-extra", action="store_true", help="附加猫眼存在但不在 Shapefile 中的其他广州 IMAX 影院")
    p.add_argument("--refresh-route", action="store_true", help="忽略本地缓存重新请求地图 API")
    p.add_argument("--output-dir", type=str, default=str(DEFAULT_OUTPUT_DIR), help="报表输出目录")
    p.add_argument("--verbose", action="store_true", help="输出详细调试日志")
    return p


def _export_excel(summary_df: pd.DataFrame, detail_df: pd.DataFrame, xlsx_path: Path) -> None:
    with pd.ExcelWriter(xlsx_path, engine="openpyxl") as writer:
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
                    # 中文按 2 宽度估算
                    width = sum(2 if ord(ch) > 127 else 1 for ch in txt)
                    if width > max_len:
                        max_len = width
                ws.column_dimensions[col_letter].width = min(max(max_len + 2, 10), 48)


def _sort_summary_df(df: pd.DataFrame, sort_by: str) -> pd.DataFrame:
    if df.empty:
        return df
    has_transit = df["公共交通耗时(分钟)"].notna().any()
    if sort_by == "duration":
        cols = ["公共交通耗时(分钟)", "IMAX最低价(元)"] if has_transit else ["直线距离(km)", "IMAX最低价(元)"]
    elif sort_by == "distance":
        cols = ["公共交通距离(km)", "IMAX最低价(元)"] if has_transit else ["直线距离(km)", "IMAX最低价(元)"]
    elif sort_by == "straight":
        cols = ["直线距离(km)", "IMAX最低价(元)"]
    else:
        cols = ["IMAX最低价(元)", "公共交通耗时(分钟)" if has_transit else "直线距离(km)"]
    return df.sort_values(by=cols, ascending=True, na_position="last").reset_index(drop=True)


def run(args: argparse.Namespace) -> int:
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s | %(message)s",
    )
    load_dotenv_simple()

    crawler = MaoyanCrawler()
    if args.list_movies:
        print_movies(crawler.get_hot_movies())
        return 0

    target_date = args.date or default_target_date()
    origin_input = args.origin or os.environ.get("DEFAULT_ORIGIN") or DEFAULT_ORIGIN_NAME
    provider = (args.provider or os.environ.get("MAP_PROVIDER") or "amap").lower().strip()
    depart_time = args.depart_time or os.environ.get("DEFAULT_DEPART_TIME") or "14:00"
    api_key = args.api_key
    if not api_key:
        api_key = os.environ.get("AMAP_KEY", "") if provider == "amap" else os.environ.get("BAIDU_AK", "")

    movie = select_movie(crawler, args.movie, auto_first=args.auto_first)
    print(f"\n目标影片: {movie['name']} (ID={movie['id']}, 制式={movie.get('version','')})")
    print(f"观影日期: {target_date}")

    router = TransitRouter(
        provider=provider,
        api_key=api_key,
        strategy=args.strategy,
        depart_time=depart_time,
    )
    origin_lonlat, origin_label = router.resolve_origin(origin_input)
    print(f"出发位置: {origin_label} ({origin_lonlat[0]:.6f}, {origin_lonlat[1]:.6f})")
    print(
        f"路线模式: {provider.upper()} 公共交通（参考出发 {depart_time}）"
        if router.has_key
        else "路线模式: 未配置 API Key，已降级为仅计算直线距离（配置 .env 后可启用公交行程）"
    )

    # 1. 读取 Shapefile 影院列表
    shp_cinemas = load_imax_cinemas_from_shp(args.shp, coord_mode=args.coord_source)
    print(f"Shapefile 影院数: {len(shp_cinemas)} 家 (coord_source={args.coord_source})")

    # 2. 拉取猫眼广州全部 IMAX 影院
    maoyan_cinemas = crawler.fetch_gz_imax_cinemas(target_date)
    print(f"猫眼广州 IMAX 影院数: {len(maoyan_cinemas)} 家")

    matched_ids: set[int] = set()
    work_items: list[dict[str, Any]] = []
    for c in shp_cinemas:
        mc, ratio, mtype = match_shp_to_maoyan(c["shp_name"], maoyan_cinemas)
        if mc is not None:
            matched_ids.add(int(mc["id"]))
        work_items.append(
            {
                "shp": c,
                "maoyan": mc,
                "match_ratio": ratio,
                "match_type": mtype,
                "is_extra": False,
            }
        )

    matched_count = sum(1 for w in work_items if w["maoyan"] is not None)
    print(f"SHP ↔ 猫眼匹配成功: {matched_count}/{len(shp_cinemas)} 家")

    if args.include_extra:
        for mc in maoyan_cinemas:
            cid = int(mc["id"])
            if cid not in matched_ids:
                work_items.append(
                    {
                        "shp": None,
                        "maoyan": mc,
                        "match_ratio": 1.0,
                        "match_type": "maoyan_extra",
                        "is_extra": True,
                    }
                )
        print(f"附加猫眼其他广州 IMAX 影院: {len(work_items) - len(shp_cinemas)} 家")

    summary_rows: list[dict[str, Any]] = []
    detail_rows: list[dict[str, Any]] = []

    try:
        for i, item in enumerate(work_items, start=1):
            shp_c = item["shp"]
            mc = item["maoyan"]
            display_name = shp_c["shp_name"] if shp_c else f"[猫眼新增] {mc.get('nm','')}"

            show_info: Optional[dict[str, Any]] = None
            if mc is not None:
                cid = int(mc["id"])
                show_info = crawler.fetch_cinema_imax_shows(cid, movie["id"], target_date)
                logging.info(
                    "[%02d/%02d] %s -> ID=%d | IMAX场次=%d | 最低价=%s",
                    i,
                    len(work_items),
                    display_name,
                    cid,
                    show_info["imax_show_count"],
                    f"¥{show_info['imax_min_price']}" if show_info["imax_min_price"] is not None else "无",
                )
            else:
                logging.warning("[%02d/%02d] %s -> 未匹配到猫眼影院", i, len(work_items), display_name)

            # 确定目标坐标 (GCJ-02) 及坐标差异核查
            m_lng = show_info["maoyan_lng"] if show_info else None
            m_lat = show_info["maoyan_lat"] if show_info else None
            coord_diff_m: Optional[float] = None
            if shp_c is not None and m_lng is not None and m_lat is not None:
                coord_diff_m = round(haversine_m(shp_c["gcj_lon"], shp_c["gcj_lat"], m_lng, m_lat), 1)

            if args.coord_source == "maoyan" and m_lng is not None and m_lat is not None:
                dest_lon, dest_lat = m_lng, m_lat
                coord_note = "maoyan(GCJ02)"
            elif shp_c is not None:
                dest_lon, dest_lat = shp_c["gcj_lon"], shp_c["gcj_lat"]
                coord_note = shp_c["coord_note"]
            elif m_lng is not None and m_lat is not None:
                dest_lon, dest_lat = m_lng, m_lat
                coord_note = "maoyan(GCJ02)"
            else:
                dest_lon, dest_lat = None, None
                coord_note = "缺失坐标"

            route_info: dict[str, Any] = {
                "provider": "none",
                "straight_km": None,
                "transit_km": None,
                "transit_min": None,
                "transit_cost_yuan": None,
                "walking_m": None,
                "route_summary": "缺少目标坐标",
            }
            if dest_lon is not None and dest_lat is not None:
                route_info = router.plan_transit(
                    origin_lonlat,
                    (dest_lon, dest_lat),
                    target_date=target_date,
                    refresh=args.refresh_route,
                )

            imax_system = shp_c["imax_system"] if shp_c else ""
            summary_rows.append(
                {
                    "影院名称(SHP)": shp_c["shp_name"] if shp_c else "",
                    "IMAX制式": imax_system,
                    "猫眼影院名": show_info["maoyan_name"] if show_info else "",
                    "猫眼地址": show_info["maoyan_addr"] if show_info else (mc.get("addr", "") if mc else ""),
                    "猫眼影院ID": int(mc["id"]) if mc else None,
                    "目标电影": movie["name"],
                    "观影日期": target_date,
                    "IMAX场次数": show_info["imax_show_count"] if show_info else 0,
                    "IMAX最低价(元)": show_info["imax_min_price"] if show_info else None,
                    "IMAX最高价(元)": show_info["imax_max_price"] if show_info else None,
                    "IMAX均价(元)": show_info["imax_avg_price"] if show_info else None,
                    "IMAX最低会员价(元)": show_info["imax_min_vip_price"] if show_info else None,
                    "IMAX场次明细": show_info["show_times_summary"] if show_info else "未匹配到猫眼影院",
                    "出发地": origin_label,
                    "地图API": route_info["provider"],
                    "公共交通距离(km)": route_info["transit_km"],
                    "公共交通耗时(分钟)": route_info["transit_min"],
                    "公交预估票价(元)": route_info["transit_cost_yuan"],
                    "步行距离(m)": route_info["walking_m"],
                    "推荐公交换乘路线": route_info["route_summary"],
                    "直线距离(km)": route_info["straight_km"],
                    "目标经度(GCJ02)": round(dest_lon, 6) if dest_lon is not None else None,
                    "目标纬度(GCJ02)": round(dest_lat, 6) if dest_lat is not None else None,
                    "坐标来源说明": coord_note,
                    "SHP与猫眼坐标差(m)": coord_diff_m,
                    "原始sca": shp_c["sca"] if shp_c else None,
                }
            )

            if show_info:
                for sh in show_info["imax_shows"]:
                    detail_rows.append(
                        {
                            "影院": shp_c["shp_name"] if shp_c else show_info["maoyan_name"],
                            "IMAX制式": imax_system,
                            "放映日期": sh["show_date"],
                            "开场时间": sh["show_time"],
                            "语言版本": f"{sh['lang']} {sh['version']}".strip(),
                            "影厅名": sh["hall"],
                            "普通售价(元)": sh["sell_price"],
                            "会员/折扣价(元)": sh["vip_price"],
                            "优惠说明": sh["extra_desc"],
                            "公交距离(km)": route_info["transit_km"],
                            "公交耗时(分钟)": route_info["transit_min"],
                            "直线距离(km)": route_info["straight_km"],
                        }
                    )
    except RiskControlError as exc:
        print(f"\n[中止] {exc}", file=sys.stderr)
        return 2

    summary_df = _sort_summary_df(pd.DataFrame(summary_rows), args.sort_by)
    detail_df = pd.DataFrame(detail_rows)

    xlsx_path, csv_path = next_versioned_paths(Path(args.output_dir), movie["name"])
    _export_excel(summary_df, detail_df, xlsx_path)
    summary_df.to_csv(csv_path, index=False, encoding="utf-8-sig")

    # 终端摘要输出 Top 12
    print("\n" + "=" * 88)
    print(f"汇总结果 Top 12（共 {len(summary_df)} 家影院，有 IMAX 排片 {(summary_df['IMAX场次数'] > 0).sum()} 家，排序={args.sort_by}）：")
    preview_cols = [
        "影院名称(SHP)",
        "IMAX制式",
        "IMAX场次数",
        "IMAX最低价(元)",
        "IMAX最低会员价(元)",
        "公共交通距离(km)" if router.has_key else "直线距离(km)",
    ]
    if router.has_key:
        preview_cols.append("公共交通耗时(分钟)")
    print(summary_df[preview_cols].head(12).to_string(index=False))
    print("=" * 88)
    print(f"Excel 已导出: {xlsx_path}")
    print(f"CSV   已导出: {csv_path}")
    return 0


def main() -> None:
    parser = build_arg_parser()
    args = parser.parse_args()
    raise SystemExit(run(args))


if __name__ == "__main__":
    main()
