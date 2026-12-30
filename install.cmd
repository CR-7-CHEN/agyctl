@echo off
setlocal
where py >nul 2>nul && (set "PY=py -3") || (set "PY=python")
%PY% -X utf8 "%~dp0scripts\install.py" %*
