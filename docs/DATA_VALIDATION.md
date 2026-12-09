# Android GPU Counter 数据验证报告

## 1. 验证概览与分层结论

| 验证层级 | 结果 | 验证范围 |
| --- | --- | --- |
| 1. 构建通过 | 双 ABI 编译通过 | Android NDK 以 API 24 为目标，使用 `c++_static` 构建 `arm64-v8a` 与 `armeabi-v7a` 采集器。 |
| 2. 离线测试通过 | 42 项单元测试全部通过 | 覆盖 CLI、协议解析、采样窗口质量、CSV 独占创建与逐行写入、JSON 暂存与原子发布，以及 ADB 和显式 Root 策略。 |
| 3. 实机采集通过 | 测试设备 A 可采集 10/10 项，测试设备 B 可采集 9/10 项 | 测试设备 B 在 Android 17 非 Root 环境下无法读取 `GPU Utilization`，JSON 为 `null`，CSV 留空。 |
| 4. Snapdragon Profiler 同场景对照通过 | Adreno 740v2 与 Adreno 830v2 | 两台设备均已核对纹理 L2 未命中率和总线系数。各指标的均值、中位数、口径差异和待验证项见下文。 |

| 测试设备 | GPU 平台 | 系统与权限 | 对照负载 |
| --- | --- | --- | --- |
| 测试设备 A | Adreno 740v2，`id=0x43050a01`，`A7xx / a7xx_gen2`，6 SP | Android 16，arm64-v8a，非 Root | 固定负载场景 A（A7xx，重载带宽与片元场景，约 30 秒采样窗口） |
| 测试设备 B | Adreno 830v2，`id=0x44050001`，`A8xx / a8xx_gen1`，6 SP | Android 17，arm64-v8a，非 Root | 固定负载场景 B（A8xx，中低载场景，约 30 秒采样窗口） |

每次对照均在同一次应用启动内进行。本工具（下称 AGC）与参考工具 Snapdragon Profiler（下称 SDP）分别采集同一固定负载场景的两个时段。表中“偏差”指相对于 SDP 的差值比例，“倍数”指 AGC 与 SDP 的比值。偏差保留对照统计的原有精度，表中读数按所列位数显示。带宽使用 MiB/s，图元、顶点与片元速率使用 K/s（千次/秒）。

## 2. 已验证的实机对照数据（脱敏汇总）

### 2.1 Adreno 740v2（A7xx / `a7xx_gen2`）首次基线对照

测试设备 A，固定负载场景 A。基线使用修复前的 `bus_scale = 4`。本次 SDP 导出未勾选 `Shaders Busy`。

| 指标 | AGC 均值 | SDP 均值 | 相对偏差或倍数 | 判读 |
| --- | ---: | ---: | ---: | --- |
| `Texture L2 Miss` | 1.490% | 1.493% | -0.17% | 与 SDP 吻合，确认 A7xx 在此设备使用系数 `2.0`。 |
| `Read Total` | 3188.40 MiB/s | 3185.85 MiB/s | +0.08% | |
| `Write Total` | 3223.48 MiB/s | 3216.17 MiB/s | +0.23% | |
| `Pre-Clipped Polygons` | 85.49 K/s | 85.02 K/s | +0.55% | |
| `Vertices Shaded` | 2888.42 K/s | 2794.74 K/s | +3.35% | |
| `Fragments Shaded` | 2,529,530 K/s | 2,525,881 K/s | +0.14% | |
| `GPU Bus Busy` | 37.94% | 76.00% | **0.50×** | `bus_scale = 4` 使归一化分母达到应有值的 2 倍。 |
| `Stalled on System Memory` | 0.0264% | 0.0463% | **约 0.57×** | 与总线忙碌度共用分母，呈现同源的约 2 倍偏差。 |
| `GPU Utilization` | 62.97% | 18.51% | 口径不同 | AGC 为当前频点的忙碌时间占比，SDP 按最高频率折算。 |

### 2.2 Adreno 740v2（A7xx / `a7xx_gen2`）修复 `bus_scale = 2` 后复测

测试设备 A，固定负载场景 A。下表及 2.3 节中的“—”表示未报告该统计量。中位数按 AGC、SDP 的顺序列出。

