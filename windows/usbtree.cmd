@echo off
rem Launcher: lets you type "usbtree -v" on Windows. Needs Python 3.8+.
where py >nul 2>nul
if %errorlevel%==0 (py -3 "%~dp0usbtree.py" %*) else (python "%~dp0usbtree.py" %*)
