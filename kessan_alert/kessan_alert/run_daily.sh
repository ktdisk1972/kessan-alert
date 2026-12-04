#!/bin/sh
# Mac / Linux の cron から毎日19時に実行する用
cd "$(dirname "$0")"
python3 kessan_alert.py daily >> data/run.log 2>&1
