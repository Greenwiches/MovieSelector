# 广州 IMAX 选厅助手（MovieSelector）

一站式对比广州 **32 家 IMAX 影院** 的 **实时票价**（猫眼移动端公开排片 + `stonefont` 动态字体解码）、**公共交通最短时间与换乘路线**（高德 / 百度地图 API + 本地持久化缓存省额度）以及 **硬件等级与 1:1 真实物理米制银幕尺寸**，内置轻量 Web 界面与命令行 CLI。

> **隐私与安全说明**：本仓库**不包含任何 API Key、个人 `.env` 或本地运行缓存**。请在使用前自行申请并填写高德 Web 服务 Key 或百度服务端 AK（均存在你自己的本地 `.env` 中，已加入 `.gitignore`）。

---

## 核心特性

- **严格 1:1 真实物理米制比例尺银幕对比与尺寸排名**
  - 采用统一包络框 `23.55 × 12.50 m`（涵盖全市最大宽与最大高，零截断）和左下角 `(0m, 0m)` 地面基线，附 `5m` 网格与米制坐标刻度；
  - 动态计算标准竞争排名（如 `#1/31` 美亚、`#2/31` 万胜围、面积相同标并列 `#10/31`），支持手动补充或校订未收录尺寸（如亚运城店）。
- **省 API 额度的持久化双缓存 + 公共交通最短时间择优**
  - 起点坐标缓存至 `cache/origin_cache.json`，路线缓存至 `cache/transit_cache.json`，**逐家即刻落盘**；
  - 打开页面、切换电影、筛选排序均消耗 **0 次地图 API**；
  - 多条候选公交换乘方案中严格按 **`(耗时最短, 步行最少, 距离最短)`** 择优（百度默认 `tactics_incity=4` 时间短策略）；
  - 高德/百度触发单秒 QPS 限制时自动降速并退避重试（默认间隔 `0.6s`）；
  - 列表卡片并排展示 **`XX分 · XX.Xkm`** 与一行公交路线直览，右侧详情提供高德/百度网页导航直达链接。
- **温和防风控的猫眼票价抓取**
  - 内置 32 家广州 IMAX 影院精确 ID 映射，免去反复拉取影院列表；
  - 批量抓取默认放慢至 **`1.2 ~ 2.0s`** 随机间隔，并 **逐家立即落盘**（中途遇到风控中止也不丢失前面已抓到的数据）；
  - 右侧详情支持 **「仅刷新这一家」** 按需单店查价，先按距离/银幕选出心仪 2～3 家再刷票价更稳妥；
  - 检测到人机验证页或 HTTP 403/429 时立即保护性中止，不绕过任何验证。
- **多维筛选、综合推荐与一键导出**
  - 按等级（CoLa 二代商业激光 / Laser XT 单机激光 / 猫眼已标激光升级 / 数字氙灯 Xenon）、行政区、“仅看有排片”、关键词筛选；
  - 一键导出双表 Excel（`影院汇总对比` + `IMAX场次明细`）或 UTF-8 BOM CSV。

---

## 快速开始（3 步）

需要 **Python 3.10+**。

### 1. 克隆并安装依赖

```bash
git clone https://github.com/Greenwiches/MovieSelector.git
cd MovieSelector
pip install -r requirements.txt
```

### 2. 启动小应用

- **Windows**：直接双击 **`启动广州IMAX选厅助手.bat`**
- **命令行 / macOS / Linux**：
  ```bash
  python app.py
  ```

启动后自动打开浏览器 **`http://127.0.0.1:5178`**（可使用 `--port 5188` 或 `--no-browser` 参数）。关闭终端窗口或按 `Ctrl+C` 即可停止服务。

### 3. 配置自己的地图 API Key（可选，但开启公交最短时间必需）

在页面右上角点击 **「地图 Key 设置」** 填入（会自动保存到本地 `.env`，不会上传 Git），或手动复制 `config.example.env` 为 `.env`：

- **高德地图（推荐）**：在 [高德开放平台](https://lbs.amap.com/) 创建应用并添加 **Web服务** 类型 Key（勿选 JS API / 浏览器端），填入 `AMAP_KEY`。
  - 起点解析使用新版 POI 2.0（`v5/place/text`），异常时自动回退地理编码（`v3/geocode/geo`）。
- **百度地图**：在 [百度地图开放平台](https://lbsyun.baidu.com/) 创建 **服务端** 类型 AK，并将服务商切换为 `baidu`，填入 `BAIDU_AK`。

> 不配置 Key 也能正常使用全部猫眼票价查询、银幕 1:1 比例对比、尺寸排名与直线距离排序。

---

## 命令行模式（CLI）

除了 Web 界面，也保留了命令行入口：

```bash
# 查看当前广州热映电影及 IMAX 版本
python main.py --list-movies

# 抓取指定电影在目标日期的 IMAX 票价 + 高德公交行程
python main.py --movie "沙丘3" --date 2026-12-31 --sort-by duration

# 自定义出发地（地名或 GCJ-02 经度,纬度）
python main.py --movie "沙丘3" --date 2026-12-31 --origin "广州大学生活区"
```

可选参数：如需加载自己的影院 Shapefile，可通过 `--shp path/to/file.shp` 或环境变量 `IMAX_SHP_PATH` 指定（默认直接使用内置 `data/gz_imax_cinemas_fallback.json`，无需安装 GDAL / GeoPandas）。

---

## 目录结构

```text
MovieSelector/
├── app.py                        # Flask Web 应用主入口
├── app_service.py                # 双缓存管理、任务队列、排名与报表导出
├── cinema_specs.py               # 银幕规格合并与统一包络框计算
├── coord_utils.py                # WGS84 / GCJ-02 / BD-09 转换与影院加载
├── font_decoder.py               # 猫眼 stonefont 动态 WOFF 字体数字解码器
├── maoyan_crawler.py             # 猫眼排片爬虫（内置 32 家 ID 映射与风控保护）
├── transit_router.py             # 高德/百度最短公交耗时路由与 QPS 退避缓存
├── main.py                       # 命令行 CLI 入口
├── config.example.env            # 本地环境变量模板（请复制为 .env）
├── requirements.txt              # Python 依赖清单
├── 启动广州IMAX选厅助手.bat       # Windows 双击一键启动脚本
├── data/
│   ├── gz_imax_specs.json        # 32 家广州 IMAX 银幕规格与等级
│   └── gz_imax_cinemas_fallback.json # 32 家影院坐标与基础字段
├── templates/
│   └── maoyan_digit_templates.json # 数字字形基准模板
├── static/                       # 暗调放映厅风前端单页（零构建依赖）
└── tests/
    └── test_core.py              # 离线单元测试
```

---

## 数据来源与免责声明

- 影院银幕尺寸与放映系统数据整理自公开影厅库（如 `gaoliang.me`）、Wikipedia 及公开测评资料；暂无可靠公开数据的影院显式标注“待核实”。
- 原始坐标经自动核查纠偏并统一对齐至 GCJ-02；百度地图 API 通过 `coord_type=gcj02` 对齐。
- 本项目仅用于个人学习与观影选厅参考，请合理控制请求频率，不要高频刷取第三方平台接口。

## License

MIT License
