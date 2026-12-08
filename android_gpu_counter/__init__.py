"""Android GPU Counter 的 Python 主机端包，包含 CLI、ADB 交互和结果写入。
包入口不公开独立版本号。采集器版本通过设备帧中的 collector_version 提供。

The Python host package contains the CLI, ADB transport, and result writers.
The package exposes no separate version. Device frames report the collector_version.
"""

from __future__ import annotations
