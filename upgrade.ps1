# IPTV 外壳 · 一键升级（双击 升级.bat 运行）
# 下载 GitHub 最新免安装包 → 停掉正在跑的外壳 → 覆盖 IPTV-Shell 目录 → 重新启动。
# 不会覆盖 config.json（线路/端口/播放器），也不会删你自己放在 providers 里的线路文件。
param([string]$LocalZip = '', [switch]$NoPause)
$ErrorActionPreference = 'Stop'
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
if (Test-Path (Join-Path $here 'IPTV-Shell.exe')) {
  $pkg = $here
} elseif (Test-Path (Join-Path $here 'IPTV-Shell\IPTV-Shell.exe')) {
  $pkg = Join-Path $here 'IPTV-Shell'
} else {
  Write-Host "没找到 IPTV-Shell.exe：请把本脚本放在 IPTV-Shell 文件夹里或它的上一级"
  if (-not $NoPause) { Read-Host "按回车退出" }; exit 1
}
$exe = Join-Path $pkg 'IPTV-Shell.exe'

$url = 'https://github.com/kele551/iptv-shell/releases/latest/download/iptv-shell-Windows.zip'
$tmp = Join-Path $env:TEMP ('iptv-upgrade-' + (Get-Date -Format 'yyyyMMddHHmmss'))
New-Item -ItemType Directory -Path $tmp -Force | Out-Null
$zip = Join-Path $tmp 'new.zip'

Write-Host "1/5 下载最新免安装包……"
$urls = @(
  'https://github.com/kele551/iptv-shell/releases/latest/download/iptv-shell-Windows.zip',
  'https://kele551.github.io/iptv-shell/download/iptv-shell-Windows.zip',
  'https://cdn.jsdelivr.net/gh/kele551/iptv-shell@main/docs/download/iptv-shell-Windows.zip'
)
$ok = $false
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
if ($LocalZip -and (Test-Path $LocalZip)) {
  Copy-Item $LocalZip $zip -Force; $ok = $true
} else {
  foreach ($u in $urls) {
    try {
      Write-Host ("    试 " + $u)
      if (Test-Path $zip) { Remove-Item $zip -Force }
      Invoke-WebRequest -Uri $u -OutFile $zip -UseBasicParsing -TimeoutSec 300
      if ((Get-Item $zip).Length -gt 5MB) { $ok = $true; break }
    } catch {
      Write-Host ("    这个源不通：" + $_.Exception.Message)
    }
  }
}
if (-not $ok) { Write-Host "下载失败：三个下载源都不通，检查网络后再试"; if (-not $NoPause) { Read-Host "按回车退出" }; exit 1 }
Write-Host ("    已下载 {0:N1} MB" -f ((Get-Item $zip).Length / 1MB))

Write-Host "2/5 解压……"
Expand-Archive -Path $zip -DestinationPath $tmp -Force
$newPkg = Join-Path $tmp 'IPTV-Shell'
if (-not (Test-Path (Join-Path $newPkg 'IPTV-Shell.exe'))) { Write-Host "压缩包里没找到 IPTV-Shell.exe，升级中止"; if (-not $NoPause) { Read-Host "按回车退出" }; exit 1 }

Write-Host "3/5 停掉正在跑的外壳……"
Get-Process -Name 'IPTV-Shell' -ErrorAction SilentlyContinue | Stop-Process -Force
Start-Sleep -Seconds 2

$bak = Join-Path $pkg ('.升级前-' + (Get-Date -Format 'yyyyMMdd-HHmm'))
New-Item -ItemType Directory -Path $bak -Force | Out-Null
if (Test-Path (Join-Path $pkg 'config.json')) { Copy-Item (Join-Path $pkg 'config.json') $bak -Force }
Write-Host "    旧配置已备份到 $bak"

Write-Host "4/5 覆盖文件（config.json 不动）……"
robocopy $newPkg $pkg /E /NFL /NDL /NJH /NJS /NP /XF 'upgrade.ps1' '升级.bat' | Out-Null
$rc = $LASTEXITCODE
if ($rc -ge 8) {
  Write-Host "复制出错（代码 $rc），旧配置备份在 $bak"
  if (-not $NoPause) { Read-Host "按回车退出" }; exit 1
}

Write-Host "5/5 重新启动……"
Start-Process -FilePath $exe
Start-Sleep -Seconds 4
Write-Host ""
Write-Host "升级完成：页面右下角会显示当前版本号和补丁号。"
Write-Host "如果出问题：把 $bak 里的 config.json 复制回 IPTV-Shell 目录即可恢复原样。"
Write-Host ""
if (-not $NoPause) { Read-Host "按回车关闭本窗口" }