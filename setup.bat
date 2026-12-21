@cd /d "%~dp0" || exit /b 1
@set "PYTHONPATH=%CD%\src;%PYTHONPATH%"
@if exist ".venv\Scripts\pythonw.exe" (start "" ".venv\Scripts\pythonw.exe" -m citelineage.desktop) else (start "" pythonw.exe -m citelineage.desktop)
