param(
    [string]$SshAlias = "arteta",
    [int]$RemotePort = 13425,
    [int]$LocalPort = 3425
)

$ErrorActionPreference = "Continue"
$stateDirectory = Join-Path $env:LOCALAPPDATA "ArtetaBot"
New-Item -ItemType Directory -Force -Path $stateDirectory | Out-Null
$logPath = Join-Path $stateDirectory "magpie-tunnel.log"
$sshPath = Join-Path $env:WINDIR "System32\OpenSSH\ssh.exe"

while ($true) {
    Add-Content -LiteralPath $logPath -Value "$(Get-Date -Format o) Connecting Magpie tunnel"
    & $sshPath -N -T -o BatchMode=yes -o ExitOnForwardFailure=yes `
        -o ServerAliveInterval=15 -o ServerAliveCountMax=3 -o ConnectTimeout=10 `
        -R "127.0.0.1:${RemotePort}:127.0.0.1:${LocalPort}" $SshAlias 2>> $logPath
    Add-Content -LiteralPath $logPath -Value "$(Get-Date -Format o) SSH exited: $LASTEXITCODE"
    Start-Sleep -Seconds 10
}
