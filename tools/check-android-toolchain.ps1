
$ErrorActionPreference = "Continue"

Write-Host "`n=== HR One Android Toolchain Check ===" -ForegroundColor Cyan

function Check-Command {
    param(
        [string]$Name,
        [string[]]$Arguments = @("--version")
    )

    $command = Get-Command $Name -ErrorAction SilentlyContinue

    if ($command) {
        Write-Host "[FOUND] $Name : $($command.Source)" -ForegroundColor Green
        try {
            & $command.Source @Arguments 2>&1 |
                Select-Object -First 3
        }
        catch {
            Write-Host "Version check failed."
        }
    }
    else {
        Write-Host "[MISSING] $Name" -ForegroundColor Yellow
    }
}

Check-Command "java" @("-version")
Check-Command "adb" @("version")
Check-Command "sdkmanager" @("--version")
Check-Command "node" @("--version")
Check-Command "npm" @("--version")

$studioPaths = @(
    "$env:ProgramFiles\Android\Android Studio\bin\studio64.exe",
    "$env:LOCALAPPDATA\Programs\Android Studio\bin\studio64.exe"
)

$studio = $studioPaths |
    Where-Object { Test-Path $_ } |
    Select-Object -First 1

if ($studio) {
    Write-Host "[FOUND] Android Studio: $studio" -ForegroundColor Green
}
else {
    Write-Host "[MISSING] Android Studio" -ForegroundColor Yellow
}

Write-Host "`nANDROID_HOME: $env:ANDROID_HOME"
Write-Host "ANDROID_SDK_ROOT: $env:ANDROID_SDK_ROOT"

Write-Host "`n=== Check Complete ===" -ForegroundColor Cyan
