"""Gunicorn configuration for a single-customer DataDesk server (Session 17, D-67).

Start:  DATADESK_ENV=production .venv/bin/gunicorn -c deploy/gunicorn.conf.py config.wsgi
The reverse proxy (deploy/Caddyfile) terminates TLS and forwards to 127.0.0.1:8000.
For a local TLS rehearsal without a proxy set DATADESK_TLS_CERT and DATADESK_TLS_KEY.
"""
import multiprocessing
import os

bind = os.environ.get("DATADESK_BIND", "127.0.0.1:8000")
# Small pilot: a few synchronous workers. Each holds at most one database connection.
workers = int(os.environ.get("DATADESK_WORKERS", min(4, multiprocessing.cpu_count() * 2)))
threads = 1
# The assistant can wait up to about 30 s for the hosted model; leave headroom, then recycle.
timeout = int(os.environ.get("DATADESK_WORKER_TIMEOUT", "60"))
graceful_timeout = 30
keepalive = 5
max_requests = 1000
max_requests_jitter = 100
# Upload limits are enforced in Django (6 MiB; imports 5 MiB); refuse oversized headers early.
limit_request_line = 8190
limit_request_fields = 100
limit_request_field_size = 8190
forwarded_allow_ips = os.environ.get("DATADESK_FORWARDED_ALLOW_IPS", "127.0.0.1")
proxy_allow_ips = forwarded_allow_ips
# Access log without query strings (%(U)s is the path only), so search text never reaches logs.
accesslog = "-"
access_log_format = '{"time":"%(t)s","method":"%(m)s","path":"%(U)s","status":%(s)s,"bytes":"%(B)s","duration_us":%(D)s}'
errorlog = "-"
loglevel = os.environ.get("DATADESK_GUNICORN_LOG_LEVEL", "warning")
capture_output = False
if os.environ.get("DATADESK_TLS_CERT"):
    certfile = os.environ["DATADESK_TLS_CERT"]
    keyfile = os.environ["DATADESK_TLS_KEY"]