| 指标 | AGC 均值 | SDP 均值 | 均值偏差 | 中位数（AGC / SDP） |
| --- | ---: | ---: | ---: | ---: |
| `GPU Bus Busy` | 80.21% | 76.54% | +4.79% | 80.19% / 76.53% |
| `Stalled on System Memory` | 0.0424% | 0.0400% | +6.1% | 0.0342% / 0.0394% |
| `Texture L2 Miss` | 1.515% | 1.500% | +1.02% | — |
| `Read Total` | 3184.27 MiB/s | 3190.50 MiB/s | -0.20% | — |
| `Write Total` | 3214.63 MiB/s | 3220.43 MiB/s | -0.18% | — |
| `Pre-Clipped Polygons` | 84.99 K/s | 85.33 K/s | -0.40% | — |
| `Fragments Shaded` | 2,524,323 K/s | 2,529,000 K/s | -0.18% | — |
| `Shaders Busy` | 61.37% | 68.74% | -10.7% | — |
| `Vertices Shaded` | 1814.9 K/s | 2750.2 K/s | — | — |
| `GPU Utilization` | 59.47% | 18.40% | 口径不同 | — |

修正分母后，`GPU Bus Busy` 的 2 倍偏差消除。剩余约 4.8% 的差异与两个采样时段的 GPU 活跃时钟浮动（AGC 为 130.79 MHz，SDP 为 142.72 MHz）及动态分箱顶点数变化有关。AGC 窗口内分箱顶点数临时降低，也反映在该次 `Vertices Shaded` 均值上。`Shaders Busy` 的差异见第 3 节问题 5。

### 2.3 Adreno 830v2（A8xx / `a8xx_gen1`）修复 `Texture L2 Miss` 系数为 `1.0×` 后复测

测试设备 B，固定负载场景 B。修复前 `Texture L2 Miss` 约为 SDP 的 2 倍。修复后该指标的中位数偏差为 +0.05%。同场景的 `GPU Bus Busy` 均值偏差为 -0.11%，确认该设备的 `bus_scale = 4`。

| 指标 | AGC 均值 | SDP 均值 | 均值偏差 | 中位数（AGC / SDP） | 中位数偏差 |
| --- | ---: | ---: | ---: | ---: | ---: |
| `GPU Bus Busy` | 13.29% | 13.31% | -0.11% | 13.36% / 13.40% | -0.33% |
| `Shaders Busy` | 63.43% | 63.36% | +0.11% | 64.02% / 63.85% | +0.26% |
| `Read Total` | 548.60 MiB/s | 547.49 MiB/s | +0.20% | — | — |
| `Write Total` | 371.29 MiB/s | 371.46 MiB/s | -0.05% | — | — |
| `Texture L2 Miss` | 5.933% | 5.890% | +0.73% | 5.958% / 5.955% | +0.05% |
| `Stalled on System Memory` | 0.1437% | 0.1394% | +3.1% | 0.1381% / 0.1362% | +1.4% |
| `Vertices Shaded` | 1391.1 K/s | 1401.6 K/s | -0.75% | — | — |
| `Fragments Shaded` | 642,583 K/s | 638,992 K/s | +0.56% | — | — |
| `Pre-Clipped Polygons` | 810.2 K/s | 742.5 K/s | +9.1% | 803.2 K/s / 730.6 K/s | +9.9% |
| `GPU Utilization` | `null` | 6.34% | 不可比较 | — | — |

`GPU Utilization` 在 Android 17 非 Root 环境下受 SELinux 读取权限限制，SDP 的 6.34% 为满频折算值。`Pre-Clipped Polygons` 的差异见第 3 节问题 5。

## 3. 发现的问题、根因与已完成的修改

### 问题 1（已修复）A8xx 纹理 L2 未命中率偏高 2 倍

早期实现对所有代际统一使用 Mesa `fd_pps_a7xx.cc` / `fd_pps_a8xx.cc` 的 `2×`。Mesa 的 A8xx 实现从 A7xx 复制并改名时沿用了该系数，未重新校准。在测试设备 B 上，这使 `Texture L2 Miss` 达到 SDP 的 2 倍。

`collector/src/qcom/kgsl.cpp` 现按代际使用浮点系数 `texture_miss_scale`。A6xx 取 `0.5`（Mesa `fd_pps_a6xx.cc`，待实机验证），A7xx 取 `2.0`，A8xx 取 `1.0`。Adreno 740v2 基线与复测均确认 A7xx 系数，Adreno 830v2 复测确认 A8xx 系数。

### 问题 2（已修复）Adreno 740v2 的两项总线指标约为参考值的一半

早期实现沿用 Mesa `fd_pps_a7xx.cc` 中未启用的 `4 × RBBM_STATUS_MASKED` 作为分母，同时影响 `GPU Bus Busy` 和 `Stalled on System Memory`。同场景对照反推，Adreno 740v2（`a7xx_gen2`）的分母系数为 `2.00×`，Adreno 830v2（A8xx 继承 `a7xx_gen3`）为 `4.00×`。

