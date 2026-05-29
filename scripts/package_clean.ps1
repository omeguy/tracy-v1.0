param(
    [string]$Output = "Tracy_v1.0.clean.zip"
)

$Root = Resolve-Path "$PSScriptRoot\.."
$OutputPath = Join-Path $Root $Output

if (Test-Path $OutputPath) {
    Remove-Item -LiteralPath $OutputPath -Force
}

$excludeDirs = @(
    ".git",
    "venv",
    ".venv",
    "logs",
    "__pycache__"
)

$excludeFiles = @(
    ".env",
    ".env.2",
    "infra\.env"
)

$files = Get-ChildItem -Path $Root -Recurse -File | Where-Object {
    $relative = $_.FullName.Substring($Root.Path.Length + 1)

    foreach ($dir in $excludeDirs) {
        if ($relative -eq $dir -or $relative.StartsWith("$dir\")) {
            return $false
        }
        if ($relative -like "*\$dir\*") {
            return $false
        }
    }

    foreach ($file in $excludeFiles) {
        if ($relative -ieq $file) {
            return $false
        }
    }

    if ($relative -like "*.pyc") {
        return $false
    }

    if ($relative -like "*.log") {
        return $false
    }

    return $true
}

Compress-Archive -Path $files.FullName -DestinationPath $OutputPath -Force

Write-Host "Created clean package: $OutputPath"
