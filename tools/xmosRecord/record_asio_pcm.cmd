@echo off
python -X utf8 "%~dp0record_asio_pcm.py" %*
exit /b %ERRORLEVEL%
