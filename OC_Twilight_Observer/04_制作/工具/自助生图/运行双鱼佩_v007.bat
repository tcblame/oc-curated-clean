@echo off
setlocal
chcp 65001 >nul

set "TOOL_DIR=%~dp0"
rem This v007 JSON uses the legacy wrapper contract.  Do not select a runner
rem by wildcard: the directory also contains the AI-PAI client.
set "RUNNER_FILE=%TOOL_DIR%自助生图.py"
set "TASK_FILE="
set "ENV_FILE="
set "IMAGEGEN_PYTHON=C:\Users\Administrator\AppData\Local\Programs\Python\Python313\python.exe"

for %%F in ("%TOOL_DIR%*_v007.json") do if exist "%%~fF" if not defined TASK_FILE set "TASK_FILE=%%~fF"
for %%F in ("%TOOL_DIR%*.env") do if exist "%%~fF" if not defined ENV_FILE set "ENV_FILE=%%~fF"

if not exist "%RUNNER_FILE%" (
  echo ERROR: Python runner was not found in the tool directory.
  set "EXIT_CODE=2"
  goto :finish
)
if not defined TASK_FILE (
  echo ERROR: The v007 task JSON was not found in the tool directory.
  set "EXIT_CODE=2"
  goto :finish
)
if not defined ENV_FILE (
  echo ERROR: The local .env file was not found in the tool directory.
  set "EXIT_CODE=2"
  goto :finish
)
if not exist "%IMAGEGEN_PYTHON%" (
  echo ERROR: The fixed ImageGen Python was not found.
  set "EXIT_CODE=2"
  goto :finish
)

set "RUN_MODE=--execute"
if /I "%~1"=="dry-run" set "RUN_MODE=--dry-run"

"%IMAGEGEN_PYTHON%" "%RUNNER_FILE%" --task "%TASK_FILE%" --env "%ENV_FILE%" %RUN_MODE%
set "EXIT_CODE=%ERRORLEVEL%"

:finish
echo.
if "%EXIT_CODE%"=="0" (
  echo Task finished successfully.
) else (
  echo Task failed. Exit code: %EXIT_CODE%
)
echo Send the final console result to Codex for image review.
if /I not "%NO_PAUSE%"=="1" pause
exit /b %EXIT_CODE%
