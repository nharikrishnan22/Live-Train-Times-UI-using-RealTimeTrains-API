"""Production entry point: gunicorn loads `app` from here.

    gunicorn --worker-class gthread --workers 1 --threads 100 wsgi:app

Keep it to one worker: each route's departures and the RTT rate-limit
state live in this process's memory, and Socket.IO needs every request
from a browser to reach the same process.

Render adds `--preload` through its default GUNICORN_CMD_ARGS, so this file
is imported in gunicorn's master process, which then forks the worker. The
refresh loop started below doesn't survive that fork; the worker starts its
own as soon as a browser connects or Render's health check calls /healthz
(see start_background_thread in app.py).
"""

from app import app, start_background_thread

start_background_thread()
