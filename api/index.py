"""Vercel serverless entrypoint.

Vercel's Python runtime serves a BaseHTTPRequestHandler subclass named
``handler``. Our stdlib Handler already speaks that protocol; all state
lives in module globals (per warm instance). For fully persistent state
run `python run.py` (Docker/long-running host) instead.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.server import Handler as handler  # noqa: E402,F401
