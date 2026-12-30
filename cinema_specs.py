"""广州 IMAX 影院银幕尺寸与硬件等级规格加载、合并及用户自定义覆盖工具。"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Optional

PROJECT_DIR = Path(__file__).resolve().parent
DEFAULT_SPECS_PATH = PROJECT_DIR / "data" / "gz_imax_specs.json"
DEFAULT_OVERRIDE_PATH = PROJECT_DIR / "cache" / "user_specs_override.json"

# 广州商业 IMAX 参考最大银幕（用于前端等比例 SVG 轮廓对比）
REFERENCE_MAX_SCREEN: dict[str, Any] = {
    "width_m": 23.55,
    "height_m": 12.31,
    "area_m2": 289.90,
    "name": "美亚影城(云门店)",
}

TIER_META: dict[str, dict[str, Any]] = {
    "COLA_12CH": {"tier_rank": 1, "tier_label": "CoLa 二代商业激光"},
    "LASER_XT": {"tier_rank": 2, "tier_label": "Laser XT 单机激光"},
    "XENON": {"tier_rank": 3, "tier_label": "数字氙灯 Xenon"},
}


def _clean_float(val: Any) -> Optional[float]:
    if val in (None, ""):
        return None
    v = float(val)
    if v <= 0 or v > 60:
        raise ValueError(f"银幕尺寸数值超出合理范围 (0~60m): {val}")
    return round(v, 2)


def load_cinema_specs(
    specs_path: str | Path = DEFAULT_SPECS_PATH,
    override_path: str | Path = DEFAULT_OVERRIDE_PATH,
) -> dict[str, dict[str, Any]]:
    """加载内置 32 家影院规格并合并用户本地覆盖数据。"""
    base_path = Path(specs_path)
    ov_path = Path(override_path)

    base: dict[str, dict[str, Any]] = {}
    if base_path.exists():
        base = json.loads(base_path.read_text(encoding="utf-8"))

    overrides: dict[str, dict[str, Any]] = {}
    if ov_path.exists():
        try:
            loaded = json.loads(ov_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                overrides = loaded
        except Exception:
            overrides = {}

    merged: dict[str, dict[str, Any]] = {}
    all_keys = list(base.keys()) + [k for k in overrides.keys() if k not in base]
    for name in all_keys:
        item = dict(base.get(name) or {})
        ov = overrides.get(name)
        if isinstance(ov, dict):
            item.update(ov)
            item["user_edited"] = True
        else:
            item["user_edited"] = False
        tier = str(item.get("tier") or "XENON")
        meta = TIER_META.get(tier, TIER_META["XENON"])
        item["tier"] = tier
        item["tier_rank"] = int(item.get("tier_rank") or meta["tier_rank"])
        item["tier_label"] = str(item.get("tier_label") or meta["tier_label"])
        merged[name] = item
    return merged


def save_user_spec_override(
    shp_name: str,
    patch: dict[str, Any],
    override_path: str | Path = DEFAULT_OVERRIDE_PATH,
) -> dict[str, Any]:
    """保存用户对单家影院银幕规格的手动补充/修正，自动补算面积与比例。"""
    name = (shp_name or "").strip()
    if not name:
        raise ValueError("影院名称不能为空")

    ov_path = Path(override_path)
    existing: dict[str, dict[str, Any]] = {}
    if ov_path.exists():
        try:
            loaded = json.loads(ov_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing = loaded
        except Exception:
            existing = {}

    record: dict[str, Any] = dict(existing.get(name) or {})

    width_m = _clean_float(patch.get("width_m")) if "width_m" in patch else record.get("width_m")
    height_m = _clean_float(patch.get("height_m")) if "height_m" in patch else record.get("height_m")
    record["width_m"] = width_m
    record["height_m"] = height_m

    if width_m is not None and height_m is not None:
        record["area_m2"] = round(width_m * height_m, 2)
        record["aspect_ratio"] = f"{width_m / height_m:.2f}:1"
    elif "area_m2" in patch and patch.get("area_m2") in (None, ""):
        record["area_m2"] = None
        record["aspect_ratio"] = ""

    if "tier" in patch and patch.get("tier"):
        tier = str(patch["tier"]).strip().upper()
        if tier not in TIER_META:
            raise ValueError(f"不支持的 IMAX 等级: {tier}")
        record["tier"] = tier
        record["tier_rank"] = TIER_META[tier]["tier_rank"]
        record["tier_label"] = TIER_META[tier]["tier_label"]

    if "sound" in patch:
        record["sound"] = str(patch.get("sound") or "").strip()
    if "seats" in patch:
        raw_seats = patch.get("seats")
        if raw_seats in (None, ""):
            record["seats"] = None
        else:
            s = int(raw_seats)
            if s <= 0 or s > 2000:
                raise ValueError(f"座位数超出合理范围: {raw_seats}")
            record["seats"] = s
    if "upgrade_note" in patch:
        record["upgrade_note"] = str(patch.get("upgrade_note") or "").strip()

    record["source"] = f"用户手动维护 ({time.strftime('%Y-%m-%d')})"
    existing[name] = record
    ov_path.parent.mkdir(parents=True, exist_ok=True)
    ov_path.write_text(json.dumps(existing, ensure_ascii=False, indent=2), encoding="utf-8")
    return record


def compute_screen_envelope(specs: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """计算全部有效银幕的统一物理米制外包框与极值统计（杜绝高度或宽度被截断）。"""
    max_w = REFERENCE_MAX_SCREEN["width_m"]
    max_h = REFERENCE_MAX_SCREEN["height_m"]
    max_area: Optional[float] = None
    max_area_name = REFERENCE_MAX_SCREEN["name"]
    min_area: Optional[float] = None
    min_area_name = ""
    ranked_total = 0

    valid_w: list[float] = []
    valid_h: list[float] = []
    for name, item in specs.items():
        w = item.get("width_m")
        h = item.get("height_m")
        a = item.get("area_m2")
        if a is None and w is not None and h is not None:
            a = round(float(w) * float(h), 2)
        if w is not None and h is not None:
            valid_w.append(float(w))
            valid_h.append(float(h))
        if a is not None:
            ranked_total += 1
            af = float(a)
            if max_area is None or af > max_area:
                max_area = af
                max_area_name = name
            if min_area is None or af < min_area:
                min_area = af
                min_area_name = name

    if valid_w:
        max_w = round(max(valid_w), 2)
    if valid_h:
        max_h = round(max(valid_h), 2)

    return {
        "width_m": REFERENCE_MAX_SCREEN["width_m"],
        "height_m": REFERENCE_MAX_SCREEN["height_m"],
        "area_m2": round(max_area, 2) if max_area is not None else REFERENCE_MAX_SCREEN["area_m2"],
        "name": max_area_name,
        "envelope_width_m": max_w,
        "envelope_height_m": max_h,
        "max_area_m2": round(max_area, 2) if max_area is not None else REFERENCE_MAX_SCREEN["area_m2"],
        "max_area_name": max_area_name,
        "min_area_m2": round(min_area, 2) if min_area is not None else None,
        "min_area_name": min_area_name,
        "ranked_total": ranked_total,
    }
