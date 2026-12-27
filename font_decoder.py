"""猫眼 stonefont 动态 WOFF 字体数字解码器。

原理：
- 猫眼每次响应会下发随机重排 Unicode 码位且轮廓点数微调的 `.woff` 字体。
- 轮廓数（nContours）是拓扑不变量：
  - {1, 2, 3, 5, 7} -> 1 个轮廓
  - {0, 4, 6, 9}    -> 2 个轮廓
  - {8}             -> 3 个轮廓
- 结合 Pillow 32×32 归一化灰度渲染、余弦相似度、拓扑约束惩罚以及
  SciPy 匈牙利算法 (`linear_sum_assignment`) 求全局最优一对一双射匹配。
"""

from __future__ import annotations

import html
import io
import json
import logging
import re
from pathlib import Path
from typing import Optional

import numpy as np
import requests
from fontTools.ttLib import TTFont
from PIL import Image, ImageDraw, ImageFont
from scipy.optimize import linear_sum_assignment

logger = logging.getLogger(__name__)

DEFAULT_TEMPLATE_PATH = (
    Path(__file__).resolve().parent / "templates" / "maoyan_digit_templates.json"
)
_WOFF_URL_RE = re.compile(r'url\("?(//[^")]+\.woff|https?://[^")]+\.woff)"?\)', re.I)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_HEX_ENTITY_RE = re.compile(r"&#x([0-9a-fA-F]+);")
_DEC_ENTITY_RE = re.compile(r"&#([0-9]+);")
_PRICE_NUM_RE = re.compile(r"\d+(?:\.\d+)?")


