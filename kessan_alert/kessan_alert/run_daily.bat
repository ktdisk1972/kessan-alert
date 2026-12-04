@echo off
rem Windowsのタスクスケジューラから毎日19時に実行する用
cd /d %~dp0
python kessan_alert.py daily >> data\run.log 2>&1
