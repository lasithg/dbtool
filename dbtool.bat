@echo off
REM Convenience wrapper so you can type `dbtool ...` instead of `python main.py ...`
REM from this folder without installing anything or editing PATH.
REM %~dp0 = the folder this .bat lives in, so main.py is always found.
python "%~dp0main.py" %*
