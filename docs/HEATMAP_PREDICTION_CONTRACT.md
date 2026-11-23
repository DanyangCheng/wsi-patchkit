# 热图交付契约（v1）

本文供上游推理／统计模块与 WSI Patchkit 对接使用。契约标识为
`wsi-patchkit-heatmap/v1`，编码为 `heatmap`。适用于概率、注意力、密度、评分等
连续标量场；每个图层代表一种数值含义。多通道结果须拆为独立图层。

## 1. 责任划分

- 上游定义数值含义、单位、空间采样尺度、原点、预测覆盖范围、默认归一化、色阶和配色。
- Patchkit 校验并配准数据，按当前视野读取数值，映射为 RGBA 瓦片，并提供图层显隐、
  透明度、连续色条、色阶上下限调整和恢复默认。界面显示数值含义与单位。
- 默认色阶属于整个图层，缩放、平移时不自动重算。用户调整只影响当前浏览器中的显示，
  不修改上游文件；重新加载切片恢复默认。跨切片比较应由上游显式交付相同数值定义、
  单位、色阶和配色，Patchkit 不自行推断可比性。
- v1 的配色和归一化方式由上游确定，前端界面仅调整色阶范围。

## 2. 交付目录与完整示例

```text
case-001/tumor-probability/run-001/
  prediction.json
  values.tif
  coverage.tif
```

`prediction.json`：

```json
{
  "schema": "wsi-patchkit-heatmap/v1",
  "encoding": "heatmap",
  "slide_id": "case-001",
  "overlay_id": "tumor-probability",
  "display_name": "肿瘤概率",
  "quantity": "tumor probability",
  "unit": "1",
  "default_opacity": 0.65,
  "initially_visible": true,
  "display": {
    "vmin": 0.0,
    "vmax": 1.0,
    "normalization": "linear",
    "colormap": [
      [0, 0, 255, 255],
      [255, 255, 0, 255],
      [255, 0, 0, 255]
    ]
  },
  "fragments": [
    {
      "prediction": "values.tif",
      "coverage": "coverage.tif",
      "full_coverage": false,
      "origin_um": [1000.0, 500.0],
      "mpp": [128.0, 128.0],
      "dimensions": [100, 80],
      "revision": "run-001"
    }
  ]
}
```

本例 `values.tif` 与 `coverage.tif` 的数组形状均为 `(80, 100)`。
物理覆盖范围为 `[1000, 13800) × [500, 10740)` 微米，必须与注册的 WSI 相交。

## 3. Manifest 字段

| 字段 | 要求 | 含义 |
|---|---|---|
| `schema` | 必填，固定字符串 | `wsi-patchkit-heatmap/v1` |
| `encoding` | 必填，固定字符串 | `heatmap` |
| `slide_id` | 必填 | 已注册切片的公共 ID；CLI 也支持唯一源文件 stem 别名 |
| `overlay_id` | 必填 | 同一切片中唯一的图层 ID |
| `display_name` | 可选，非空字符串 | 显示名，默认 `overlay_id` |
| `quantity` | 必填，非空字符串 | 数值含义，如 `tumor probability`、`lymphocyte density` |
| `unit` | 必填，非空字符串 | 如无量纲 `1`、`cells/mm²`；不可省略 |
| `display` | 必填对象 | 全图层统一的数值到颜色映射，见下一节 |
| `fragments` | 必填，非空数组 | 同一热图的空间分片，物理范围不可重叠 |
| `default_opacity` | 可选，有限数值 `[0,1]` | 图层透明度，默认 `0.7` |
| `initially_visible` | 可选，布尔值 | 默认 `false` |

公共 ID 采用 1–128 个 ASCII 字母、数字、点、短横线或下划线。
可选的扩展说明字段（如 `model`、`provenance`）可以附带；当前显示端不解释它们。
未知 schema、encoding 或 normalization 会被拒绝。改变坐标、数值或配色语义时必须升级
schema 主版本，不得依靠显示端忽略未知字段来兼容。

