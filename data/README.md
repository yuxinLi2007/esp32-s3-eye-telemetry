# 数据快照（只读，不是运行时库）

这里存的是**从真实设备数据里导出的样本**，目的是：另一台电脑
`clone` 下来启动服务后，打开网页就能看到真实曲线与真实行，而不是空表。
程序运行时仍然写 `server/data/telemetry.db`，两者互不影响。

## 为什么不是完整历史？

完整库 `server/data/telemetry.db` 是 **161.6 MiB**、`readings` 1,397,414 行。
GitHub 单文件硬上限 100 MiB（超 50 MiB 即警告），推不上去；就算切片推上去，
仓库体积也会永久膨胀。所以这里只放：

| 文件 | 内容 | 体积 |
| --- | --- | --- |
| `sample/telemetry-sample.db` | 最后 3 小时的真实数据（5,299 批 / 117,783 条） | 13.4 MB |
| `sample/images/` | 对应照片（8 张） | 40 KB |
| `sample/audio/` | 对应录音/合成 | 330 KB |
| `stats/daily-summary.csv` | 全部历史按天聚合（10 天） | 1 KB |

## 怎么用

方式一：直接当作开发库

```powershell
Copy-Item data\sample\telemetry-sample.db server\data\telemetry.db
Copy-Item data\sample\images\* server\data\images\ -Force
Copy-Item data\sample\audio\*  server\data\audio\  -Force
```

方式二：不动原库，用环境变量指向快照

```powershell
$env:TELEMETRY_DB="$PWD\data\sample\telemetry-sample.db"
$env:TELEMETRY_AUDIO_DIR="$PWD\data\sample\audio"
python -m uvicorn app:app --port 8000
```

（`IMAGE_DIR` 目前不支持 env 覆盖，方式二下相册会空着，不影响曲线与明细表。）

## 完整历史怎么拿

```powershell
python -c "import sqlite3; s=sqlite3.connect(r'server/data/telemetry.db'); d=sqlite3.connect(r'telemetry-full.db'); s.backup(d); d.close()"
```

然后把 `telemetry-full.db` 压成 zip 放到 GitHub Release（Release 附件不占仓库体积，也不进 git 历史）。

## 一句话

仓库里的数据是**快照**，不是活的。要两台电脑看到**同一份持续更新的**数据，
仍然必须连同一个在运行的服务端（见 `docs/vps-deploy.md`）。
