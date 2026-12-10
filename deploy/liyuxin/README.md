# 部署包：liyuxin 组

`server/` 与 `server/static/` 的部署副本，针对试运行平台的只读运行环境做了两处适配：

| 改动 | 原因 |
| --- | --- |
| `app.py` 数据目录改为 `/data`（`TELEMETRY_DATA_DIR` 可覆盖） | 平台把程序目录挂成只读，SQLite、照片、录音必须写到可持久化目录 |
| `index.html` 的 API 基址改用当前页面路径 | 页面挂在 `/groups/liyuxin/` 子路径，`''` 相对路径会落到站点根 `/api/...` 拿不到数据 |

新增 `server.py` 作为平台入口（平台只接受 app 目录下单个入口文件名）：

```python
from app import app
uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
```

## 访问地址

http://123.58.43.162/groups/liyuxin/

浏览器弹账号密码时用本组 SFTP 账号（`liyuxin`）与管理员发的密码，同一套凭据。

## 依赖

平台不在服务器执行 `pip install`，第三方依赖必须预置在 `app/vendor/`，
且要适配 Linux x86_64 / Python 3.12。本仓库不存 `vendor/`（33 MiB，超出单组 256 MiB 预算的大部分），
本地用下面命令准备后随包上传：

```bash
pip download -r server/requirements.txt -d /tmp/wheels \
  --platform manylinux2014_x86_64 --python-version 312 --only-binary=:all:
# 解包全部 wheel 到 vendor/，再上传
```

## 发布

```bash
sftp liyuxin@123.58.43.162        # 端口 22，只允许 SFTP，不能登录 shell
put -r . /workspace/app/
```

`/workspace/control/deploy.json`：

```json
{"action":"start","runtime":"python","entry":"server.py"}
```

平台约每 20 秒处理一次。更新流程：先把 `action` 改 `stop` 上传并等待停止，
再传代码，最后改回 `start`。确认状态读 `/status/status.json`、`/status/runtime.log`。

## 已替换的旧版本

本次部署覆盖了 2026-12-10 在跑的 week13 版（含提醒、快照、多源上下文模块）。
旧版全部文件备份在仓库 `.scratch/backup-remote-20261210/`（`.scratch/` 已被 `.gitignore` 排除，仅存本机）。
回滚时把备份的 `app.py`、`server.py`、`static/` 传回 `/workspace/app/` 即可；
`/workspace/data/telemetry.db` 未被删除，旧版数据仍在。