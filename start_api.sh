#!/bin/bash
# Starts the FastAPI backend (api.py) from the project folder this script is in,
# with the project's virtual environment (venv/ next to this script).
PROJECT_DIR="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)"
source "$PROJECT_DIR/venv/bin/activate"
cd "$PROJECT_DIR"
exec uvicorn api:app --host 0.0.0.0 --port 8000
