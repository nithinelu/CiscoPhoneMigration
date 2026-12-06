@echo off
rem Launch CiscoPhoneMigration (no console window). Uses the real Python, not the Store stub.
cd /d "%~dp0"
set "PYW=%LocalAppData%\Python\bin\pythonw.exe"
if exist "%PYW%" goto run
set "PYW=%LocalAppData%\Python\pythoncore-3.14-64\pythonw.exe"
if exist "%PYW%" goto run
start "" pyw "%~dp0phone_migration_app.py"
exit /b

:run
start "" "%PYW%" "%~dp0phone_migration_app.py"