## 4. 数值与颜色映射

`display` 字段：

| 字段 | 要求 | 含义 |
|---|---|---|
| `vmin`, `vmax` | 必填，有限 JSON 数值 | `vmin < vmax`，差值须有限；禁止布尔值 |
| `normalization` | 可选 | `linear`（默认）或 `log`；对数模式要求 `vmin > 0` |
| `colormap` | 必填 | 2–256 个 RGBA 停靠色，每色为四个 `[0,255]` 整数 |

映射先将数值截断到 `[vmin,vmax]`，再计算：

- 线性：`t = (value - vmin) / (vmax - vmin)`。
- 对数：`t = (ln(value) - ln(vmin)) / (ln(vmax) - ln(vmin))`。

停靠色均匀分布在归一化区间 `[0,1]`；RGBA 各通道在相邻停靠色之间线性插值，
舍入至 8 位整数。因此三色示例中，中间色对应线性模式的 `0.5`；若色阶为 `[1,100]`
且使用对数模式，中间色对应 `10`。不使用命名色表，以免不同库版本产生配色差异。
需要非均匀的视觉过渡时，上游可交付更多停靠色来近似目标映射。

超出色阶的有限值使用端点色，不会自动隐藏；对数模式中零或负值也截断到正的 `vmin`。
上游若需排除这些值，应使用 NaN 或 coverage。有效零值与未预测区域不能混用。
停靠色 alpha 再乘以前端的图层透明度；NaN、正负 Inf、coverage=0 和片段外区域始终透明。

上游应交付原始标量值，不要先转换为 RGB、类别 ID 或按当前图片做隐式 min-max 归一化。
注意力分数若不能跨切片比较，须在上游说明该性质并选择明确的默认显示范围。

## 5. 栅格与空间分片

| 分片字段 | 要求 |
|---|---|
| `prediction` | 必填，指向单通道 float32 或 float64 TIFF／BigTIFF |
| `dimensions` | 必填，`[width,height]`，正整数，须匹配 TIFF 基准层 |
| `origin_um` | 必填，`[x,y]`，有限数值，相对 WSI level 0 左上角，单位微米 |
| `mpp` | 必填，`[mpp_x,mpp_y]`，有限正数，表示**热图栅格**每像素微米数 |
| `revision` | 必填，非空字符串，每次替换数值、几何或 coverage 时更新 |
| `full_coverage` | 必填，布尔值 |
| `coverage` | `full_coverage=false` 时必填；为 true 时不得提供 |

TIFF 使用第一图像序列的基准层和可选金字塔层，不交付多帧／体数据或 RGB 预着色图。
上游使用标准左上原点方向（TIFF Orientation=1），x 向右、y 向下，无旋转和翻转。
`dimensions` 顺序为宽、高；NumPy 数组顺序为行、列，即高、宽。

`origin_um` 指向栅格左上角**边缘**。像素 `(row,col)` 中心为：

```text
x_um = origin_um[0] + (col + 0.5) * mpp[0]
y_um = origin_um[1] + (row + 0.5) * mpp[1]
x_wsi_level0 = x_um / wsi_mpp_x
y_wsi_level0 = y_um / wsi_mpp_y
```

热图 `mpp` 与源 WSI MPP、模型输入 MPP 是不同概念。例如：WSI 为 `0.25 µm/px`，
模型在 `0.5 µm/px` 下输入 patch，相邻输出格点的 stride 为 256 个输入像素，
则热图 `mpp` 为 `128 µm/px`。若第一个输出格点中心位于物理坐标 `(cx,cy)`，
应交付原点 `(cx-mpp_x/2, cy-mpp_y/2)`。不得直接把 patch 左上角当作格点中心。

分片范围为半开区间，不允许重叠；空隙透明。重叠推理窗口的融合、插值、密度估计、
平滑及统计聚合均由上游完成。Patchkit 不从检测点自动生成密度热图。
WSI 必须具有可信的 MPP（或在注册时显式指定），否则无法物理配准。

