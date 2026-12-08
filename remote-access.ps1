param([switch]$Private)
$ErrorActionPreference = 'Stop'
foreach ($threadSetting in @('OMP_NUM_THREADS','OPENBLAS_NUM_THREADS','MKL_NUM_THREADS','POLARS_MAX_THREADS')) {
    if (-not [Environment]::GetEnvironmentVariable($threadSetting)) { [Environment]::SetEnvironmentVariable($threadSetting, '2', 'Process') }
}
$tailscalePath = Join-Path $env:ProgramFiles 'Tailscale\tailscale.exe'
if (-not (Test-Path -LiteralPath $tailscalePath)) {
    throw 'Install Tailscale first: winget install --id Tailscale.Tailscale --exact --source winget'
}
$statusText = & $tailscalePath status --json
if ($LASTEXITCODE -ne 0) { throw 'Open Tailscale and sign in to the free Personal plan, then run this script again.' }
$status = $statusText | ConvertFrom-Json
if ($status.BackendState -ne 'Running' -or -not $status.Self.DNSName) {
    throw 'Open Tailscale and sign in, then run this script again.'
}
$origin = 'https://' + $status.Self.DNSName.TrimEnd('.')
# Funnel publishes a whole HTTPS listener, including any existing path routes.
# Refuse to accidentally publish another private Serve app on that listener.
$existingText = & $tailscalePath serve status --json
if ($LASTEXITCODE -ne 0) { throw 'Could not inspect existing Tailscale routes. Nothing has been published.' }
$existing = $existingText | ConvertFrom-Json
foreach ($webEntry in $existing.Web.PSObject.Properties) {
    if ($webEntry.Name -ne ($status.Self.DNSName.TrimEnd('.') + ':443')) {
        throw 'Existing Tailscale web routes need review before publishing this workspace. They have not been changed.'
    }
    foreach ($route in $webEntry.Value.Handlers.PSObject.Properties) {
        if ($route.Name -ne '/' -or -not $route.Value.Proxy -or $route.Value.Proxy.TrimEnd('/') -ne 'http://127.0.0.1:8787') {
            throw 'Another Tailscale Serve route exists. Publishing this listener could expose it; no routes have been changed.'
        }
    }
}
foreach ($tcpEntry in $existing.TCP.PSObject.Properties) {
    if ($tcpEntry.Name -ne '443' -or -not $tcpEntry.Value.HTTPS -or $tcpEntry.Value.TCPForward) {
        throw 'Existing Tailscale TCP routes need review before publishing. They have not been changed.'
    }
}
$statePath = if ($env:BTC_DESK_STATE) { $env:BTC_DESK_STATE } else { Join-Path $PSScriptRoot 'data\unified' }
if (-not [System.IO.Path]::IsPathRooted($statePath)) { $statePath = Join-Path $PSScriptRoot $statePath }
$statePath = [System.IO.Path]::GetFullPath($statePath)
$authPath = Join-Path $statePath 'admin-auth.json'
if (-not (Test-Path -LiteralPath $authPath)) { throw 'Launch the workspace once to create its protected admin account before enabling remote access.' }
$loginPath = Join-Path $statePath 'admin-login.txt'
if (-not (Test-Path -LiteralPath $loginPath)) { throw 'The local admin-login.txt is needed to restart the workspace. Restore it from your saved credentials before running setup.' }
# Refuse to expose an older server that still serves private data without login.
try {
    $null = Invoke-WebRequest 'http://127.0.0.1:8787/api/bootstrap' -UseBasicParsing -TimeoutSec 5
    throw 'The running server permits anonymous access. Restart it with the login update before proceeding.'
} catch {
    if (-not $_.Exception.Response -or [int]$_.Exception.Response.StatusCode -ne 401) { throw }
}
Push-Location -LiteralPath $PSScriptRoot
try {
    $bootstrap = if (Get-Command py -ErrorAction SilentlyContinue) { 'py' } else { 'python' }
    $pythonPath = & $bootstrap -c 'from launch import python_command; print(python_command())'
    if ($LASTEXITCODE -ne 0 -or -not $pythonPath -or -not (Test-Path -LiteralPath $pythonPath)) {
        throw 'Python with the app dependencies was not found. Run setup.bat first.'
    }
} finally { Pop-Location }
# Authenticate locally; never put the password in an argument, URL, or transcript.
$passwordLine = Get-Content -LiteralPath $loginPath | Where-Object { $_.StartsWith('Password: ') }
if (-not $passwordLine -or $passwordLine -notmatch '^Password: [0-9a-f]{64}$') { throw 'admin-login.txt does not contain the generated hexadecimal password.' }
$loginBody = @{username='admin';password=$passwordLine.Substring(10)} | ConvertTo-Json
$null = Invoke-RestMethod 'http://127.0.0.1:8787/api/login' -Method Post -ContentType 'application/json' -Body $loginBody -SessionVariable deskSession -TimeoutSec 15
$loginBody = $null
$passwordLine = $null
$deskBootstrap = Invoke-RestMethod 'http://127.0.0.1:8787/api/bootstrap' -WebSession $deskSession -TimeoutSec 10
if ($deskBootstrap.demo) { throw 'Remote setup only publishes the live workspace on port 8787.' }
@{origin=$origin} | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $statePath 'remote-access.json') -Encoding UTF8
Write-Host "Configured exact public origin: $origin"
$null = Invoke-RestMethod 'http://127.0.0.1:8787/api/shutdown' -Method Post -ContentType 'application/json' -Body '{}' -Headers @{'X-Desk-Token'=$deskBootstrap.token} -WebSession $deskSession -TimeoutSec 10
$stopped = $false
for ($attempt=0; $attempt -lt 30; $attempt++) {
    Start-Sleep -Milliseconds 500
    try { $null = Invoke-RestMethod 'http://127.0.0.1:8787/api/health' -TimeoutSec 1 }
    catch { $stopped=$true; break }
}
if (-not $stopped) { throw 'The workspace is still stopping. No public proxy has been enabled. Try again when it has stopped.' }
$launchArguments = @('-m','btcdesk','--no-browser','--state-dir',('"'+$statePath+'"'),'--source-root',('"'+$deskBootstrap.source+'"'))
$null = Start-Process -FilePath $pythonPath -ArgumentList $launchArguments -WorkingDirectory $PSScriptRoot -WindowStyle Hidden -RedirectStandardOutput (Join-Path $statePath 'server.stdout.log') -RedirectStandardError (Join-Path $statePath 'server.stderr.log') -PassThru
$ready = $false
for ($attempt=0; $attempt -lt 30; $attempt++) {
    Start-Sleep -Milliseconds 500
    try {
        $null = Invoke-WebRequest 'http://127.0.0.1:8787/api/bootstrap' -Headers @{Host=$status.Self.DNSName.TrimEnd('.')} -UseBasicParsing -TimeoutSec 1
        throw 'The restarted server unexpectedly permits anonymous access.'
    } catch {
        if ($_.Exception.Response -and [int]$_.Exception.Response.StatusCode -eq 401) { $ready=$true; break }
        if ($_.Exception.Response -or $_.Exception.Message -eq 'The restarted server unexpectedly permits anonymous access.') { throw }
    }
}
if (-not $ready) { throw 'The protected workspace did not restart. Check data/unified/server.stderr.log. No public proxy has been enabled.' }
# Publish exactly this authenticated HTTP service; never a directory or collector.
if ($Private) {
    & $tailscalePath serve --bg http://127.0.0.1:8787
} else {
    & $tailscalePath funnel --bg http://127.0.0.1:8787
}
if ($LASTEXITCODE -ne 0) { throw 'Tailscale setup needs completion. Follow its sign-in or HTTPS/Funnel approval link, then rerun this script.' }
Write-Host "Open $origin and sign in as admin. Keep this PC awake and connected."
