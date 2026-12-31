"""Gunicorn settings for the Flask application."""

import os


bind = os.environ.get("GUNICORN_BIND", "0.0.0.0:8000")
workers = max(1, int(os.environ.get("WEB_CONCURRENCY", "2")))
worker_class = "gthread"
threads = max(2, int(os.environ.get("GUNICORN_THREADS", "4")))
timeout = 30
graceful_timeout = 30
keepalive = 5
max_requests = 1000
max_requests_jitter = 100
