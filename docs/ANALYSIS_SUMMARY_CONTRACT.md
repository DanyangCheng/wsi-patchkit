# 上游 → WSI Patchkit 量化分析文本描述交付契约

状态：v1  
契约标识：`wsi-patchkit-analysis/v1`  
适用范围：上游推理、统计或质控流水线向 WSI Patchkit 交付切片级量化分析文本与结构化摘要  
规范关键词：`必须`、`不得`、`应当`、`可以`

## 1. 目标与职责边界

本契约使上游能够在**不耦合任何具体病理指标或领域语义**的前提下，向查看器右侧折叠栏交付任意量化分析结果。

- **上游全权负责量化语义与格式表达**：指标定义、计算口径、数值精度与四舍五入、单位、百分比格式、阈值判定、参考区间与文字结论均由上游完成，并格式化为最终展示字符串。
- **Patchkit 仅负责校验、切片绑定、权限隔离、热重载与安全渲染**：
  - Patchkit **不得**解析或推断指标名称、单位、阈值语义；
  - Patchkit **不得**对上游交付数值执行二次统计或自动重算；
  - 当关联图层存在用户手动掩码编辑时，Patchkit 仅在界面客观提示“量化结果仍对应上游原始预测”，不修改或重算分析文本。

## 2. 交付目录与发现机制

每个量化分析交付为一个名为 `analysis.json` 的清单文件（以及可选的同目录外置纯文本文件），直接由现有 `--overlay-root` 递归扫描（或通过 `--overlay` 显式传入），可与 `prediction.json` 共存于同一目录，也可独立部署。

```text
outputs/case-001/
├── tumor-mask/run-001/
│   ├── prediction.json      # 空间分割图层（可选）
│   └── analysis.json        # 与该分割共目录的分析描述（互不影响 revision）
└── ihc-summary/run-002/
    ├── analysis.json        # 无空间图层或跨图层联合量化结果
    └── summary.txt          # 可选：外置纯文本说明
```

- 同一切片允许存在多个不同 `analysis_id` 的结果，按 `(order, display_name, analysis_id)` 排序展示。
- 无论切片是否包含 MPP 元数据，均支持挂载 `analysis.json`（如纯扫描质控、整片分级等无空间坐标任务）。
- 发布时**必须**先写入外置文本文件并刷盘，最后以原子重命名方式写入 `analysis.json`，避免读到半写入文件。

## 3. Manifest 完整示例

### 3.1 极简纯文本接入

```json
{
  "schema": "wsi-patchkit-analysis/v1",
  "slide_id": "case-001",
  "analysis_id": "qc-summary",
  "display_name": "切片质控",
  "revision": "run-001",
  "text": "有效组织占比：62.4%\n模糊区域占比：1.2%\n结论：满足分析要求"
}
```

### 3.2 结构化展示原语接入

```json
{
  "schema": "wsi-patchkit-analysis/v1",
  "slide_id": "case-001",
  "analysis_id": "ki67-quant",
  "display_name": "Ki-67 量化结果",
  "revision": "run-003",
  "order": 10,
  "initially_expanded": true,
  "overlay_id": "nuclei",
  "summary": "阳性率 42.8%（高表达）",
  "blocks": [
    {
      "type": "kv",
      "title": "核心指标",
      "items": [
        {"label": "阳性率", "value": "42.8%", "note": "1,284 / 3,000"},
        {"label": "分析面积", "value": "15.23 mm²"},
        {"label": "热点区阳性率", "value": "61.5%"}
      ]
    },
    {
      "type": "table",
      "title": "分区统计",
      "columns": ["区域", "细胞数", "阳性率"],
      "rows": [
        ["肿瘤核心", "2,100", "45.2%"],
        ["浸润前沿", "900", "37.2%"]
      ]
    },
    {
      "type": "list",
      "title": "质控说明",
      "items": [
        "已自动排除坏死与折叠伪影区域",
        "结果仅用于研究参考"
      ]
    },
    {
      "type": "text",
      "title": "备注",
      "tone": "muted",
      "text": "由上游流水线直接交付展示。"
    }
  ],
  "provenance": {
    "pipeline": "ki67-quantifier",
    "version": "1.4.0",
    "generated_at": "2026-12-04T12:00:00Z"
  }
}
```

