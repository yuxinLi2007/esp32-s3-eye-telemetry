"""平台入口：以 uvicorn 拉起 app:app。

平台只接受 app 目录下的单个入口文件，因此依赖统一放在 app/vendor（随包上传）。
运行期 app 目录只读，数据统一写入平台分配的可持久化目录 /data。
"""

import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "vendor"))
sys.path.insert(0, str(HERE))

os.environ.setdefault("TELEMETRY_DATA_DIR", "/data")

from app import app  # noqa: E402
import uvicorn  # noqa: E402

if __name__ == "__main__":
    uvicorn.run(
        app,
        host="0.0.0.0",
        port=int(os.environ.get("PORT", "8000")),
        log_level="info",
        access_log=False,
    )