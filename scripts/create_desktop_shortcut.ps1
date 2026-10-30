[CmdletBinding()]
param()

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

$root = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$desktop = [Environment]::GetFolderPath("Desktop")
if (-not $desktop) {
    throw "无法定位当前用户的桌面目录。"
}

$target = Join-Path $root "start_researchflow.bat"
if (-not (Test-Path $target)) {
    throw "未找到启动脚本：$target"
}

$shortcutPath = Join-Path $desktop "ResearchFlow AI.lnk"
$shell = New-Object -ComObject WScript.Shell
$shortcut = $shell.CreateShortcut($shortcutPath)
$shortcut.TargetPath = $target
$shortcut.WorkingDirectory = $root
$shortcut.Description = "一键启动 ResearchFlow AI（自动启动 API 与 Worker）"
$shortcut.WindowStyle = 1
$shortcut.Save()

Write-Host "桌面快捷方式已创建：$shortcutPath" -ForegroundColor Green
Write-Host "启动脚本：$target"
