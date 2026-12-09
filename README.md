# Android GPU Counter 采集工具

通过 ADB 采集 Android **全设备 GPU Counter**，保存为 CSV 或 JSON。**运行后持续采集，按 Ctrl+C 停止并保存。**

电脑端使用 Python 标准库，负责选设备、部署采集器、接收数据和保存结果。手机端运行通过 ADB 推送的独立 C++ 采集器，通过 Qualcomm KGSL 或 Arm Mali 驱动读取硬件计数器。

## 快速开始

1. 在电脑上准备 Python 3.12 和 Android SDK Platform-Tools，将 `adb` 加入 `PATH`，或设置 `ANDROID_SDK_ROOT` 指向 Android SDK。项目随附两种 ABI 的预编译采集器。 [Android SDK Platform-Tools](https://developer.android.com/tools/releases/platform-tools)
2. 在手机上启用开发者选项和 USB 调试，连接电脑并授权 USB 调试。
3. 在项目目录打开 PowerShell，依次查看设备、检查采集条件、查看指标并开始采集。

```powershell
py -3.12 android_gpu_counter.py devices
py -3.12 android_gpu_counter.py doctor
py -3.12 android_gpu_counter.py counters
py -3.12 android_gpu_counter.py capture
```

运行要观察的游戏或场景。采集器以 1 秒为目标采样周期，每行对应设备报告的硬件采样区间。按 **Ctrl+C** 后等待终端提示保存路径，默认结果写入 `captures/<时间戳>/gpu.csv`。

| 选项 | 用途 |
| --- | --- |
| `--serial <序列号>` 或 `-s <序列号>` | 多台设备在线时指定目标。序列号可从 `devices` 获取。适用于 `doctor`、`counters`、`capture`。 |
| `--root` | 在已 Root 的设备上显式通过 `su` 启动采集器。默认使用 ADB shell 权限。适用于 `doctor`、`counters`、`capture`。 |
| `--output <路径>` | 为 `capture` 指定结果路径，后缀须匹配格式。已有结果文件会被保留并报错。 |
| `--format csv\|json` | 默认 CSV。JSON 额外保存设备信息、指标定义、窗口质量和采集汇总。 |
| `--console key\|all\|none` | 终端显示重点指标（默认）、全部指标或隐藏数据行。文件始终保存全部指标。 |
| `--debug` | 采集时额外保存原始设备消息和硬件读数。 |

`doctor` 会报告驱动节点、权限和后端可用性。若提示 `permission_denied` 且检测到 `su`，可显式用 `doctor --root` 重试，之后在需要提权的采集命令中同样加上 `--root`。

## 输出文件

- **CSV** 使用 UTF-8 BOM。首列 `time_ms` 是设备相对采样区间起点（毫秒），后续列使用 Counter 原名。缺失值留空，真实的零保留为数值。
- **JSON** 使用 `android_gpu_counter.rows.v1`，会话结果为 `completed`、`partial` 或 `failed`。采集期间先写入 `.json.part`，收尾时原子发布完整文件。缺失值写为 `null`。
- **Debug** 写入 `captures/<时间戳>/debug/`，独立于 `--output` 指定的结果路径。`session.json` 保存会话配置和统计，`messages.jsonl` 保存协议帧、驱动杂讯和通过设备端 `--raw` 返回的原始读数。

```powershell
py -3.12 android_gpu_counter.py capture --format json --console all --debug
```

## GPU Counter 指标

逐项解读、跨平台对照与瓶颈排查示例见 [GPU Counter 指标指南](docs/GPU_COUNTER_GUIDE.md)。

两套采集后端基于公开接口和计数器定义独立实现。具体设备能读取的指标以 `counters` 和采集结果为准。表中保留导出单位 `MB/s`，数值按 MiB/s（每秒 1,048,576 字节）计算。

### Qualcomm Adreno（10 项）

设备参数和硬件事件选择器参考 Mesa Freedreno，采集通过 Linux KGSL 接口。 [Mesa Freedreno](https://docs.mesa3d.org/drivers/freedreno.html) · [Linux KGSL 用户态接口](https://android.googlesource.com/kernel/msm.git/+/22ba0d986cb09f28ee9e10f9a90b602802119565/include/uapi/linux/msm_kgsl.h)

| Counter | 单位 | 含义 |
| --- | --- | --- |
| `GPU Utilization` | % | KGSL `gpubusy` 报告的忙碌时间占总时间的比例。 |
| `GPU Bus Busy` | % | 将统一缓存（UCHE）仲裁停顿周期及外部总线读写节拍数相加，再按 GPU 活跃周期和总线系数归一化的估算值。 |
| `Shaders Busy` | % | 着色器处理器（SP）忙碌周期按 GPU 活跃周期和着色器容量归一化的比例。SP 计数器未注册或其差值为零时使用纹理处理器（TP）忙碌周期。 |
| `Read Total` | MB/s | GPU 外部总线读取带宽。 |
| `Write Total` | MB/s | GPU 外部总线写入带宽。 |
| `Texture L2 Miss` | % | 由纹理路径外部读取节拍数和纹理读请求数估算的 L2 未命中率。 |
| `Stalled on System Memory` | % | UCHE 仲裁停顿周期按 GPU 活跃周期和总线系数归一化的比例。 |
| `Pre-Clipped Polygons` | K/s | 每秒进入图元处理阶段的图元数，以千为单位。 |
| `Vertices Shaded` | K/s | 每秒顶点着色器调用次数，以千为单位。 |
| `Fragments Shaded` | K/s | 每秒着色的片元数量，以千为单位。 |

### Arm Mali / Immortalis（16 项）

计数器布局和读数接口参考 Arm `libGPUCounters` 的公开规范。 [Arm libGPUCounters](https://github.com/ARM-software/libGPUCounters) · [Arm GPU Counter 参考手册](https://arm-software.github.io/libGPUCounters/)

| Counter | 单位 | 含义 |
| --- | --- | --- |
| `Non-Fragment` | % | 非片元队列活跃周期占 GPU 活跃周期的比例。 |
| `Fragment` | % | 片元队列活跃周期占 GPU 活跃周期的比例。CSF 后端扣除片元队列就绪但受阻的周期。 |
| `Overdraw` | fragments/pixel | 片元线程数除以从片元任务数估算的像素数。 |
| `Pixels Throughput` | cycles/pixel | GPU 活跃周期数除以估算像素数。 |
| `Bus Read` | MB/s | L2 缓存从外部总线读取的带宽。 |
| `Bus Write` | MB/s | L2 缓存向外部总线写入的带宽。 |
| `L2 Load/Store` | MB/s | 每个着色器核心从 L2 到加载/存储单元的平均读取带宽。 |
| `L2 Texture` | MB/s | 每个着色器核心从 L2 到纹理单元的平均读取带宽。 |
| `Input Primitives` | count/s | 每秒可见图元与被剔除或裁剪图元的总数。 |
| `Visible Primitives` | count/s | 每秒判定为可见的图元数。 |
| `Culled Primitives` | count/s | 每秒由图元分块处理器（Tiler）剔除或裁剪计数汇总得到的图元数。 |
| `Shader Cycles` | cycles/s | 每个着色器核心每秒平均活跃周期。 |
| `Shader Fragment Cycles` | cycles/s | 每个着色器核心每秒平均片元处理活跃周期。 |
| `Shader Arithmetic Cycles` | cycles/s | 每个着色器核心每秒平均算术指令数。 |
| `Shader Load/Store Cycles` | cycles/s | 每个着色器核心每秒平均内存读、写及原子操作数。 |
| `Shader Texture Cycles` | cycles/s | 每个着色器核心每秒平均纹理过滤操作数，或所对应型号的纹理坐标发射次数。 |

## 兼容性与验证范围

- **实机采集与 Snapdragon Profiler 同场景对照**已覆盖两个平台。Adreno 740v2 / A7xx / Android 16，非 Root，可采集 10/10 项指标。Adreno 830v2 / A8xx / Android 17，非 Root，可采集 9/10 项，受系统权限限制，`GPU Utilization` 为 `null`。逐项对照数据与偏差分析见[数据验证报告](docs/DATA_VALIDATION.md)。
- **待实机验证**的范围包括 Adreno A6xx 全系列、其他 A7xx/A8xx 型号、Mali / Immortalis、32 位设备及 `--root` 路径。
- GPU 休眠或 IFPC（帧间断电）可能导致部分硬件计数器重置。检测到重置且仍有可用读数时，区间标记为 `partial`，受影响的指标留空。全部不可用时，结果窗口为 `unavailable`。 [KGSL IFPC 实现说明](https://android.googlesource.com/kernel/msm/+/42127c5f1df6f885c1083a69379d1143f2ecc570)

## 重新编译采集器

安装 Android NDK、CMake 和 Ninja。设置 `ANDROID_SDK_ROOT` 指向 Android SDK，或通过 `ANDROID_NDK_HOME` 指定 NDK。脚本可使用 SDK 自带的 CMake 和 Ninja，也可从 `PATH` 查找。 [安装 NDK 和 CMake](https://developer.android.com/studio/projects/install-ndk)

```powershell
py -3.12 scripts/build_collector.py
```

默认使用 Android API 24 同时构建两个 ABI，更新 `bin/arm64-v8a/android_gpu_collector` 和 `bin/armeabi-v7a/android_gpu_collector`。可加 `--abis arm64-v8a` 或 `--abis armeabi-v7a` 只构建其中一个。

## 运行测试

测试使用标准库 `unittest`，通过模拟 ADB 和本地子进程运行，无需连接手机。测试产生的数据写入自动清理的临时目录。

```powershell
py -3.12 -m unittest discover -s tests -v
```

如需在运行时同时禁止 Python 生成 `__pycache__`，先在当前 PowerShell 设置 `$env:PYTHONDONTWRITEBYTECODE = '1'`。

## 许可证

本项目采用 **GPL-3.0-or-later** 许可证，详见 [LICENSE](LICENSE)。
