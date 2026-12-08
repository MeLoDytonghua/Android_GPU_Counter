"""直接运行脚本时交由包内 CLI 处理，使用其返回值作为进程退出码。

Delegate direct script execution to the package CLI and use its return value as the exit code.
"""

from __future__ import annotations

from android_gpu_counter.cli import main


if __name__ == "__main__":
    raise SystemExit(main())
