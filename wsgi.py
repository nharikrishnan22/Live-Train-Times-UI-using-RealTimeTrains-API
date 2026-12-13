"""Production entry point: gunicorn loads `app` from here.

    gunicorn --worker-class gthread --workers 1 --threads 100 wsgi:app

Keep it to one worker: each route's departures and the RTT rate-limit
state live in this process's memory, and Socket.IO needs every request
from a browser to reach the same process.
"""

from app import app, start_background_thread

start_background_thread()
