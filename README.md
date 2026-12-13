# Train Tracker

A small Flask app that shows live-updating train departures with data from Real Time Trains API, with a
floating "mini player" using by the **Document Picture-in-Picture**
API

![alt text](screenshots/pip.png)

![alt text](screenshots/card.png)

## Features

*   **Flask + Flask-SocketIO backend:** Pushes live updates directly to connected clients in real time.
*   **Calling Points:** Users can click to expand a train card and view full, stop-by-stop calling points with predicted arrival times.
*   **Desktop Notifications:** Includes an option to enable desktop alerts, notifying you the moment a specific train is delayed or cancelled.
*   **Document Picture-in-Picture:** Includes a floating "mini player" that stays on top of other windows (supported in Chrome/Edge 116+).

## Setup

```bash
python -m venv venv
source venv/bin/activate   # Windows: venv\Scripts\activate
pip install -r requirements.txt
```

Copy the example settings file and fill in your own values:

```bash
cp .env.example .env   # Windows: copy .env.example .env
```

`.env` holds your secrets and is gitignored; `.env.example` is the committed
template with dummy values. At minimum you need `RTT_TOKEN`, your API token
from https://api-portal.rtt.io/.

Then start the app:

```bash
python app.py
```

Then open **http://localhost:5000** in **Chrome or Edge 116+** (the
Document Picture-in-Picture API is currently Chromium-only).

`python app.py` runs Flask's development server, which is fine on your own
computer but not on the internet. To host it, see [Deploying](#deploying).

## Deploying

The app is set up to run on [Render](https://render.com) under
[gunicorn](https://gunicorn.org) (`render.yaml`, `wsgi.py`).

1. Push the repository to GitHub.
2. In the Render dashboard choose **New > Blueprint** and pick the
   repository. Render reads `render.yaml` and creates the web service.
3. When asked, paste your `RTT_TOKEN`. `SECRET_KEY` is generated for you.
4. Once the deploy finishes, open the `onrender.com` address it gives you.

Render serves the site over HTTPS and checks `/healthz` to know it's up. On
the free plan the service sleeps after 15 minutes without visitors, so the
first visit after that takes a few seconds to load.

How it runs:

- Gunicorn starts **one worker with many threads**. Keep it to one worker:
  each route's departures and RTT's rate-limit wait are kept in memory, and
  Socket.IO needs a browser's requests to reach the same process.
- Each visitor picks their own route (remembered in their browser). Everyone
  on the same route shares one board, so ten people watching Norwich to
  London cost the same RTT requests as one. Routes nobody has open aren't
  fetched.
- To protect the shared RTT allowance there's a cap on how many different
  routes can be live at once (`MAX_ACTIVE_ROUTES`, default 10), and limits on
  how often one visitor can change route or open calling points.
- With `APP_ENV=production` the app refuses to start without a real
  `SECRET_KEY`.

To try the production server locally (Linux, macOS or WSL; gunicorn doesn't
run on Windows):

```bash
gunicorn --worker-class gthread --workers 1 --threads 100 --bind 127.0.0.1:8000 wsgi:app
```

### Production settings

Set these as environment variables on the host (Render's blueprint sets the
first four):

| Variable | What it does |
|---|---|
| `RTT_TOKEN` | Your RTT API token (required) |
| `APP_ENV` | `production` turns on the start-up checks |
| `SECRET_KEY` | Long random value; required in production |
| `TRUST_PROXY` | `true` when behind an HTTPS proxy such as Render's, so the visitor's real address is used for the limits |
| `MAX_ACTIVE_ROUTES` | How many routes can be live at once (default 10) |
| `CALLING_POINTS_PER_MINUTE` | Calling-points lookups per visitor per minute (default 30) |
| `ROUTE_CHANGES_PER_MINUTE` | Route changes per tab per minute (default 10) |
| `CORS_ALLOWED_ORIGINS` | Other sites allowed to connect to the live feed (default: none) |
| `LOG_LEVEL` | `INFO` by default |

## Using the mini player

1. Click **"⧉ Mini Player"** in the top bar.
2. A small floating window pops out, showing the same live train list,
   styled to match the main page.
3. It stays on top of other windows/tabs while you do other things —
   drag it anywhere on screen.
4. Close it from its own window controls, or click the button again.

If your browser doesn't support the API, you'll see a fallback message
instead, and the full board still works normally on the page.

## Project structure

```
train-tracker/
├── app.py                # Flask + Socket.IO backend, RTT API integration
├── wsgi.py               # Production entry point for gunicorn
├── render.yaml           # Render deployment blueprint
├── .env.example          # Settings template (copy to .env)
├── requirements.txt
├── templates/
│   └── index.html        # Main page markup
├── static/
│   ├── style.css          # Dark theme, shared by main page + PiP window
│   ├── app.js              # Socket.IO client, board rendering, shared state
│   └── pip.js               # Document Picture-in-Picture logic
├── tests/                # python -m pytest
└── README.md
```

## RTT API integration

The app is wired to call the RTT location endpoint at:

```text
https://data.rtt.io/gb-nr/location
```

It sends the bearer token in the `Authorization` header and uses the
`Version` header plus query parameters such as `code` and `timeWindow`.

The backend converts each RTT service entry into the UI payload shape used
by the app:

- `destination`
- `platform`
- `time`
- `status`
- `expected`

If the bearer token is missing or the request fails, the app will not have
any live departures to display, so make sure the environment variables are
set correctly before launching the server.
