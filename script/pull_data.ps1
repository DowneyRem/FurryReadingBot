# 本地拉取 data 数据仓库（不改当前工作目录，不用 cd data / cd ..）。
# 用法（在仓库任意目录）：.\script\pull_data.ps1
# 只做 git pull --rebase origin data：把服务器提交的最新 *.json（以及远端 tags.toml）
# 拉下来；不提交、不推送、不切换分支。
# 注意：本文件保存为 UTF-8 带 BOM（Windows PowerShell 5.1 才正确显示中文）。

[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding $false
$ErrorActionPreference = 'Stop'

$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$dataDir = Join-Path $scriptDir '..\data'
if (-not (Test-Path -LiteralPath (Join-Path $dataDir '.git'))) {
    Write-Output "data 目录不存在或不是 git 仓库：$dataDir"
    exit 1
}
$dataDir = (Resolve-Path -LiteralPath $dataDir).Path

$branch = git -C $dataDir rev-parse --abbrev-ref HEAD
if ($LASTEXITCODE -ne 0 -or "$branch".Trim() -ne 'data') {
    Write-Output "data 仓库当前分支是 $branch，不是 data，已放弃拉取。"
    exit 1
}

$dirty = git -C $dataDir status --porcelain --untracked-files=no
if ($LASTEXITCODE -ne 0) {
    Write-Output '读取 data 仓库状态失败。'
    exit 1
}
if ($dirty) {
    Write-Output 'data 仓库有未提交的修改，请先处理（改 tags.toml 就先把提交做完）再拉取：'
    git -C $dataDir status --short --untracked-files=no
    exit 1
}

$headBefore = "$(git -C $dataDir rev-parse --short HEAD)".Trim()
$remoteBefore = ''
try {
    $tmp = git -C $dataDir rev-parse --short origin/data 2>$null
    if ($LASTEXITCODE -eq 0) { $remoteBefore = "$tmp".Trim() }
} catch { $remoteBefore = '' }

git -C $dataDir pull --rebase origin data
if ($LASTEXITCODE -ne 0) {
    # 冲突时别把半截 rebase 留在仓库里
    if ((Test-Path -LiteralPath (Join-Path $dataDir '.git\rebase-merge')) -or
        (Test-Path -LiteralPath (Join-Path $dataDir '.git\rebase-apply'))) {
        try { git -C $dataDir rebase --abort 2>$null } catch { }
    }
    Write-Output '拉取失败，data 仓库保持原状。'
    exit 1
}

$headAfter = "$(git -C $dataDir rev-parse --short HEAD)".Trim()
if ($headBefore -eq $headAfter) {
    Write-Output "data 已是最新（$headAfter）。"
    exit 0
}

Write-Output "data 已更新：$headBefore -> $headAfter"
try {
    $remoteAfter = "$(git -C $dataDir rev-parse --short origin/data)".Trim()
    if ($remoteBefore -and $remoteAfter -and $remoteBefore -ne $remoteAfter) {
        Write-Output '远端新增提交：'
        git -C $dataDir --no-pager log --oneline "$remoteBefore..$remoteAfter"
    }
} catch { }
