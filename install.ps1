# Windows PowerShell 5.1 / PowerShell 7. A new install only, never an update.
[CmdletBinding()]
param([switch]$Web)

$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false
Push-Location -LiteralPath $PSScriptRoot
try {
    if (-not (Test-Path -LiteralPath 'docker-compose.yml' -PathType Leaf) -or
            -not (Test-Path -LiteralPath 'scripts/setup_env.py' -PathType Leaf)) {
        throw 'Запусти установщик из полной копии проекта.'
    }
    # Enumerate names so even broken symlinks block setup without reading their targets.
    $existing = @('.env', 'mailagent.db', 'mailagent.db-wal', 'mailagent.db-shm', 'mail-storage')
    foreach ($entry in [IO.Directory]::EnumerateFileSystemEntries($PSScriptRoot)) {
        if ([IO.Path]::GetFileName($entry) -in $existing) {
            throw 'В этой папке уже есть настройки или данные. Для новой установки нужна чистая копия проекта.'
        }
    }
    foreach ($name in @(
        'APP_ENV_FILE', 'APP_SETUP_KEY', 'COMPOSE_FILE', 'COMPOSE_PROJECT_NAME', 'COMPOSE_ENV_FILES',
        'APP_PORT', 'APP_AUTH_USERNAME', 'APP_AUTH_PASSWORD', 'APP_TOTP_SECRET', 'APP_TOTP_REQUIRED',
        'APP_ALLOWED_HOSTS', 'POSTGRES_DB', 'POSTGRES_USER', 'POSTGRES_PASSWORD', 'DOCKER_HOST', 'DOCKER_CONTEXT'
    )) {
        if (Test-Path -LiteralPath "Env:$name") {
            throw "В окружении задана переменная $name. Открой чистый терминал без настроек другой установки."
        }
    }
    if ($PSScriptRoot.Contains(',') -or $PSScriptRoot.Contains('"')) {
        throw 'Для подключения папки к Docker нужен путь без запятых и двойных кавычек.'
    }
    if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
        throw 'Установи Docker Desktop с Docker Compose и запусти его в режиме Linux-контейнеров.'
    }
    $endpoint = docker context inspect --format '{{.Endpoints.docker.Host}}'
    if ($LASTEXITCODE -ne 0 -or $endpoint -isnot [string] -or $endpoint -notmatch '^(npipe:////\./pipe/[^/]+|unix:///[^/].*)$') {
        throw 'Выбери локальный контекст Docker Desktop.'
    }
    docker compose version | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'Для установки требуется Docker Compose v2.' }
    docker info | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'Запусти Docker Desktop и дождись готовности.' }

    $wizardOptions = @()
    if ($Web) { $wizardOptions += '--web' }
    docker run --rm -it --network none --read-only --log-driver none --cap-drop ALL --security-opt no-new-privileges `
        --mount "type=bind,source=$PSScriptRoot,target=/setup" python:3.11-slim `
        python -I -B /setup/scripts/setup_env.py --docker-install @wizardOptions
    if ($LASTEXITCODE -eq 2) { exit 2 }
    if ($LASTEXITCODE -ne 0) { throw 'Мастер завершился с ошибкой. Панель не запускалась.' }

    # Never evaluate or print the file. Only accept the wizard's project and port.
    $config = Get-Item -LiteralPath '.env' -Force
    if ($config -isnot [IO.FileInfo] -or ($config.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        throw 'Ожидался обычный файл .env.'
    }
    $project = $null
    $port = $null
    $reader = [IO.File]::OpenText($config.FullName)
    try {
        if ($reader.ReadLine() -cne '# Created by scripts/setup_env.py. Private file. Do not commit or share.') {
            throw 'Не удалось подтвердить, что файл .env создан мастером.'
        }
        while ($null -ne ($line = $reader.ReadLine())) {
            if ($line -cmatch '^COMPOSE_PROJECT_NAME=') {
                if ($project -or $line -cnotmatch '^COMPOSE_PROJECT_NAME=(mail-[a-f0-9]{16})$') {
                    throw 'Некорректное имя проекта Docker.'
                }
                $project = $Matches[1]
            }
            if ($line -cmatch '^APP_PORT=') {
                if ($port -or $line -cnotmatch '^APP_PORT=([1-9][0-9]{0,4})$') {
                    throw 'Некорректный порт панели.'
                }
                $port = [int]$Matches[1]
            }
        }
    } finally {
        $reader.Dispose()
    }
    if (-not $project -or -not $port -or $port -gt 65535) {
        throw 'Проверь имя проекта Docker и порт панели в созданном файле .env.'
    }

    docker compose --env-file .env -f docker-compose.yml -p $project up -d --build --wait
    if ($LASTEXITCODE -ne 0) {
        throw "Запуск не завершён. Файл .env сохранён. Проверь, свободен ли порт $port. Для повтора из папки проекта выполни docker compose --env-file .env -f docker-compose.yml -p $project up -d --build --wait"
    }
    Write-Output "Панель готова. Открой http://127.0.0.1:$port/ на этой машине."
} finally {
    Pop-Location
}
