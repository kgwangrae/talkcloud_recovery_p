@echo off
setlocal
cd /d "%~dp0"
if exist "%CONDA_EXE%" goto ready
for %%C in (conda.exe) do set "CONDA_EXE=%%~$PATH:C"
if exist "%CONDA_EXE%" goto ready
for %%D in ("%USERPROFILE%\miniforge3" "%USERPROFILE%\miniconda3" "%USERPROFILE%\anaconda3" "%ProgramData%\miniforge3" "%ProgramData%\miniconda3" "%ProgramData%\anaconda3") do if exist "%%~D\Scripts\conda.exe" set "CONDA_EXE=%%~D\Scripts\conda.exe"
if exist "%CONDA_EXE%" goto ready
echo Open a conda Prompt and run this file again.
goto failed
:ready
for /f "usebackq delims=" %%B in (`"%CONDA_EXE%" info --base`) do set "RECOVERY_BASE=%%B"
if not exist "%RECOVERY_BASE%\python.exe" goto failed
"%RECOVERY_BASE%\python.exe" -B launch.py %*
if not errorlevel 1 exit /b 0
:failed
pause
exit /b 1
