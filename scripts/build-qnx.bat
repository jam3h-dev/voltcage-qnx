@echo off
REM VoltCage QNX - cross-compile all 4 QNX 8.0 target binaries on Windows.
REM Uses QNX_SDP_ROOT if set; otherwise probes C:\qnx800 or a pre-sourced QNX environment.
setlocal
set "TARGET_ARCH=%ARCH%"
set "NEXT_ARCH="
setlocal enabledelayedexpansion
for %%a in (%*) do (
  set "TOK=%%~a"
  if defined NEXT_ARCH (
    set "TARGET_ARCH=!TOK!"
    set "NEXT_ARCH="
  ) else if "!TOK!"=="ARCH" (
    set "NEXT_ARCH=1"
  ) else if "!TOK:~0,5!"=="ARCH=" (
    set "TARGET_ARCH=!TOK:~5!"
  )
)
if "!TARGET_ARCH!"=="" (
  set "BUILD_DIR=build"
) else if "!TARGET_ARCH!"=="x86_64" (
  set "BUILD_DIR=build"
) else (
  set "BUILD_DIR=build-!TARGET_ARCH!"
)
for /f "delims=" %%b in ("!BUILD_DIR!") do (
  endlocal
  set "BUILD_DIR=%%b"
)
if not defined QNX_SDP_ROOT goto :auto_sdp
if not exist "%QNX_SDP_ROOT%\qnxsdp-env.bat" goto :bad_explicit_sdp
call "%QNX_SDP_ROOT%\qnxsdp-env.bat" >nul
@echo off
if errorlevel 1 exit /b 1
goto :sdp_ready

:bad_explicit_sdp
echo ERROR: qnxsdp-env.bat not found under "%QNX_SDP_ROOT%". Set QNX_SDP_ROOT. 1>&2
exit /b 1

:auto_sdp
if not exist "C:\qnx800\qnxsdp-env.bat" goto :check_pre_sourced
set "QNX_SDP_ROOT=C:\qnx800"
call "%QNX_SDP_ROOT%\qnxsdp-env.bat" >nul
@echo off
if errorlevel 1 exit /b 1
goto :sdp_ready

:check_pre_sourced
if not defined QNX_HOST goto :no_sdp
if not defined QNX_TARGET goto :no_sdp
where qcc >nul 2>&1
if not errorlevel 1 goto :sdp_ready

:no_sdp
echo ERROR: QNX SDP not found. Set QNX_SDP_ROOT or source qnxsdp-env.bat before running build-qnx.bat. 1>&2
exit /b 1

:sdp_ready
echo === qcc -V ===
qcc -V 2>&1
echo === make -C qnx_target ===
pushd "%~dp0..\qnx_target"
make %*
set RC=%ERRORLEVEL%
popd
@echo off
if not "%RC%"=="0" (
  echo BUILD FAILED rc=%RC%
  exit /b %RC%
)
echo === built binaries ===
for %%f in (evse_safety_rm evse_ai_advisor evse_supervisor evse_fault_cli) do (
  if not exist "%~dp0..\qnx_target\%BUILD_DIR%\%%f" (
    echo MISSING %BUILD_DIR%\%%f
    exit /b 1
  )
  echo   qnx_target\%BUILD_DIR%\%%f
)
echo BUILD OK
endlocal
