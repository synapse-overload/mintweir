<#
Install the app on this machine, use it, and remove it again.

Run it on a disposable system, such as a virtual machine with a clean checkpoint,
as a user without administrator rights. It uses a made-up key and never contacts
Azure. It needs no Python, and proves that the installer needs none either.

    powershell -ExecutionPolicy Bypass -File test-install.ps1 -Installer MintWeir-setup.exe

-Previous   an older installer, to test the upgrade from it
-Pause      stop while the app runs, until the file in that path exists; meanwhile
            another user of the machine can run the same script with -Stranger
-Stranger   only check that this user can neither read the state directory in that
            path nor take the port
#>
param(
    [string]$Installer,
    [string]$Previous,
    [string]$Pause,
    [string]$Stranger
)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'

$port = 4100
$program = "$env:LOCALAPPDATA\Programs\MintWeir"
$state = "$env:LOCALAPPDATA\mintweir"
$runKey = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
$uninstallKey = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\MintWeir'
$started = Get-Date

function Say($text) { Write-Host ("`n== {0} ({1:n0} s)" -f $text, ((Get-Date) - $started).TotalSeconds) }
function Fail($text) { Write-Host "FAILED: $text"; exit 1 }
function Require($condition, $text) { if (-not $condition) { Fail $text } }

