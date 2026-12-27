# 广州 IMAX 影院票价与公共交通行程对比工具

读取 `G:\2.Data\1.Base_Data\POI\广州市IMAX影院经纬度.shp` 中的 32 家广州 IMAX 影院，抓取猫眼平台指定电影的 IMAX 厅场次与精确票价（自动解码 `stonefont` 动态加密字体），并调用 **高德地图 API v3** 或 **百度地图 API v2** 计算从“广州大学生活区”（可自定义起点）到各影院的**公共交通**行程距离、耗时、票价与换乘路线，最终导出 Excel（双表）与 CSV 报表。

## 1. 快速配置 API Key

复制 `config.example.env` 为 `.env`，填入高德或百度的 **服务端 / Web服务** Key（注意不要误选 JS API / 浏览器端 Key）：

```powershell
Copy-Item config.example.env .env
```

- **高德地图（推荐）**：访问 [高德开放平台控制台](https://lbs.amap.com/) 创建应用并添加 **Web服务** 类型 Key，填入 `AMAP_KEY`。
- **百度地图**：访问 [百度地图开放平台](https://lbsyun.baidu.com/) 创建应用并添加 **服务端** 类型 AK，并将 `MAP_PROVIDER=baidu`，填入 `BAIDU_AK`。

> 未配置 Key 时脚本会自动降级：正常爬取全部影院 IMAX 票价，并计算相对“广州大学生活区”内置坐标的直线距离。

## 2. 常用命令

```powershell
# 查看当前广州热映电影及 IMAX 版本
python main.py --list-movies

# 爬取指定电影在目标日期的 IMAX 票价 + 高德公交行程（默认出发点：广州大学生活区）
python main.py --movie "复仇者联盟5" --date 2026-12-28

# 使用百度地图 API 与自定义出发点 / 参考出发时间
python main.py --movie "复仇者联盟5" --provider baidu --origin "广州大学生活区" --depart-time 14:00

# 按公共交通耗时排序并附加猫眼上新增但不在 Shapefile 中的影院
python main.py --movie "复仇者联盟5" --sort-by duration --include-extra

# 强制刷新公交路线缓存
python main.py --movie "复仇者联盟5" --refresh-route
```

## 3. 输出文件说明

输出目录：`output/`（自动递增版本号，不覆盖已有文件）
- `广州IMAX票价与公交行程_YYYYMMDDvN_<电影名>.xlsx`
  - 工作表 1 `影院汇总对比`：每家影院的 IMAX 场次数、最低/最高/均价、最低会员价、场次明细、公交距离(km)、公交耗时(分钟)、预估票价、换乘路线、直线距离及坐标核查信息。
  - 工作表 2 `IMAX场次明细`：逐场次展开的排片与价格。
- `广州IMAX票价与公交行程_YYYYMMDDvN_<电影名>.csv`（UTF-8 BOM 编码，可直接用 Excel 打开）。

## 4. GIS 坐标系与影院映射说明

1. 原始 `广州市IMAX影院经纬度.shp` 声明为 WGS84，但实测存在坐标系混杂：
   - 行 0~5 及行 7 的 `geometry` 经人工在 WGS84 底图下纠偏移动（`Field3/Field4` 与 `geometry` 相距 > 100m，且天河环贸、荔湾健康港在原 CSV 中坐标有误）。
   - 其余记录直接继承了 GCJ-02 坐标。
   - 默认 `--coord-source auto` 自动将已纠偏点由 WGS84 转为 GCJ-02，其余点保留 GCJ-02；高德直接使用 GCJ-02，百度通过 `coord_type=gcj02` 对齐。亦支持 `--coord-source maoyan` 直接使用猫眼影院坐标。
2. 已内置精确别名规则，处理历史更名与错字：
   - `广州金逸影城(百信西区IMAX店)` → `金逸影城（白云万象汇IMAX店）`（ID `26277`）
   - `广州万达影城(南岗万达广场店)` → `万达影城（广州黄埔南岗IMAX店）`（ID `36068`，避免误配萝岗万达）
   - `广州百丽言影城(IMAX猎德igc店)` → `百丽宫IMAX影城（猎德igc店）`（ID `16407`）
   - `广州万达影城(花都融創茂店)` → `万达影城（花都融创茂IMAX店）`（ID `27374`）
   - `广州CGV影城(悦汇城店]` → `CGV影城（悦汇城IMAX店）`（ID `36373`）
   - `广州博纳UAIMAX花城汇电影城原广州UA花城汇影城` → `博纳UA IMAX花城汇电影城`（ID `1676`）
3. `广州市IMAX影院经纬度.shp` 当前存在 `.sr.lock` 锁文件，本脚本仅以只读方式访问，不会修改任何原始数据。

## 5. 注意事项

- 晚于 22:00 运行时默认查询次日排片；公交参考出发时间默认 `14:00`，避免深夜无地铁班次返回空结果。
- 百度 API 坐标顺序为 `纬度,经度`，高德 API 为 `经度,纬度`，模块内已严格区分并通过单元测试覆盖。
- 若猫眼返回人机验证页面或 HTTP 403/429，脚本会立即中止并提示，请稍后重试。
