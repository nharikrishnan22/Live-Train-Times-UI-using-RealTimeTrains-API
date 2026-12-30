# Train Tracker

![Live departures from London Kings Cross](screenshots/board.png)

A live departures and arrivals board for UK trains. Users can see which train gets there soonest. The boards only show direct trains; the Journey tab tracks a trip with up to three changes. Tap the bell on a train to get desktop alerts when it's delayed or changes platform, or when a faster train turns up. Open the
mini player to keep your trains floating above your other windows.

![The mini player floating above other windows](screenshots/pip.png)

![A train card with its stops expanded](screenshots/card.png)

## Technologies

*   Python 3.13
*   Flask 3.0.3 and Flask-SocketIO 5.3.6 on the backend
*   Vanilla JavaScript with the Socket.IO 4.7.5 client
*   Chrome or Edge 116+ for the mini player, which uses the Document
    Picture-in-Picture API

## Features

*   **Live Updates:** The board updates on its own as new data comes in, pushed to the browser over Socket.IO.
*   **Arrivals:** Switch to *Arrivals* to see trains due at a station, from anywhere or from one station you pick.
*   **Journeys:** Switch to *Journey* to track one train by its time, today or tomorrow, or add up to three changes. Say where you change and the least time you need (5 minutes unless you change it). It picks the trains, warns you when a delay makes the change short, and suggests the next train if you'd miss it. The next train can leave from a different station, such as arriving at London Paddington and leaving from London Kings Cross. One bell covers the whole journey.
*   **Recent Searches:** Click into *From* to go back to one of your last three journeys or last three stations, or into *Arriving at* for your last three arrivals stations.
*   **All Departures:** Leave *To* blank to see every departure from a station, wherever they're going.
*   **Stops:** Click to expand a train card and see every stop with predicted arrival times.
*   **Sort Order:** Order the board by *Leaving first* (the default) or *Arriving first* (when a *To* station is set).
*   **Operator Filter:** When more than one Train Operating Company (TOC) operates on the route, pick which operators' trains to show.
*   **Desktop Notifications:** Watch a train to get desktop alerts when it is 5 or more minutes late, cancelled or back on time, when its platform is confirmed or changed, when it is at the platform, and when a faster train to your destination comes along.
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
template with dummy values. You need a `RTT_TOKEN`, your API token
from https://api-portal.rtt.io/.

Then start the app:

```bash
python app.py
```

Then open **http://localhost:5000** in **Chrome or Edge 116+** (the
Document Picture-in-Picture API is currently Chromium-only).

To run the tests:

```bash
python -m unittest discover -s tests
```

## Project structure

```
train-tracker/
├── app.py                # Flask + Socket.IO backend, RTT API integration
├── journeys.py           # Picks trains for a journey and checks its changes
├── wsgi.py               
├── render.yaml           
├── .env.example          # Settings template (copy to .env)
├── requirements.txt
├── templates/
│   └── index.html        # Main page markup
├── static/
│   ├── style.css         # Styles, shared by main page + PiP window
│   ├── app.js            # Socket.IO client, board rendering, shared state
│   ├── journey.js        # Journey tab
│   ├── pip.js            # Document Picture-in-Picture logic
│   └── operators/        # Operator logos, one SVG per operator code
├── screenshots/          
├── tests/                # python -m unittest discover -s tests
└── README.md
```

## RTT API integration

`RTT_TOKEN` is not sent to the data endpoints directly. The app first
exchanges it for a short-lived access token:

```text
GET https://data.rtt.io/api/get_access_token
```

and sends that access token as a bearer token in the `Authorization` header
of every other request. A new one is fetched a minute before the
`validUntil` time RTT gives with it, or straight away if RTT rejects it
early. It calls:

| Endpoint | Used for |
| --- | --- |
| `GET /gb-nr/location` | The departures or arrivals board, and the trains to pick from for a journey, with query parameters such as `code` and `timeWindow` |
| `GET /rtt/service` | All of a train's stops, looked up by its `uniqueIdentity`. A journey uses it to follow each of its trains |
| `GET /data/stops` | The station list behind the From and To boxes |

The backend converts each RTT service entry into the payload the board
uses. The main fields are:

- `destination`, `time` (scheduled departure), `expected`, `status`
- `arriving`, true on an arrivals board, where `time` is the scheduled arrival
  and `destination` is where the train has come from
- `platform`, `platformEstimated` (whether the platform is still only planned), `atPlatform`
- `operatorCode`, `operatorName`
- `uniqueIdentity`, the key used to fetch a train's stops
- `arrival`, `arrivalScheduled`, `journeyMinutes`, `stopsBetween`, when the
  train's arrival at your To station is known

If `RTT_TOKEN` is missing or the requests fail, the app will not have any
live trains to display, so make sure the environment variables are set
correctly before launching the server.

## Credits

Train data is provided by [Realtime Trains](https://www.realtimetrains.co.uk/)
through the [Realtime Trains API](https://api-portal.rtt.io/). This project is
not affiliated with or endorsed by Realtime Trains.