# Run a program; returns its output, and leaves its status in $LASTEXITCODE.
function Run {
    $ErrorActionPreference = 'Continue'
    $command = $args[0]
    # Always a list: PowerShell would pass on a single text letter by letter.
    $arguments = @($args | Select-Object -Skip 1)
    & $command @arguments 2>&1 | ForEach-Object { "$_" }
}
function Must { $output = Run @args; if ($LASTEXITCODE) { Fail "$args`n$($output -join "`n")" }; $output }

# "Start-Process -Wait" would also wait for the app that an upgrade starts.
function Setup($file) {
    $process = Start-Process $file '/S' -PassThru
    $null = $process.Handle
    if (-not $process.WaitForExit(300000)) { Fail "$file does not end" }
    $process.ExitCode
}

function Remove-App {
    Start-Process "$program\uninstall.exe" '/S'
    # The uninstaller continues in a copy of itself.
    for ($i = 0; $i -lt 120 -and (Test-Path $uninstallKey); $i++) { Start-Sleep -Milliseconds 500 }
    Require (-not (Test-Path $uninstallKey)) 'the uninstaller did not finish'
}

# Try to listen on the proxy's port, as a program that wants the clients' keys would.
function Test-PortTaken {
    foreach ($reuse in $false, $true) {
        $thief = [Net.Sockets.Socket]::new('InterNetwork', 'Stream', 'Tcp')
        try {
            if ($reuse) { $thief.SetSocketOption('Socket', 'ReuseAddress', $true) }
            $thief.Bind([Net.IPEndPoint]::new([Net.IPAddress]::Loopback, $port))
            $thief.Listen(1)
            return $false
        } catch [Net.Sockets.SocketException] {
        } finally { $thief.Dispose() }
    }
    $true
}

# The app comes first, then the server that it started. An ordinary user may not
# read command lines.
function Get-AppProcess {
    @(Get-Process pythonw -ErrorAction SilentlyContinue |
        Where-Object { $_.Path -like "$program\*" } | Sort-Object StartTime)
}

function Wait-Ready {
    for ($i = 0; $i -lt 90; $i++) {
        $output = Run mintweir check
        if ($LASTEXITCODE -eq 0) { return }
        Start-Sleep 1
    }
    Fail "the proxy did not become ready: $output`n$(Get-Content "$state\.local\logs\proxy.log" -Tail 30 | Out-String)"
}

function Get-UserPath { (Get-Item HKCU:\Environment).GetValue('Path', '', 'DoNotExpandEnvironmentNames') }

# What a new terminal would have.
function Update-Path {
    $env:Path = [Environment]::ExpandEnvironmentVariables(
        [Environment]::GetEnvironmentVariable('Path', 'Machine') + ';' + (Get-UserPath))
}

if ($Stranger) {
    foreach ($file in '.secrets\proxy.key', '.secrets\foundry.json', '.local\app.token') {
        try { $null = [IO.File]::ReadAllText("$Stranger\$file"); Fail "could read $file" }
        catch [UnauthorizedAccessException] { }
    }
    Require (Test-PortTaken) 'could take the port'
    Write-Host 'Another user can neither read the keys nor take the port.'
    exit 0
}

Require (-not (Test-Path $program) -and -not (Test-Path $state)) 'MintWeir is or was installed here; use a clean machine'
$Installer = (Resolve-Path $Installer).Path
$work = New-Item -ItemType Directory (Join-Path $env:TEMP "mintweir-test-$PID")
$pathBefore = Get-UserPath
Update-Path
$pythonBefore = (Get-Command python -ErrorAction SilentlyContinue).Source

Say 'Install'
$first = if ($Previous) { (Resolve-Path $Previous).Path } else { $Installer }
Require ((Setup $first) -eq 0) 'the installer failed'
Update-Path
Require ((Get-Command mintweir).Source -eq "$program\bin\mintweir.exe") 'mintweir is not on PATH'
Require ((Get-Command python -ErrorAction SilentlyContinue).Source -eq $pythonBefore) 'python is another one now'
Require ((Get-ItemProperty $uninstallKey).DisplayName -eq 'MintWeir') 'Windows does not list the app'
Require (-not (Get-AppProcess)) 'the app runs before setup'
Require (-not (Get-ItemProperty $runKey -ErrorAction SilentlyContinue).MintWeir) 'the app starts at sign-in before setup'
$output = Run mintweir service start
Require ($LASTEXITCODE -eq 1 -and "$output" -match 'mintweir setup') "no hint about setup: $output"

Say 'Set up without questions'
$utc = (Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ss+00:00')
[IO.File]::WriteAllText("$work\key", "made-up-key`n")
[IO.File]::WriteAllText("$work\snapshot.json", @"
{"schema": 3, "endpoint": "https://my-foundry.openai.azure.com/openai/v1",
 "account": "elsewhere", "synced_at": "$utc",
 "deployments": {"astra": {"name": "astra", "state": "Succeeded",
  "model": "gpt-6.2-astra", "format": "OpenAI", "responses": true,
  "limits": {"tpm": 1000}}}}
"@)
$null = Must mintweir setup --endpoint https://my-foundry.openai.azure.com --key-file "$work\key" --snapshot "$work\snapshot.json" --port $port
$null = Must mintweir check
Require ((Get-ItemProperty $runKey).MintWeir -like "`"$program\pythonw.exe`"*") 'the app does not start at sign-in'
$output = Must mintweir service status
Require ("$output" -match 'running' -and "$output" -match $port) "wrong status: $output"

Say 'Clients'
$null = Must mintweir configure --providers-file "$work\providers.json"
$provider = (Get-Content "$work\providers.json" -Raw | ConvertFrom-Json)
Require ($provider.models.id -contains 'astra') 'the model is not configured'
$key = [IO.File]::ReadAllText("$state\.secrets\proxy.key").Trim()
$output = Must cmd.exe /d /c $provider.providers[0].apiKeyCommand
Require ("$output".Trim() -eq $key) 'the command for the key does not print it'
# This route of LiteLLM would send the Azure key to a server of the caller.
try {
    $null = Invoke-WebRequest -UseBasicParsing -Method Post "http://127.0.0.1:$port/cache/settings/test" -Body '{}' -ContentType application/json -Headers @{ Authorization = "Bearer $key" }
    Fail 'an administration route is served'
} catch [Net.WebException] {
    Require ([int]$_.Exception.Response.StatusCode -eq 404) "an administration route answers $_"
}

if ($Pause) {
    Say "Waiting for $Pause"
    while (-not (Test-Path $Pause)) { Start-Sleep 1 }
}

Say 'The port stays with the app'
Require (Test-PortTaken) 'another program could take the port'
$processes = Get-AppProcess
Require ($processes.Count -eq 2) "$($processes.Count) processes run instead of the app and its server"
Stop-Process -Force -Id $processes[1].Id
Require (Test-PortTaken) 'another program could take the port after a crash'
Wait-Ready
$output = Must mintweir service status
Require ("$output" -match 'Restarts:\s+1') "the restart was not counted: $output"

Say 'Upgrade'
$hash = (Get-FileHash "$state\.secrets\proxy.key").Hash
$app = (Get-AppProcess)[0].Id
Require ((Setup $Installer) -eq 0) 'the upgrade failed'
Wait-Ready
Require ((Get-FileHash "$state\.secrets\proxy.key").Hash -eq $hash) 'the local key changed'
Require ((Get-AppProcess)[0].Id -ne $app) 'the old version still runs'
Require (-not (Test-Path "$program.old")) 'the old version was left behind'

Say 'An upgrade that cannot replace the files changes nothing'
$open = [IO.File]::Open("$program\LICENSE", 'Open', 'Read', 'Read')
Require ((Setup $Installer) -ne 0) 'the installer replaced a file that is open'
$open.Dispose()
Require (-not (Test-Path "$program.old")) 'the installed version was moved away'
Wait-Ready

Say 'An upgrade works while a command still runs'
$running = Start-Process "$program\python.exe" '-c "import time; time.sleep(600)"' -PassThru -WindowStyle Hidden
Require ((Setup $Installer) -eq 0) 'a running command prevented the upgrade'
Require (-not $running.HasExited) 'the upgrade ended the command'
Wait-Ready
Stop-Process -Force -Id $running.Id

Say 'Installing again repairs a damaged installation, also while it runs'
Require (Get-AppProcess) 'the app does not run'
Remove-Item -Recurse -Force "$program\Lib\encodings"
Require ((Setup $Installer) -eq 0) 'the installer refused to repair the app'
Wait-Ready

Say 'An app that was stopped stays stopped'
$null = Must mintweir service stop
Require (-not (Get-AppProcess)) 'the app still runs'
Require (-not (Test-PortTaken)) 'the port is still taken'
Require ((Setup $Installer) -eq 0) 'the upgrade failed'
Start-Sleep 3
Require (-not (Get-AppProcess)) 'the upgrade started a stopped app'
Require (-not (Test-Path "$program.old")) 'the old version was left behind for good'

Say 'An interrupted upgrade can be repeated'
Rename-Item $program "$program.old"
$null = New-Item -ItemType Directory $program
Copy-Item "$program.old\python.exe" $program
Require ((Setup $Installer) -eq 0) 'the installer failed after an interruption'
Require (-not (Test-Path "$program.old")) 'the interrupted upgrade left files behind'
$null = Must mintweir service start

Say 'Remove'
Remove-App
Require (-not (Get-AppProcess)) 'the app outlived its program'
Require (-not (Test-Path $program)) 'the program was left behind'
Require (-not (Get-ItemProperty $runKey -ErrorAction SilentlyContinue).MintWeir) 'it still starts at sign-in'
Require ((Get-UserPath) -ceq $pathBefore) 'PATH is not what it was'
Require (Test-Path "$state\.secrets\foundry.json") 'the removal deleted the settings'
$log = Get-Content "$state\.local\logs\proxy.log" -Raw
Require ($log -match "Listening on port $port" -and $log -match 'Application startup complete') 'the log lacks the messages of the app or its server'
Require (-not $log.Contains('made-up-key') -and -not $log.Contains($key)) 'a key is in the log'

Say 'Install again with the old settings, and delete them'
Require ((Setup $Installer) -eq 0) 'the installer failed'
$null = Must mintweir service start
$null = Must mintweir check
Require ((Get-ItemProperty $runKey).MintWeir -like "`"$program\pythonw.exe`"*") 'the app does not start at sign-in any more'
$null = Must mintweir service stop
$null = Must "$program\python.exe" -I -m mintweir.proxy.windows_install delete-state
Require (-not (Test-Path $state)) 'the settings were not deleted'

Say 'Remove a damaged installation while it runs'
$null = Must mintweir setup --endpoint https://my-foundry.openai.azure.com --key-file "$work\key" --snapshot "$work\snapshot.json" --port $port
Remove-Item -Recurse -Force "$program\Lib\encodings"
Remove-App
Require (-not (Get-AppProcess)) 'the damaged app still runs'
Require (-not (Test-Path $program)) 'the damaged program was left behind'
Require (-not (Get-ItemProperty $runKey -ErrorAction SilentlyContinue).MintWeir) 'the damaged app still starts at sign-in'
Remove-Item -Recurse -Force $work

Say 'Everything passed'