| Mesa 子代（`freedreno_devices.py`） | 涵盖型号 | 现用 `bus_scale` | 实机证据 |
| --- | --- | ---: | --- |
| `a7xx_gen1` | 722、725、730 | 2 | 按子代推定，待实机验证。 |
| `a7xx_gen2` | 735、740、740v3、A32、X1-45、X1-85 | 2 | Adreno 740v2 已复测，其余型号待验证。 |
| `a7xx_gen3` | 750 | 4 | 按子代推定，待实机验证。 |
| A8xx | 已定义布局的 A8xx 型号 | 4 | Adreno 830v2 已对照，其余型号待验证。 |

### 问题 3（设计口径与系统权限，非缺陷）GPU Utilization

- **口径差异。** AGC 读取 KGSL `gpubusy`，计算当前运行频率下忙碌时间占总时间的比例。SDP 按相对最高频率折算利用率。测试设备 A 上 62.97% 与 18.51% 的基线读数对应这两种口径。
- **权限限制。** 在测试设备 B 的 Android 17 非 Root 环境下，SELinux 禁止 `adb shell` 读取设备端的 `/sys/class/kgsl/kgsl-3d0/gpubusy`、`gpuclk` 等 sysfs 节点。AGC 在 JSON 中写 `null`、在 CSV 中留空，以保留缺失值与实测零值的区别。

### 问题 4（已按质量规范处理）GBIF 计数器回退

GPU 空闲或进入 IFPC（帧间断电）可能使 GBIF 累计读数回退，跨越回退点的差值失效。采集器将受影响指标置空，继续输出有效指标，并将该窗口标为 `partial`。整窗均无可用指标时标为 `unavailable`。

### 问题 5（已记录，待多场景验证）图元计数与着色器忙碌度

| 指标与场景 | 对照观察 | 待核对的事件语义 |
| --- | --- | --- |
| A8xx `Pre-Clipped Polygons` | 测试设备 B 的均值高 9.1%，中位数高 9.9%。 | AGC 沿用 Mesa `fd_pps_a8xx.cc` 的后端事件 `A8XX_PERF_TSE_BE_INPUT_PRIM`。前端分箱事件 `A8XX_PERF_TSE_FE_INPUT_PRIM` 与后端事件对输入图元、空图元的计次可能不同，需核对 `NULL_PRIM`。 |
| A7xx / A8xx `Shaders Busy` | 测试设备 A 的重贴图场景中，AGC 为 61.37%，SDP 为 68.74%，同期按 TP 统计为 67.64%。测试设备 B 在 `SP_BUSY > TP_BUSY` 时，AGC 为 63.43%，SDP 为 63.36%。 | AGC 按 Mesa 优先采用 `SP_BUSY_CYCLES`。测试设备 A 上 `TP_BUSY_CYCLES` 更接近 SDP。需覆盖更多场景，才能判断 SDP 的结果是否更符合 `max(SP_BUSY, TP_BUSY)`。 |

上述两项保留现有事件和公式。已完成 `arm64-v8a` / `armeabi-v7a` 采集器重新构建，42 项离线单元测试全部通过。

## 4. 尚未验证的项目（缺口清单）

| 范围 | 尚缺的验证 |
| --- | --- |
| Qualcomm Adreno A6xx 全系列 | 待实机对照的项目包括 `Texture L2 Miss` 的 `0.5×` 系数（Mesa `fd_pps_a6xx.cc`）、`bus_scale`、`HLSQ_QUADS` / `HLSQ_PIXELS` 以及 A630 的 VBIF 路径。 |
| Qualcomm Adreno A7xx 其他型号 | `a7xx_gen1` 的 722/725/730 与 `a7xx_gen2` 的 735/740v3/A32/X1-45/X1-85 待实测。**Adreno 750** 的 `bus_scale = 4` 仅按 `a7xx_gen3` 子代推定，应优先用真机与 SDP 对照。 |
| Qualcomm Adreno A8xx 其他型号 | 810/829/840/X2-85/X2-90 均待实机采集与 SDP 对照。830 系列的对照证据限于测试设备 B。 |
| 次要公式细节的多场景验证 | A8xx `Pre-Clipped Polygons` 需比较 `TSE_BE_INPUT_PRIM`、`TSE_FE_INPUT_PRIM` 与 `NULL_PRIM`。A7xx/A8xx `Shaders Busy` 需比较 `SP_BUSY` 与 `max(SP_BUSY, TP_BUSY)`。 |
| Arm Mali / Immortalis 全系列 | Valhall / 5th Gen 硬件、`KINSTR_PRFCNT` 和旧版后端均缺实机验证，也缺少与 Arm Streamline 的同场景对照。 |
| 32 位 ABI 与 `--root` 提权路径 | `armeabi-v7a` 的真机运行及 compat ioctl 待验证。还需在 Android 17 等受限系统上验证显式 `--root` 能否恢复 `gpubusy` 的读取和 `GPU Utilization` 的采集。 |
