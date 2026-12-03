[CmdletBinding()]
param([switch]$Remove)
$ErrorActionPreference = 'Stop'
$startup = [Environment]::GetFolderPath('Startup')
$linkPath = Join-Path $startup 'BTC15 Review Desk.lnk'
$python = Join-Path $PSScriptRoot '.venv\Scripts\pythonw.exe'
$arguments = '-m btc15.desktop_recovery --startup'
$shell = New-Object -ComObject WScript.Shell
$link = $shell.CreateShortcut($linkPath)
if ((Test-Path -LiteralPath $linkPath) -and ($link.TargetPath -ne $python -or $link.Arguments -ne $arguments)) {
    throw 'A different startup shortcut already uses this name.'
}
if ($Remove) {
    if (Test-Path -LiteralPath $linkPath) { Remove-Item -LiteralPath $linkPath }
    return
}
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) { throw 'Missing project Python runtime.' }
$link.TargetPath = $python
$link.Arguments = $arguments
$link.WorkingDirectory = $PSScriptRoot
$link.Description = 'Start BTC15 research collection at sign-in'
$link.Save()
Write-Output $linkPath
