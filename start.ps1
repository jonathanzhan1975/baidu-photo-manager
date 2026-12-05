param(
    [int]$Port = 18765,
    [string]$DataDir = ""
)

$OutputEncoding = [System.Text.Encoding]::UTF8
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$env:PYTHONUTF8 = "1"
$env:PYTHONPATH = "$PSScriptRoot\src"

function Test-PortFree([int]$Candidate) {
    $listener = $null
    try {
        $listener = [System.Net.Sockets.TcpListener]::new([System.Net.IPAddress]::Loopback, $Candidate)
        $listener.Start()
        return $true
    } catch {
        return $false
    } finally {
        if ($null -ne $listener) {
            $listener.Stop()
        }
    }
}

$chosen = $null
for ($p = $Port; $p -le ($Port + 100); $p++) {
    if (Test-PortFree $p) {
        $chosen = $p
        break
    }
}

if ($null -eq $chosen) {
    Write-Error "No free port found in range $Port..$($Port + 100)."
    exit 1
}

if ($chosen -ne $Port) {
    Write-Host "Port $Port is in use; switching to free port $chosen."
}
$targetDataDir = if ($DataDir.Trim()) { $DataDir.Trim() } else { "$PSScriptRoot\data" }
Write-Host "Starting Baidu Photo Manager at http://127.0.0.1:$chosen (data: $targetDataDir) ..."
python -m baidu_photo_manager --host 127.0.0.1 --port $chosen --data-dir "$targetDataDir"
