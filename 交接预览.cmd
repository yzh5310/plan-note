@echo off
chcp 65001 >nul
pushd "%~dp0"
where python >nul 2>&1
if %errorlevel%==0 (
    python preview.py sample
) else (
    py -3 preview.py sample
)
set "preview_exit=%errorlevel%"
popd
if not "%preview_exit%"=="0" pause
exit /b %preview_exit%