## 4. 顶层字段规范

| 字段 | 必填 | 类型与约束 | 说明 |
|---|---|---|---|
| `schema` | 是 | 固定字符串 | 必须为 `"wsi-patchkit-analysis/v1"` |
| `slide_id` | 是 | 公共 ID | 匹配已注册切片公共 ID 或唯一源文件 stem 别名 |
| `analysis_id` | 是 | 公共 ID | 1–128 位 ASCII 字母、数字、`.`, `-`, `_`，同一切片内唯一 |
| `display_name` | 否 | 单行非空字符串（≤ 200） | 卡片标题，默认回退 `analysis_id` |
| `revision` | 是 | 单行非空字符串（≤ 200） | 内容变更时应当更新，用于标识上游发布版本 |
| `summary` | 否 | 单行非空字符串（≤ 200） | 折叠状态下展示在标题旁的摘要预览 |
| `text` | 否 | UTF-8 字符串 | 顶层自由文本；与 `text_file` 互斥 |
| `text_file` | 否 | 相对路径字符串 | 指向同目录或子目录内的 UTF-8 文本文件，不得越出清单目录或为符号链接逃逸 |
| `blocks` | 否 | 数组 | 语义无关展示原语数组；`text`、`text_file`、`blocks` 至少提供一个有效块 |
| `overlay_id` | 否 | 公共 ID | 可选关联图层 ID；Patchkit 不强制该图层存在 |
| `order` | 否 | 整数（禁止布尔值） | 排序权重，默认 `0`，升序排列 |
| `initially_expanded` | 否 | 布尔值 | 卡片初始是否展开，默认 `true` |
| `provenance` | 否 | 字符串或键值对象 | 可选元信息（默认折叠），Patchkit 仅展示不解释语义 |

## 5. 展示原语规范（`blocks`）

`blocks` 仅定义 4 种纯排版原语，未知 `type` 或未声明字段将被拒绝：

1. **`text`**：纯文本段落
   - `title`（可选，单行 ≤ 200）
   - `tone`（可选，`"default"` | `"muted"` | `"warning"`，默认 `"default"`）
   - `text`（必填，非空字符串）
2. **`kv`**：键值对指标列表（适合窄栏数值对齐）
   - `title`（可选，单行 ≤ 200）
   - `items`（必填，1–200 项对象）：每项包含 `label`（必填，单行 ≤ 200）、`value`（必填，非空 ≤ 500）、`note`（可选，非空 ≤ 500）
3. **`table`**：二维字符串表
   - `title`（可选，单行 ≤ 200）
   - `columns`（必填，1–12 个单行非空表头字符串，每项 ≤ 120）
   - `rows`（必填，0–200 行字符串数组）：每行长度必须与 `columns` 一致，允许空单元格 `""`（每格 ≤ 500）
4. **`list`**：项目符号列表
   - `title`（可选，单行 ≤ 200）
   - `items`（必填，1–200 项非空字符串，每项 ≤ 1000）

## 6. 安全与体量限制

- 必须使用 UTF-8 编码；禁止 JSON 中出现 `NaN`、`Infinity`、`-Infinity`；禁止 ASCII 控制字符（`\n`、`\t` 除外）。
- 单个 `analysis.json` ≤ 256 KiB；外置 `text_file` ≤ 128 KiB；`blocks` 最多 50 个，全部正文总字符数 ≤ 65,536；`provenance` 最多 32 项且总长 ≤ 4,096 字符。
- 所有文本在查看器中均以纯文本节点（`textContent`）安全渲染，不解析 HTML 或脚本标签，允许安全出现 `< 1%`、`>= 20%` 等数学符号。

## 7. 热重载与访问控制

- 运行期间新增、修改或删除 `analysis.json`（及关联 `text_file`）会被定时扫描器发现并通过 SSE `slides-changed` 推送至前端，查看器原位刷新并保留用户当前的卡片折叠/展开状态。
- 热重载过程中若检测到半写入或非法 JSON，Patchkit 会保留上一次合法版本并记录告警日志，避免面板闪烁或崩溃。
- `GET /api/slides/{slide_id}` 与 `GET /api/slides/{slide_id}/analyses` 均遵循现有的切片组授权与会话鉴权规则，并携带 `Cache-Control: no-store`。
