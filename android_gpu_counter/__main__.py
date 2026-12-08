"""python -m android_gpu_counter 与直接运行脚本共用 cli.main 和退出码。

Running python -m android_gpu_counter uses the same cli.main and exit codes as the script.
"""

from __future__ import annotations

from .cli import main


if __name__ == "__main__":
    raise SystemExit(main())
