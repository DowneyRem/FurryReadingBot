# 本地拉取并推送 data 数据仓库（先 git pull 再 git push，不改当前工作目录）。
# 用法（在仓库根目录）：.\script\push_data.ps1
# 先 git pull --rebase 再 git push；失败不 force，看 git 报错处理后重新运行即可。
#
# 注意：本文件保存为 UTF-8 带 BOM（Windows PowerShell 5.1 才正确显示中文；
# PowerShell 7 同样能读，两种终端都可运行）。

[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding $false
$ErrorActionPreference = 'Stop'

$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$dataDir = Join-Path $scriptDir '..\data'
if (-not (Test-Path -LiteralPath (Join-Path $dataDir '.git'))) {
    Write-Output "data 目录不存在或不是 git 仓库：$dataDir"
    exit 1
}

$branch = "$(git -C $dataDir rev-parse --abbrev-ref HEAD)".Trim()
if ($LASTEXITCODE -ne 0 -or $branch -ne 'data') {
    Write-Output "data 仓库当前分支是 $branch，不是 data，已放弃拉取推送。"
    exit 1
}

$pullScript = Join-Path $scriptDir 'pull_data.ps1'
if (-not (Test-Path -LiteralPath $pullScript)) {
    Write-Output "找不到前置拉取脚本：$pullScript"
    exit 1
}
& $pullScript
if ($LASTEXITCODE -ne 0) {
    Write-Output '先拉取失败，已放弃推送。'
    exit $LASTEXITCODE
}

git -C $dataDir push
if ($LASTEXITCODE -ne 0) {
    Write-Output '推送失败，看上面的 git 报错处理后重新运行本脚本；不要 force。'
    exit $LASTEXITCODE
}
exit 0
