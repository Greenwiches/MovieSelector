# 广州 IMAX 选厅助手（猫眼票价 + 公交最短时间 + 等比例银幕对比）

读取 `G:\2.Data\1.Base_Data\POI\广州市IMAX影院经纬度.shp` 中的 32 家广州 IMAX 影院，抓取猫眼平台指定电影的 IMAX 厅场次与精确票价（自动解码 `stonefont` 动态加密字体），结合 **高德地图 API v3** 或 **百度地图 API v2** 计算从“广州大学生活区”（可自定义起点）到各影院的**公共交通最短时间方案**（强持久化缓存，最大化节省 API 额度），并内嵌 32 家影院的 IMAX 等级、银幕尺寸、声道与等比例 SVG 轮廓对比。

---

## 1. 一键启动本地 Web 小应用（推荐）

项目路径：`C:\Users\LENOVO\Documents\1.Code\XII.MovieSelector\`

双击运行根目录的 **`启动广州IMAX选厅助手.bat`**，或在终端执行：

```powershell
Set-Location 'C:\Users\LENOVO\Documents\1.Code\XII.MovieSelector'
python app.py
```

启动后自动打开浏览器 `http://127.0.0.1:5178`（可使用 `--port` 或 `--no-browser` 参数）。

### 页面核心功能
- **一键查看缓存票价与银幕规格**：首屏直接读取本地 `cache/price_cache.json` 与 `cache/transit_cache.json`（**浏览/切换/筛选/排序消耗 0 次地图 API**），已预热《沙丘3》（`2026-12-31`）数据。
- **省高德 / 百度 API 缓存设计**：
  - 起点 POI 坐标缓存至 `cache/origin_cache.json`；
  - 公交最短时间路线缓存至 `cache/transit_cache.json`，每查完 1 家立刻落盘；
  - 多条候选公交换乘方案中严格按 `(耗时最短, 步行最少, 距离最短)` 择优（百度默认 `tactics_incity=4` 时间短策略）；
  - 顶部缓存条实时显示 `已缓存 X/32 家`，点击 **「补齐缺失公交路线」** 仅请求未缓存的影院。
- **严格 1:1 真实物理米制银幕对比与尺寸排名**：采用统一外包框（`23.55×12.50m`，包络全市最大宽与最大高，零截断）和左下角 `(0m, 0m)` 地面基线，附 `5m` 米制网格与坐标轴刻度；动态标注 `#1 ~ #31` 银幕尺寸排名（面积相同标并列）。
- **公交最短时间紧贴距离展示**：列表卡片第 3 列并排展示 `XX分 · XX.Xkm`，正文区直接展示一行换乘路线摘要；右侧详情以并排双主指标卡突出最短时间与距离。
- **多维筛选与排序**：按等级、行政区、“仅看有排片”、关键词筛选；按综合推荐、最低票价、公交最短时间、公交最短距离、最大银幕面积、硬件等级或直线距离排序。
- **一键导出**：右上角直接导出双表 Excel（`影院汇总对比` + `IMAX场次明细`）或 UTF-8 BOM CSV。

---

## 2. 配置高德 / 百度 API Key

可在小应用右上角 **「地图 Key 设置」** 中直接填入并保存（自动写入 `.env`，已加入 `.gitignore`），或手动复制 `config.example.env` 为 `.env`：

- **高德地图（推荐）**：访问 [高德开放平台](https://lbs.amap.com/) 创建应用并添加 **Web服务** 类型 Key（勿选 JS API / 浏览器端），填入 `AMAP_KEY`。
- **百度地图**：访问 [百度地图开放平台](https://lbsyun.baidu.com/) 创建 **服务端** 类型 AK，并将 `MAP_PROVIDER=baidu`，填入 `BAIDU_AK`。

> 未配置 Key 时仍可正常使用全部票价查询、银幕对比与直线距离排序功能。

---

## 3. 命令行模式（CLI，仍然保留）

```powershell
# 查看当前广州热映电影及 IMAX 版本
python main.py --list-movies

# 爬取指定电影在目标日期的 IMAX 票价 + 高德公交行程
python main.py --movie "沙丘3" --date 2026-12-31 --sort-by duration

# 使用百度地图 API 与自定义出发点
python main.py --movie "沙丘3" --date 2026-12-31 --provider baidu --origin "广州大学生活区"
```

---

## 4. GIS 坐标系与数据说明

1. 原始 `广州市IMAX影院经纬度.shp` 声明为 WGS84，但实测存在混杂坐标系：行 0~5 及行 7 的 `geometry` 经人工在 WGS84 底图下纠偏移动（与 `Field3/Field4` 相距 > 100m），其余 25 家直接继承 GCJ-02。默认 `auto` 模式自动统一至 GCJ-02，百度通过 `coord_type=gcj02` 对齐。
2. `广州市IMAX影院经纬度.shp` 当前存在 `.sr.lock` 锁文件，本工具全程只读访问，绝不修改原始文件。
3. 银幕尺寸数据源自公开影厅库（`gaoliang.me`）、Wikipedia 及公开测评资料（详见 `data/gz_imax_specs.json`）；无法核实精确尺寸的影院显式标注“待核实”，绝不编造。
4. 内置影院别名精确映射：百信西区 → `金逸影城（白云万象汇IMAX店）`（ID `26277`）、南岗万达 → `万达影城（广州黄埔南岗IMAX店）`（ID `36068`）、`百丽言` → `百丽宫`（ID `16407`）等。
5. 若猫眼返回人机验证页面或 HTTP 403/429，抓取任务会立即中止并提示，请稍后重试。
