<#
.SYNOPSIS
    Install agy-memory plugin dependencies and configure local paths on Windows.
.EXAMPLE
    .\install.ps1
    .\install.ps1 -ModelPath "BAAI/bge-small-zh-v1.5" -Port 18765
#>
param(
    [string]$Python = "python",
    [string]$ModelPath = "BAAI/bge-m3",
    [int]$Port = 18765,
    [switch]$SkipVenv
)

$ErrorActionPreference = "Stop"
$PluginRoot = Split-Path -Parent $MyInvocation.MyCommand.Path

Write-Host "[agy-memory] Plugin directory: $PluginRoot" -ForegroundColor Cyan

if (-not $SkipVenv) {
    $VenvDir = Join-Path $PluginRoot ".venv"
    $VenvPython = Join-Path $VenvDir "Scripts\python.exe"
    if (-not (Test-Path $VenvPython)) {
        Write-Host "[agy-memory] Creating virtual environment at $VenvDir ..."
        & $Python -m venv $VenvDir
        if ($LASTEXITCODE -ne 0) { throw "Failed to create venv with $Python" }
    }
    Write-Host "[agy-memory] Installing Python dependencies (chromadb, sentence-transformers)..."
    & $VenvPython -m pip install --upgrade pip
    & $VenvPython -m pip install -r (Join-Path $PluginRoot "requirements.txt")
    if ($LASTEXITCODE -ne 0) { throw "Failed to install requirements.txt" }
    $TargetPython = $VenvPython
} else {
    $TargetPython = (Get-Command $Python).Source
}

# Update mcp_config.json with absolute interpreter and script paths
$McpBridge = Join-Path $PluginRoot "memory_server\mcp_bridge.py"
$McpConfigPath = Join-Path $PluginRoot "mcp_config.json"
$McpConfig = @{
    mcpServers = @{
        "agy-memory" = @{
            command = $TargetPython
            args    = @($McpBridge)
            env     = @{
                USER_MEMORY_MODEL_PATH = $ModelPath
                USER_MEMORY_PORT       = "$Port"
            }
        }
    }
}
$McpConfig | ConvertTo-Json -Depth 6 | Set-Content -Path $McpConfigPath -Encoding UTF8

# Update hooks.json to use the configured Python interpreter
$HooksPath = Join-Path $PluginRoot "hooks.json"
$HooksConfig = @{
    "agy-memory-scribe" = @{
        enabled = $true
        Stop    = @(
            @{
                type    = "command"
                command = "`"$TargetPython`" `"./scribe/hook_stop.py`""
                timeout = 10
            }
        )
    }
}
$HooksConfig | ConvertTo-Json -Depth 6 | Set-Content -Path $HooksPath -Encoding UTF8

# Sync scribe/config.json daemon port
$ScribeCfgPath = Join-Path $PluginRoot "scribe\config.json"
if (Test-Path $ScribeCfgPath) {
    $ScribeCfg = Get-Content -Path $ScribeCfgPath -Raw -Encoding UTF8 | ConvertFrom-Json
    $ScribeCfg.memory_daemon_url = "http://127.0.0.1:$Port"
    $ScribeCfg | ConvertTo-Json -Depth 6 | Set-Content -Path $ScribeCfgPath -Encoding UTF8
}

Write-Host ""
Write-Host "[agy-memory] Installation complete!" -ForegroundColor Green
Write-Host "  - Interpreter : $TargetPython"
Write-Host "  - Model       : $ModelPath"
Write-Host "  - Daemon Port : $Port"
Write-Host "  - Memories Dir: ~/.gemini/config/agy-memory (or PLUGIN_DATA)"
Write-Host ""
Write-Host "Next steps:"
Write-Host "  1. Ensure this folder is located at %USERPROFILE%\.gemini\config\plugins\agy-memory"
Write-Host "  2. Restart Antigravity (or refresh Plugins) and enable 'agy-memory'."
