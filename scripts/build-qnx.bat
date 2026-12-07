@echo off
REM VoltCage QNX - cross-compile all 4 QNX 8.0 x86_64 binaries on Windows.
REM Uses QNX_SDP_ROOT if set, otherwise C:\qnx800 (the SDP default install path).
setlocal
if "%QNX_SDP_ROOT%"=="" set "QNX_SDP_ROOT=C:\qnx800"
if not exist "%QNX_SDP_ROOT%\qnxsdp-env.bat" (
  echo ERROR: qnxsdp-env.bat not found under "%QNX_SDP_ROOT%". Set QNX_SDP_ROOT.
  exit /b 1
)
call "%QNX_SDP_ROOT%\qnxsdp-env.bat" >nul
@echo off
if errorlevel 1 exit /b 1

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
  if not exist "%~dp0..\qnx_target\build\%%f" (
    echo MISSING %%f
    exit /b 1
  )
  echo   qnx_target\build\%%f
)
echo BUILD OK
endlocal
