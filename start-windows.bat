@echo off
cd /d "%~dp0"
if /I "%~1"=="--managed" (
    powershell -NoProfile -File "%~dp0scripts\oncall-windows.ps1" start
    exit /b
)
setlocal enabledelayedexpansion
set MONITORING_PROJECT=oncallagent-monitoring
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8

echo ====================================
echo  Start AI OnCall Diagnosis Platform
echo ====================================
echo.

REM Check if uv is installed (optional, fall back to pip if not)
echo [1/9] Checking environment and configuration...
where uv >nul 2>&1
if errorlevel 1 (
    echo [INFO] uv not installed, using traditional pip mode
    echo [TIP] Install uv for faster setup: pip install uv
    set USE_UV=0
) else (
    echo [OK] uv detected, will use it
    set USE_UV=1
)

if not exist .env (
    if exist .env.example (
        copy /Y .env.example .env >nul
        echo [ACTION REQUIRED] Created .env from .env.example.
        echo [ACTION REQUIRED] Edit .env, set DASHSCOPE_API_KEY, then run this script again.
        exit /b 1
    ) else (
        echo [ERROR] .env and .env.example are both missing.
        exit /b 1
    )
)

REM Run the stdlib-only bootstrap without importing app/__init__.py.
if exist .venv\Scripts\python.exe (
    .venv\Scripts\python.exe app\local_env.py --env-file .env --provision-infrastructure
) else (
    python app\local_env.py --env-file .env --provision-infrastructure
)
if errorlevel 1 (
    echo [ERROR] Failed to generate secure local API credentials.
    exit /b 1
)

set DASH_SCOPE_KEY=
set APP_API_KEY=
set APP_AUTH_ENABLED=
set ALERT_WEBHOOK_TOKEN=
set CLS_SECRET_ID=
set CLS_SECRET_KEY=
set CLS_UPLOAD_ENABLED=false
set ALLOW_MOCK_CLS=false
set MCP_CLS_MODE=mock
for /f "usebackq tokens=1,* delims==" %%a in (".env") do (
    if "%%a"=="DASHSCOPE_API_KEY" set DASH_SCOPE_KEY=%%b
    if "%%a"=="API_KEY" set APP_API_KEY=%%b
    if "%%a"=="AUTH_ENABLED" set APP_AUTH_ENABLED=%%b
    if "%%a"=="ALERTMANAGER_WEBHOOK_TOKEN" set ALERT_WEBHOOK_TOKEN=%%b
    if "%%a"=="TENCENTCLOUD_SECRET_ID" set CLS_SECRET_ID=%%b
    if "%%a"=="TENCENTCLOUD_SECRET_KEY" set CLS_SECRET_KEY=%%b
    if "%%a"=="CLS_UPLOAD_ENABLED" set CLS_UPLOAD_ENABLED=%%b
    if "%%a"=="ALLOW_MOCK_CLS" set ALLOW_MOCK_CLS=%%b
    if "%%a"=="MCP_CLS_MODE" set MCP_CLS_MODE=%%b
)
if "!DASH_SCOPE_KEY!"=="" (
    echo [ERROR] DASHSCOPE_API_KEY is empty. Edit .env before starting.
    exit /b 1
)
if "!DASH_SCOPE_KEY!"=="replace-with-your-dashscope-api-key" (
    echo [ERROR] DASHSCOPE_API_KEY still contains the placeholder value. Edit .env before starting.
    exit /b 1
)
if /I not "!APP_AUTH_ENABLED!"=="true" (
    echo [ERROR] AUTH_ENABLED must be true for the full local stack.
    exit /b 1
)
if "!APP_API_KEY!"=="" (
    echo [ERROR] AUTH_ENABLED=true requires a non-empty API_KEY in .env.
    exit /b 1
)
if "!APP_API_KEY!"=="replace-with-random-64-character-api-key" (
    echo [ERROR] Replace the API_KEY placeholder with a strong random value.
    exit /b 1
)
if "!ALERT_WEBHOOK_TOKEN!"=="" (
    echo [ERROR] ALERTMANAGER_WEBHOOK_TOKEN is required in .env.
    exit /b 1
)
if "!ALERT_WEBHOOK_TOKEN!"=="replace-with-random-64-character-token" (
    echo [ERROR] Replace the ALERTMANAGER_WEBHOOK_TOKEN placeholder with a strong random value.
    exit /b 1
)
echo.

REM Ensure correct Python version
echo [2/9] Checking Python version...
if exist .python-version (
    set /p PYTHON_VERSION=<.python-version
    echo [INFO] Current pinned version: !PYTHON_VERSION!

    REM Check if it is 3.10 (incompatible)
    echo !PYTHON_VERSION! | findstr /C:"3.10" >nul
    if not errorlevel 1 (
        echo [WARN] Python 3.10 is incompatible, auto-upgrading to 3.13...
        echo 3.13> .python-version
        echo [OK] Updated to Python 3.13
    )
) else (
    echo [INFO] Creating .python-version file...
    echo 3.13> .python-version
)
echo.