`coverage.tif` 必须是与数值图同尺寸、同原点、同 MPP 的单通道 uint8 TIFF：
`1=有预测`，`0=无预测`，禁止其他值。`full_coverage=true` 只表示不需要额外覆盖掩膜，
非有限数值仍透明。coverage 值在所访问区域内校验，不会在启动时扫描整个文件。

所有路径相对 manifest 所在目录，禁止绝对路径、`..` 越界及符号链接逃逸。

## 6. 金字塔和缩放语义

支持 tiled TIFF／BigTIFF 及其数值金字塔，推荐大数据使用 256 或 512 像素瓦片和
无损压缩（如 deflate）。上游须在文件中保留浮点值，避免 JPEG 等有损颜色编码。

Patchkit 根据输出尺度选择合适的已有金字塔层，并在该层最近邻采样数值，随后着色。
不在显示端计算均值、最大值、平滑、双线性插值或按视野归一化；未提供金字塔时从基准层
采样。单个热图格点可以对应一个 patch 分数，放大后显示块状网格属于预期行为。

金字塔各层须覆盖同一物理范围并沿用基准层原点；分辨率由层尺寸推导。上游负责声明
聚合语义并保证各层数值、单位与有效性一致。若低倍率层采用均值／最大值等聚合，
应在随附说明中记录该规则。使用 coverage 时，推荐交付相同层级与尺寸的有效性金字塔，
确保低倍率采样不会把无效区域显示为有效。

## 7. 注册与最小导出示例

```bash
uv run wsi-patchkit-viewer --slide case-001=/data/case-001.svs \
  --overlay /data/case-001/tumor-probability/run-001/prediction.json

# 自动发现根目录下的 prediction.json，按 manifest 的 slide_id/overlay_id 注册：
uv run wsi-patchkit-viewer --slide-dir /data/slides --overlay-root /data/results
```

上游可用以下代码写入数值及覆盖文件（使用项目虚拟环境执行）：

```python
from pathlib import Path
import numpy as np
import tifffile

output = Path("case-001/tumor-probability/run-001")
output.mkdir(parents=True, exist_ok=True)
values = np.full((80, 100), 0.5, dtype=np.float32)
coverage = np.ones(values.shape, dtype=np.uint8)
coverage[:10, :10] = 0
values[coverage == 0] = np.nan
for name, data in (("values.tif", values), ("coverage.tif", coverage)):
    tifffile.imwrite(output / name, data, photometric="minisblack",
                     tile=(256, 256), compression="deflate", metadata=None)
# 将第 2 节的 manifest 写至 output / "prediction.json"。
```

替换结果时，先完整写入 TIFF 文件，再原子替换 manifest 并重启／重新注册服务。
图层发现与 manifest 加载发生在服务启动时；不提供目录热加载。瓦片 URL 包含修订指纹，
浏览器色阶覆盖也进入瓦片地址和服务端缓存键，避免沿用旧配色。

## 8. 上游验收清单与当前边界

1. 交付 manifest、原始浮点 TIFF、可选 coverage，以及数值含义／单位／聚合规则说明。
2. 确认文件尺寸、数组轴顺序、MPP、原点、格点中心与 WSI 已知位置对齐。
3. 至少核对低值、中值、高值、零值、无效区域及色阶外值的显示。
4. 跨切片比较时使用相同映射；有金字塔时核对高低倍率的空间与统计一致性。
5. 确认所有分片不重叠，revision 已更新，最终文件完整可读。

v1 提供热图浏览与色阶调整。现有裁剪标签包仍仅导出 indexed 分割掩膜，
不将热图数值转换为类别标签，也不导出热图浮点栅格或带热图的合成截图。
当前不提供鼠标拾取原始数值、阈值筛选、自动密度计算或前端配色编辑。
