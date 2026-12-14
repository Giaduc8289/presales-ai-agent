$ErrorActionPreference = "Stop"

function New-RandomSecret {
    $bytes = New-Object byte[] 32
    $generator = [Security.Cryptography.RandomNumberGenerator]::Create()
    try {
        $generator.GetBytes($bytes)
    }
    finally {
        $generator.Dispose()
    }
    return [Convert]::ToBase64String($bytes).TrimEnd("=").Replace("+", "-").Replace("/", "_")
}

Push-Location $PSScriptRoot
try {
    if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
        throw "Docker was not found. Install and start Docker Desktop, then rerun this script."
    }

    docker compose version | Out-Null
    if ($LASTEXITCODE -ne 0) {
        throw "Docker Compose is unavailable. Update Docker Desktop and rerun this script."
    }

    $envPath = Join-Path $PSScriptRoot ".env"
    $createdEnv = $false
    if (-not (Test-Path $envPath)) {
        $envContent = Get-Content -Encoding utf8 (Join-Path $PSScriptRoot ".env.example")
        $dbPassword = New-RandomSecret
        $appPassword = New-RandomSecret

        $envContent = $envContent -replace '^POSTGRES_PASSWORD=.*$', "POSTGRES_PASSWORD=$dbPassword"
        $envContent = $envContent -replace '^PRESALES_AUTH_MODE=.*$', "PRESALES_AUTH_MODE=password"
        $envContent = $envContent -replace '^STREAMLIT_APP_PASSWORD=.*$', "STREAMLIT_APP_PASSWORD=$appPassword"
        $envContent | Set-Content -Encoding utf8 $envPath
        $createdEnv = $true
    }

    $envContent = Get-Content -Encoding utf8 $envPath
    $postgresLine = $envContent | Where-Object { $_ -match '^POSTGRES_PASSWORD=(.*)$' } | Select-Object -First 1
    if (-not $postgresLine -or $postgresLine -match '^POSTGRES_PASSWORD=\s*$') {
        $dbPassword = New-RandomSecret
        if ($postgresLine) {
            $envContent = $envContent -replace '^POSTGRES_PASSWORD=.*$', "POSTGRES_PASSWORD=$dbPassword"
        }
        else {
            $envContent += "POSTGRES_PASSWORD=$dbPassword"
        }
        $envContent | Set-Content -Encoding utf8 $envPath
    }

    $envContent = Get-Content -Encoding utf8 $envPath
    $authModeLine = $envContent | Where-Object { $_ -match '^PRESALES_AUTH_MODE=(.*)$' } | Select-Object -First 1
    $appPasswordLine = $envContent | Where-Object { $_ -match '^STREAMLIT_APP_PASSWORD=(.*)$' } | Select-Object -First 1
    $appPassword = $null
    if ($createdEnv) {
        $appPassword = $appPasswordLine -replace '^STREAMLIT_APP_PASSWORD=', ''
    }
    elseif ($authModeLine -match '^PRESALES_AUTH_MODE=password$' -and (-not $appPasswordLine -or $appPasswordLine -match '^STREAMLIT_APP_PASSWORD=\s*$')) {
        $appPassword = New-RandomSecret
        if ($appPasswordLine) {
            $envContent = $envContent -replace '^STREAMLIT_APP_PASSWORD=.*$', "STREAMLIT_APP_PASSWORD=$appPassword"
        }
        else {
            $envContent += "STREAMLIT_APP_PASSWORD=$appPassword"
        }
        $envContent | Set-Content -Encoding utf8 $envPath
    }

    if ($createdEnv) {
        $apiKey = Read-Host "Gemini API key (optional; can be added to .env later)"
        if ($apiKey) {
            $envContent = Get-Content -Encoding utf8 $envPath
            $envContent = $envContent -replace '^GOOGLE_API_KEY=.*$', "GOOGLE_API_KEY=$apiKey"
            $envContent | Set-Content -Encoding utf8 $envPath
        }

        Write-Host "A local .env file was created."
    }
    if ($appPassword) {
        Write-Host "Local sign-in password: $appPassword"
        Write-Host "Keep this password private. It is also stored in .env."
    }

    New-Item -ItemType Directory -Force (Join-Path $PSScriptRoot "storage") | Out-Null
    docker compose up -d --build
    if ($LASTEXITCODE -ne 0) {
        throw "Docker Compose failed. Review the error above and check `docker compose logs`."
    }

    Write-Host "Presales AI Agent is starting at http://localhost:8501"
    Start-Process "http://localhost:8501"
}
finally {
    Pop-Location
}
