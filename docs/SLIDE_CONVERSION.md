# 全切片格式转换

`wsi-patchkit-convert` 支持 KFB 和 SDPC 输入，输出分块 BigTIFF。
默认保留源切片的原生金字塔层、各层尺寸、MPP 和读取器提供的扫描属性。
输出范围为切片金字塔，标签图和宏观图等关联图像不包含在内。

## 单文件转换

在项目根目录运行：

```powershell
uv run wsi-patchkit-convert D:/slides/sample.kfb D:/tiff/sample.tiff --workers 4
uv run wsi-patchkit-convert /data/slides/sample.sdpc /data/tiff/sample.tif --compression deflate
```

也可以直接以 Python 模块运行：

```powershell
./.venv/bin/python -m wsi_patchkit.convert /data/slides/sample.kfb /data/tiff/sample.tiff
```

单文件模式接受 `.tif` 和 `.tiff` 作为输出扩展名。
在 Linux 上使用 SDPC 时，如 OpenSDPC 需要原生库搜索路径，请参照
[SDPC 读取器配置](../README.md#sdpc-reader-on-linux) 设置。
`kfb-to-tiff` 是 `wsi-convert` 的命令别名，使用相同的格式识别和输出规则。

## 性能策略

- 默认 `--compression jpeg`：对块尺寸、JPEG 颜色格式和色度采样兼容的 KFB 块，
  直接复制原始 JPEG 字节，省去解码、拼接和重新编码，且这些块没有新增有损压缩。
- 边缘块、缺失块、采样不一致的块或重设分块尺寸后的块，通过项目的读取器转换；
  透明背景合成白色。SDPC 由 OpenSDPC 解码。JPEG 模式下，解码后的块按
  `--quality` 压缩，默认质量 90。
- 分块读取和必要的编码使用线程池。每个线程有独立的切片句柄，KFB 也有独立的索引连接，
  TIFF 按行优先顺序由一个线程写入，避免共享读取句柄或并发写 TIFF。
- 不把整张切片解码进内存；默认最多排队 `2 × workers` 个块。
  `--buffer-tiles` 可以进一步限制队列。TIFF 块偏移表仍随块数量增长。
- KFB 原生分块尺寸能用于 TIFF 时默认沿用，否则使用 512。SDPC 默认使用 512。
  `--tile-size` 必须是 16 的正整数倍；改变 KFB 块尺寸会取消原始 JPEG 直接复制。
- 索引缓存默认保存在输出文件旁的 `.kfb-index` 文件夹，后续运行可以复用。
  可用 `--index-cache-dir D:/cache/kfb-index` 指定共享缓存目录。

`--workers` 默认取 CPU 数量与 4 中的较小值。建议从 2–4 个线程开始测量，
也可以尝试 1 个线程：如果绝大多数块可以直接复制，磁盘吞吐通常比 CPU 更关键，
增加线程不一定更快。机械硬盘、网络共享尤其需要根据实际读写速度调整。
实际速度还受切片尺寸、索引首次构建、异常块修复和磁盘性能影响。

转换时显示单张切片的进度条，按所有待导出金字塔层的总块数计算百分比，
同时显示块数、处理速度和预计剩余时间。进度条旁的 `slides 2/10, failed 0`
表示已处理 2 张、共 10 张，其中失败 0 张；失败的切片也计入已处理数量。
`--jobs` 并行转换时，每张正在处理的切片各占一条进度条。首次构建索引期间，
尚未确定总块数，进度条会先显示文件名，随后开始更新块进度。
完成后输出耗时、文件大小和直接复制的块数，可据此判断是否走到了快速路径。

本机合成数据测试：4096 × 4096 RGB 图像、256 个 256 × 256 JPEG 块、
KFB 文件约 18.9 MiB。以下时间包含 TIFF 写入；第一次复制还包含索引构建，
后续运行复用索引。测试源数据和磁盘缓存条件不同于真实大切片，结果用于比较路径：

| 转换方式 | 1 个线程 | 4 个线程 |
| --- | --- | --- |
| 原始 JPEG 复制 | 0.082 秒 | 0.077 秒 |
| 全部重新 JPEG 编码 | 0.504 秒 | 0.331 秒 |
| 无损 Deflate | 1.639 秒 | 0.475 秒 |

另测 32 × 32 小块时，线程调度开销超过并行收益。因此对于小块切片或纯复制场景，
可尝试 `--workers 1`，并通过 `--jobs` 并行转换多个文件。

## 批量并行转换

```powershell
uv run wsi-patchkit-convert D:/slides D:/tiff --recursive --jobs 2 --workers 4
```

输入目录选择 `.kfb` 和 `.sdpc` 文件，扩展名大小写不敏感。`--recursive` 包含子目录，
输出保留相对目录结构，例如 `D:/slides/group/a.sdpc` 写入 `D:/tiff/group/a.tiff`。
同一相对目录下的 `a.sdpc` 和 `a.kfb` 会生成同名目标，批量命令会在写入前报错。

`--jobs` 控制同时转换的文件数，默认 1；`--workers` 是每个文件的块处理线程数。
上例最多使用 8 个块处理线程，另有文件调度线程。避免同时把两者设得过大。
批处理中单文件失败会报告原因并继续处理其他文件，最终退出码为 1；全部成功为 0。

## 质量和输出选项

| 参数 | 用途 |
| --- | --- |
| `--compression jpeg` | 默认选项，兼容的 KFB JPEG 块直接复制，其余块编码为 JPEG |
| `--verify-jpeg` | 复制前完整解码检查 KFB JPEG，降低损坏压缩数据被原样复制的风险 |
| `--reencode --quality 95` | 关闭 KFB JPEG 直拷，并以质量 95 编码解码后的块 |
| `--compression deflate` | 快速级别 1 的无损压缩，保留读取器返回的 RGB 像素 |
| `--compression none` | 无压缩，保留 RGB 像素，但文件可能非常大 |
| `--level0-only` | 只输出最高分辨率层，减少总读写量 |
| `--overwrite` | 成功转换后替换已有目标，默认拒绝覆盖 |

默认快速路径检查 JPEG 标记、尺寸和颜色采样，不完整解码每个原始块。
若需要检查原始压缩数据，请加 `--verify-jpeg`；若要求全部像素无新增有损变化，
使用 `--compression deflate` 或 `--compression none`。
这里的“无损”指保留源读取器返回的已解码 RGB 像素。

输出总是 BigTIFF，支持超过 4 GiB 的文件；打开软件需要支持 BigTIFF。
原有缩小层使用 TIFF SubIFDs 保存。一些第三方读取器仅识别整数倍率金字塔；
本项目的 `TiffReader` 也支持 KFB 常见的非整数倍率缩小层。

脚本先写同目录下的临时 `.partial` 文件，成功后再发布目标。
正常异常退出会清理临时文件，已有目标只有在 `--overwrite` 且转换成功后才会被替换。
默认的无覆盖发布使用文件系统硬链接，支持 NTFS 和常规 Linux 文件系统；
不支持硬链接的输出文件系统可使用 `--overwrite` 发布到允许替换的目标路径。

## Python 调用

```python
from wsi_patchkit.convert import convert_to_tiff

result = convert_to_tiff(
    "D:/slides/sample.kfb",
    "D:/tiff/sample.tiff",
    workers=4,
    compression="jpeg",
    buffer_tiles=8,
    progress=print,
)
print(result.seconds, result.copied_tiles, result.tiles)
```

Python API 可通过 `tile_progress=callback` 接收数值进度：
`callback(completed, total)` 在读取元数据后先收到 `(0, total)`，随后随 TIFF
消费瓦片逐块更新。`total` 包含所有导出层，使用 `level0_only=True` 时只统计最高分辨率层。
