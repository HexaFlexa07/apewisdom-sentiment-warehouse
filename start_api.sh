#!/bin/bash
source /home/erik/projekt/venv/bin/activate
cd /home/erik/projekt
exec uvicorn api:app --host 0.0.0.0 --port 8000