def render_glyph_bitmap(
    font_bytes: bytes,
    codepoint: int,
    size: int = 32,
) -> np.ndarray:
    """将字体中指定码位的字形渲染并居中归一化为 `size x size` 前景权重矩阵。"""
    canvas = 128
    img = Image.new("L", (canvas, canvas), 255)
    draw = ImageDraw.Draw(img)
    pil_font = ImageFont.truetype(io.BytesIO(font_bytes), 72)
    draw.text((24, 16), chr(codepoint), font=pil_font, fill=0)
    arr = np.asarray(img, dtype=np.float32)
    ink = (255.0 - arr) / 255.0
    ys, xs = np.where(ink > 0.1)
    if len(ys) == 0:
        return np.zeros((size, size), dtype=np.float32)
    y0, y1 = int(ys.min()), int(ys.max()) + 1
    x0, x1 = int(xs.min()), int(xs.max()) + 1
    crop = Image.fromarray((ink[y0:y1, x0:x1] * 255).astype(np.uint8), mode="L")
    w, h = crop.size
    scale = (size - 4) / max(w, h)
    nw, nh = max(1, int(round(w * scale))), max(1, int(round(h * scale)))
    resized = crop.resize((nw, nh), Image.Resampling.BILINEAR)
    out = Image.new("L", (size, size), 0)
    out.paste(resized, ((size - nw) // 2, (size - nh) // 2))
    return np.asarray(out, dtype=np.float32) / 255.0


def _cosine_similarity(a: np.ndarray, b: np.ndarray) -> float:
    va = a.ravel()
    vb = b.ravel()
    na = float(np.linalg.norm(va))
    nb = float(np.linalg.norm(vb))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return float(np.dot(va, vb) / (na * nb))


def extract_woff_url(css_source: str) -> Optional[str]:
    """从猫眼 `stone.cssSource` 文本中提取 `.woff` 完整 HTTPS URL。"""
    if not css_source:
        return None
    match = _WOFF_URL_RE.search(css_source)
    if not match:
        return None
    url = match.group(1)
    if url.startswith("//"):
        return "https:" + url
    return url


class StoneFontDecoder:
    """猫眼 stonefont 动态字体缓存与解码器。"""

    def __init__(
        self,
        template_path: str | Path = DEFAULT_TEMPLATE_PATH,
        min_similarity_warn: float = 0.65,
    ) -> None:
        self.template_path = Path(template_path)
        self.min_similarity_warn = min_similarity_warn
        self._url_cache: dict[str, dict[int, str]] = {}
        self._digits: list[str] = []
        self._ref_bitmaps: list[np.ndarray] = []
        self._ref_contours: list[int] = []
        self.size: int = 32
        self._load_templates()

    def _load_templates(self) -> None:
        if not self.template_path.exists():
            raise FileNotFoundError(f"猫眼数字参考模板不存在: {self.template_path}")
        data = json.loads(self.template_path.read_text(encoding="utf-8"))
        self.size = int(data.get("size", 32))
        digits_map = data["digits"]
        self._digits = sorted(digits_map.keys())
        self._ref_bitmaps = [
            np.asarray(digits_map[d]["bitmap"], dtype=np.float32) for d in self._digits
        ]
        self._ref_contours = [int(digits_map[d]["n_contours"]) for d in self._digits]
        if set(self._digits) != set("0123456789"):
            raise ValueError(f"模板数字集不完整: {self._digits}")

    def decode_woff_bytes(self, font_bytes: bytes) -> tuple[dict[int, str], float]:
        """解析 `.woff` 二进制，返回 `(codepoint_to_digit, min_similarity)`。"""
        tt = TTFont(io.BytesIO(font_bytes))
        cmap = tt.getBestCmap() or {}
        glyf = tt["glyf"]

        codes = [c for c in sorted(cmap.keys()) if c != 0x0078 and c >= 0xE000]
        if len(codes) != 10:
            # 回退：尝试剔除 'x' 后的全部码位
            codes = [c for c in sorted(cmap.keys()) if c != 0x0078]
        if len(codes) != 10:
            raise ValueError(f"预期 10 个数字字形，实际解析到 {len(codes)} 个: {codes}")

        n_d = len(self._digits)
        sim_matrix = np.zeros((len(codes), n_d), dtype=np.float64)
        cost_matrix = np.zeros((len(codes), n_d), dtype=np.float64)

        for i, code in enumerate(codes):
            g = glyf[cmap[code]]
            n_contours = int(getattr(g, "numberOfContours", -1))
            bmp = render_glyph_bitmap(font_bytes, code, size=self.size)
            for j in range(n_d):
                sim = _cosine_similarity(bmp, self._ref_bitmaps[j])
                sim_matrix[i, j] = sim
                penalty = 0.0 if n_contours == self._ref_contours[j] else 10.0
                cost_matrix[i, j] = (1.0 - sim) + penalty

        row_ind, col_ind = linear_sum_assignment(cost_matrix)
        char_map: dict[int, str] = {}
        min_sim = 1.0
        for r, c in zip(row_ind, col_ind):
            char_map[codes[r]] = self._digits[c]
            min_sim = min(min_sim, float(sim_matrix[r, c]))

        if set(char_map.values()) != set("0123456789"):
            raise ValueError(f"双射匹配结果异常: {char_map}")
        if min_sim < self.min_similarity_warn:
            logger.warning(
                "猫眼字体匹配最低相似度偏低 (%.3f < %.3f)，请人工核对票价",
                min_sim,
                self.min_similarity_warn,
            )
        return char_map, min_sim

    def get_map_for_url(
        self,
        woff_url: str,
        session: Optional[requests.Session] = None,
        timeout: int = 10,
    ) -> dict[int, str]:
        """按 URL 下载并缓存 `.woff` 对应的 Unicode -> 数字映射表。"""
        if woff_url.startswith("//"):
            woff_url = "https:" + woff_url
        if woff_url in self._url_cache:
            return self._url_cache[woff_url]

        client = session or requests.Session()
        resp = client.get(
            woff_url,
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=timeout,
        )
        resp.raise_for_status()
        char_map, min_sim = self.decode_woff_bytes(resp.content)
        logger.debug("已解析字体 %s (min_sim=%.3f)", woff_url.rsplit("/", 1)[-1], min_sim)
        self._url_cache[woff_url] = char_map
        return char_map

    def decode_price_html(
        self,
        raw_html: str | float | int | None,
        char_map: dict[int, str] | None,
    ) -> Optional[float]:
        """将包含 `<span class="stonefont">&#xXXXX;</span>` 的价格字符串解码为浮点元。"""
        if raw_html is None or raw_html == "":
            return None
        if isinstance(raw_html, (int, float)):
            return float(raw_html)

        text = str(raw_html).strip()
        # 去除 HTML 标签（如 <span class="stonefont">）
        text = _HTML_TAG_RE.sub("", text)
        if not text:
            return None

        # 先按字符实体查映射表替换（保留未命中的原样以便检测异常）
        unmapped: list[str] = []

        def _replace_hex(match: re.Match[str]) -> str:
            code = int(match.group(1), 16)
            if char_map and code in char_map:
                return char_map[code]
            unmapped.append(match.group(0))
            return match.group(0)

        def _replace_dec(match: re.Match[str]) -> str:
            code = int(match.group(1), 10)
            if char_map and code in char_map:
                return char_map[code]
            unmapped.append(match.group(0))
            return match.group(0)

        decoded = _HEX_ENTITY_RE.sub(_replace_hex, text)
        decoded = _DEC_ENTITY_RE.sub(_replace_dec, decoded)

        # 若仍含有私有区 Unicode 字符（直接字符形式而非 HTML 实体）
        if char_map:
            out_chars = []
            for ch in decoded:
                cp = ord(ch)
                if cp in char_map:
                    out_chars.append(char_map[cp])
                elif 0xE000 <= cp <= 0xF8FF:
                    unmapped.append(f"U+{cp:04X}")
                    out_chars.append(ch)
                else:
                    out_chars.append(ch)
            decoded = "".join(out_chars)

        if unmapped:
            logger.warning("存在未解码字体字符: %s (原文=%r)", unmapped, raw_html)
            return None

        decoded = html.unescape(decoded).replace("¥", "").replace("￥", "").strip()
        m = _PRICE_NUM_RE.search(decoded)
        if not m:
            return None
        return float(m.group(0))