REM Create or sync virtual environment
echo [3/9] Creating/syncing virtual environment...
if exist .venv\Scripts\python.exe (
    echo [INFO] Virtual environment exists, syncing...

    REM If uv is available, use uv sync
    if "%USE_UV%"=="1" (
        call uv sync 2>nul
        if errorlevel 1 (
            echo [WARN] uv sync failed, retrying with pip...
            .venv\Scripts\python.exe -m pip install -e . -q
        ) else (
            echo [OK] Dependencies synced with uv
        )
    ) else (
        echo [INFO] Using pip to update dependencies...
        .venv\Scripts\python.exe -m pip install -e . -q
    )
) else (
    echo [INFO] Creating new virtual environment...

    REM If uv is available, use uv sync
    if "%USE_UV%"=="1" (
        echo [INFO] Trying uv sync to create venv...
        call uv sync 2>nul
        if not errorlevel 1 (
            echo [OK] Venv created with uv
            goto :venv_created
        )
        echo [WARN] uv sync failed, falling back to traditional mode...
    )

    REM Use traditional Python venv
    echo [INFO] Using python -m venv to create...
    python -m venv .venv
    if errorlevel 1 (
        echo [ERROR] Virtual environment creation failed
        echo [TIP] Make sure Python 3.11+ is installed
        pause
        exit /b 1
    )

    REM Install dependencies
    echo [INFO] Installing project dependencies ^(may take a while^)...
    .venv\Scripts\python.exe -m pip install --upgrade pip -q
    .venv\Scripts\python.exe -m pip install -e . -q
    if errorlevel 1 (
        echo [ERROR] Dependency installation failed
        pause
        exit /b 1
    )
    echo [OK] Virtual environment created
)

:venv_created
echo [OK] Virtual environment ready
echo.

REM Set Python command
set PYTHON_CMD=.venv\Scripts\python.exe

REM Resolve the CLS MCP endpoint before Docker workers are created.
REM Host processes use 127.0.0.1; containers use host.docker.internal.
set MCP_CLS_URL=http://127.0.0.1:8003/mcp
set MCP_CLS_DOCKER_URL=http://host.docker.internal:8003/mcp
if /I not "!MCP_CLS_MODE!"=="mock" (
    where npx >nul 2>&1
    if not errorlevel 1 (
        if not "!CLS_SECRET_ID!"=="" (
            if not "!CLS_SECRET_KEY!"=="" (
                set MCP_CLS_MODE=official
                set MCP_CLS_URL=http://127.0.0.1:3000/mcp
                set MCP_CLS_DOCKER_URL=http://host.docker.internal:3000/mcp
            )
        )
    )
)

REM Start Docker Compose (PostgreSQL + RabbitMQ + Milvus + diagnosis workers)
echo [4/9] Starting databases, RabbitMQ and diagnosis workers...
REM Use the same non-root Worker log handoff check as managed startup.
if exist "%PYTHON_CMD%" (
    "%PYTHON_CMD%" -m oncall_ops.compose_start
) else (
    python -m oncall_ops.compose_start
)
if errorlevel 1 (
    echo [ERROR] Docker startup failed, make sure Docker Desktop is running
    pause
    exit /b 1
)
echo [INFO] Waiting for infrastructure and workers to be ready ^(10s^)...
call powershell -NoProfile -Command "Start-Sleep -Seconds 10"
echo [INFO] Infrastructure containers launched; Worker readiness requires separate verification.
echo.

