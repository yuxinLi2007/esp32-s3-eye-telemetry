# 审计验收电池：每个验收脚本用独立临时库 + 独立端口 + 真实 HTTP 跑一遍。
# 用法: powershell -ExecutionPolicy Bypass -File scripts/audit_accept_battery.ps1
$ErrorActionPreference = "Continue"
$root = Split-Path -Parent $PSScriptRoot
Set-Location "$root\server"
$py = "$root\server\.venv\Scripts\python.exe"
$node = "C:\Users\user\.dsh\dsh-runtimes\dsh-primary-runtime\dependencies\node\bin\node.exe"
$log = "$root\.artifacts_accept.log"
$tmp = "$root\.audit-tmp"
New-Item -ItemType Directory -Force -Path $tmp | Out-Null

function Start-Srv([int]$port, [string]$db) {
  $env:TELEMETRY_DB = $db
  $p = Start-Process -FilePath $py -ArgumentList @("-m","uvicorn","app:app","--host","127.0.0.1","--port","$port","--log-level","warning") -WorkingDirectory (Get-Location) -PassThru -WindowStyle Hidden -RedirectStandardOutput "$tmp\srv_$port.out" -RedirectStandardError "$tmp\srv_$port.err"
  for ($i=0; $i -lt 30; $i++) {
    try { $r = Invoke-WebRequest -UseBasicParsing -Uri "http://127.0.0.1:$port/health" -TimeoutSec 2; if ($r.StatusCode -eq 200) { return $p } } catch {}
    Start-Sleep -Milliseconds 500
  }
  return $p
}

function Run-One([string]$name, [scriptblock]$body) {
  Write-Output "===== $name =====" | Tee-Object -FilePath $log -Append
  try { & $body 2>&1 | Tee-Object -FilePath $log -Append | Select-Object -Last 12 } catch { Write-Output "EXC: $_" | Tee-Object -FilePath $log -Append }
  Write-Output "exit=$LASTEXITCODE" | Tee-Object -FilePath $log -Append
}

function Stop-Srv($p) { if ($p -and -not $p.HasExited) { Stop-Process -Id $p.Id -Force -ErrorAction SilentlyContinue; Start-Sleep -Milliseconds 400 } }

# ---- ui_check（种子库） ----
$db_ui = "$tmp\ui.db"
& $py tools/seed_ui.py --db $db_ui | Out-Null
$srv = Start-Srv 8010 $db_ui
Run-One "ui_check.mjs(8010 种子库)" { & $node tools/ui_check.mjs --origin http://127.0.0.1:8010 2>&1 }
Stop-Srv $srv

# ---- demo_week7..12（每个独立临时库） ----
$demos = @(@("week7",8001,"demo_week7.py"), @("week8",8002,"demo_week8.py"), @("week9",8003,"demo_week9.py"), @("week10",8004,"demo_week10.py"), @("week11",8005,"demo_week11.py"), @("week12",8006,"demo_week12.py"))
foreach ($d in $demos) {
  $dbx = "$tmp\$($d[0]).db"; if (Test-Path $dbx) { Remove-Item $dbx -Force }
  $srv = Start-Srv $d[1] $dbx
  Run-One "demo_$($d[0])(port $($d[1]))" { & $py tools/$($d[2]) --origin http://127.0.0.1:$($d[1]) 2>&1 }
  Stop-Srv $srv
}

# ---- command_sim（端到端 162 断言，含 30 秒级慢场景） ----
$db_sim = "$tmp\sim.db"; if (Test-Path $db_sim) { Remove-Item $db_sim -Force }
$srv = Start-Srv 8011 $db_sim
Run-One "command_sim.py(8011)" { & $py tools/command_sim.py --url http://127.0.0.1:8011 2>&1 }
Stop-Srv $srv

# ---- fault_inject（隔离库注入 4 种缺陷） ----
$db_fi = "$tmp\fi.db"; if (Test-Path $db_fi) { Remove-Item $db_fi -Force }
$srv = Start-Srv 8012 $db_fi
Run-One "fault_inject.py(8012)" { & $py tools/fault_inject.py --url http://127.0.0.1:8012 2>&1 }
Stop-Srv $srv

# ---- ui_voice_check（语音链路界面回归） ----
$db_vc = "$tmp\vc.db"; if (Test-Path $db_vc) { Remove-Item $db_vc -Force }
$srv = Start-Srv 8013 $db_vc
Run-One "ui_voice_check.mjs(8013)" { & $node tools/ui_voice_check.mjs --origin http://127.0.0.1:8013 2>&1 }
Stop-Srv $srv

Remove-Item Env:TELEMETRY_DB -ErrorAction SilentlyContinue
Write-Output "BATTERY DONE" | Tee-Object -FilePath $log -Append