REM Start Prometheus stack
echo [5/9] Starting Prometheus stack...
call docker compose -p !MONITORING_PROJECT! -f monitoring.yml up -d --build
if errorlevel 1 (
    echo [ERROR] Monitoring stack startup failed, make sure Docker Desktop is running
    pause
    exit /b 1
)
echo [INFO] Waiting for Prometheus and Alertmanager to be ready ^(10s^)...
call powershell -NoProfile -Command "Start-Sleep -Seconds 10"
echo [INFO] Monitoring containers launched ^(Prometheus: http://localhost:9090, Alertmanager: http://localhost:9093^)
echo.

REM Start CLS MCP service
echo [6/9] Starting CLS MCP service...
if /I "!MCP_CLS_MODE!"=="official" (
    netstat -ano | findstr /R /C:":3000 .*LISTENING" >nul 2>&1
    if not errorlevel 1 (
        set CLS_HTTP_STATUS=
        for /f %%H in ('curl -s --max-time 5 -o NUL -w "%%{http_code}" -X POST http://127.0.0.1:3000/mcp') do set CLS_HTTP_STATUS=%%H
        if not "!CLS_HTTP_STATUS!"=="401" (
            echo [ERROR] Stop the old unauthenticated CLS service on port 3000 before restarting.
            exit /b 1
        )
        echo [INFO] Authenticated CLS gateway is already running on port 3000
    ) else (
        REM The official server uses private stdio; only the authenticated gateway opens HTTP.
        start "CLS MCP Server" /min %PYTHON_CMD% -m mcp_servers.cls_gateway
        echo [INFO] Waiting for official CLS MCP Server ^(first run downloads package, ~15-20s^)...
        call powershell -NoProfile -Command "Start-Sleep -Seconds 15"
    )
) else (
    if /I not "!ALLOW_MOCK_CLS!"=="true" (
        echo [ERROR] Official CLS MCP prerequisites unavailable and ALLOW_MOCK_CLS is not true.
        echo [ERROR] Configure Tencent CLS credentials or explicitly opt in to mock telemetry.
        pause
        exit /b 1
    )
    echo [WARNING] Explicit ALLOW_MOCK_CLS=true enabled. Starting local mock CLS on port 8003.
    netstat -ano | findstr /R /C:":8003 .*LISTENING" >nul 2>&1
    if not errorlevel 1 (
        echo [INFO] Local CLS mock is already running on port 8003
    ) else (
        start "CLS MCP Server" /min %PYTHON_CMD% mcp_servers/cls_server.py
        call powershell -NoProfile -Command "Start-Sleep -Seconds 2"
    )
)
echo [OK] CLS MCP service started
echo.

REM Start Monitor MCP service
echo [7/9] Starting Monitor MCP service...
netstat -ano | findstr /R /C:":8004 .*LISTENING" >nul 2>&1
if not errorlevel 1 (
    echo [INFO] Monitor MCP service is already running on port 8004
) else (
    start "Monitor MCP Server" /min %PYTHON_CMD% mcp_servers/monitor_server.py
    call powershell -NoProfile -Command "Start-Sleep -Seconds 2"
)
echo [OK] Monitor MCP service started
echo.

REM Start FastAPI service
echo [8/9] Starting FastAPI service...
netstat -ano | findstr /R /C:":9900 .*LISTENING" >nul 2>&1
if not errorlevel 1 (
    echo [INFO] FastAPI service is already running on port 9900
) else (
    start "AI OnCall API" /min %PYTHON_CMD% -m app.server
    echo [INFO] Waiting for service to start ^(15s^)...
    call powershell -NoProfile -Command "Start-Sleep -Seconds 15"
)
echo.

if /I "!CLS_UPLOAD_ENABLED!"=="true" (
    if "%USE_UV%"=="1" (
        call uv sync --project tools/cls-uploader --python 3.11
        if errorlevel 1 (
            echo [WARNING] Isolated CLS upload runtime could not be prepared.
        ) else (
            powershell -NoProfile -ExecutionPolicy Bypass -File scripts\start-cls-uploader.ps1
        )
    ) else (
        echo [WARNING] CLS uploader requires uv to prepare its isolated runtime.
    )
)

REM Check service status and upload documents
echo.
echo [INFO] Checking service status...
call :wait_for_api
if errorlevel 1 (
    echo [ERROR] FastAPI health check failed after bounded retries. Startup is incomplete.
    echo [INFO] Already launched services are left running for diagnosis; inspect logs.
    exit /b 1
) else (
    echo [OK] FastAPI service is running
    echo.

    REM Use API to upload aiops-docs documents into vector database
    echo [9/9] Uploading documents to vector database...
    for %%f in (aiops-docs\*.md) do (
        echo   Uploading: %%~nxf
        call curl -fsS --max-time 60 -X POST http://localhost:9900/api/upload -H "X-API-Key: !APP_API_KEY!" -F "file=@%%f" >nul 2>&1
        if errorlevel 1 (
            echo [ERROR] Document upload failed: %%~nxf
            exit /b 1
        )
    )
    echo [OK] Document upload complete
)

echo.
echo ====================================
echo  Startup completed; FastAPI health check passed.
echo  CLS upload and per-service readiness require separate verification.
echo ====================================
echo Web UI:   http://localhost:9900
echo API docs: disabled by default ^(set EXPOSE_API_DOCS=true only for local debugging^)
echo RabbitMQ: http://localhost:15672 ^(credentials are stored in protected .env^)
echo.
echo View logs:
echo   - FastAPI: logs\app_*.log (Loguru, auto-rotated)
echo   - CLS MCP: type mcp_cls.log
echo   - Monitor: type mcp_monitor.log
echo Stop services: stop-windows.bat
echo ====================================
pause
exit /b 0

:wait_for_api
for /l %%A in (1,1,12) do (
    call curl -fsS --max-time 5 http://localhost:9900/health -H "X-API-Key: !APP_API_KEY!" >nul 2>&1
    if not errorlevel 1 exit /b 0
    REM timeout.exe does not wait when stdin is redirected by automation.
    if %%A LSS 12 call powershell -NoProfile -Command "Start-Sleep -Seconds 5"
)
exit /b 1
