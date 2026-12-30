// app.js - live board rendering + shared state used by pip.js

const boardRows = document.getElementById("board-rows");
const rowTemplate = document.getElementById("train-row-template");

const TRAIN_ICON_SVG = `
  <svg viewBox="0 0 24 24" fill="none" xmlns="http://www.w3.org/2000/svg">
    <rect x="5" y="3" width="14" height="13" rx="4" stroke="currentColor" stroke-width="1.6"/>
    <circle cx="8.5" cy="13" r="1.1" fill="currentColor"/>
    <circle cx="15.5" cy="13" r="1.1" fill="currentColor"/>
    <path d="M8 20l-2 2M16 20l2 2" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"/>
    <path d="M5 8h14" stroke="currentColor" stroke-width="1.6"/>
  </svg>
`;

const BUS_ICON_SVG = `
  <svg viewBox="0 0 24 24" xmlns="http://www.w3.org/2000/svg">
    <path fill="currentColor" fill-rule="nonzero" d="M18.86 3.505a.75.75 0 0 1 .64.742V6H21a.75.75 0 0 1 .75.75v1.5a.75.75 0 1 1-1.5 0V7.5h-.75v9.25c0 .74-.285 1.413-.75 1.909v1.592a.75.75 0 1 1-1.5 0l.001-.785c-.14.023-.283.035-.43.035H7.179c-.146 0-.289-.012-.428-.035v.785a.75.75 0 1 1-1.5 0v-1.591a2.783 2.783 0 0 1-.75-1.91V7.5h-.75v.75a.75.75 0 1 1-1.5 0v-1.5A.75.75 0 0 1 3 6h1.5V4.247a.75.75 0 0 1 .64-.742c4.55-.673 9.17-.673 13.72 0zm-.861 9.994h-12L6 16.749C6 17.447 6.534 18 7.178 18h9.644c.644 0 1.178-.554 1.178-1.25l-.001-3.251zM8.25 14.906a.844.844 0 1 1 0 1.688.844.844 0 0 1 0-1.688zm7.5 0a.844.844 0 1 1 0 1.688.844.844 0 0 1 0-1.688zM6 4.9V6.75l-.001.014v5.235h12l.001-7.1a45.31 45.31 0 0 0-12 0zm8.25 1.1a.75.75 0 0 1 0 1.5h-4.5a.75.75 0 1 1 0-1.5h4.5z"/>
  </svg>
`;

function iconSvgFor(train) {
  return (train && train.mode === "BUS") ? BUS_ICON_SVG : TRAIN_ICON_SVG;
}

// Renders an operator logo into the given container, falling back to a
// text badge with the operator's name (e.g. "Lumo") if no logo file exists
// at /static/operators/<code>.svg for that operator - or its code (e.g. "LD")
// with showName off, or if RTT sent no name. Built via DOM APIs rather than
// innerHTML strings since operatorName comes from the live feed and
// shouldn't be trusted as markup.
function renderOperatorBadge(container, train, { showName = true } = {}) {
  container.innerHTML = "";
  if (!train || !train.operatorCode) return;

  const code = train.operatorCode;
  const label = train.operatorName || code;

  const img = document.createElement("img");
  img.className = "operator-logo";
  img.src = `/static/operators/${encodeURIComponent(code)}.svg`;
  img.alt = label;
  img.title = label;
  img.onerror = () => {
    const badge = document.createElement("span");
    const asName = showName && label !== code;
    badge.className = asName ? "operator-badge operator-name" : "operator-badge";
    badge.textContent = asName ? label : code;
    badge.title = label;
    container.replaceChildren(badge);
  };
  container.appendChild(img);
}

// Shared, global state so pip.js (loaded separately, and running inside the
// floating PiP window) can read the latest trains without a second socket.
window.TrainTracker = {
  trains: [],
  lastError: null,
  // Set (to {from, to} codes) from the moment a new route is picked until
  // its departures arrive; the board shows skeleton cards meanwhile.
  pendingRoute: null,
  // The route the departures on screen belong to.
  dataRoute: null,
  // True until this tab has a route: a first visit starts with blank
  // stations and asks where they're travelling instead of showing a board.
  noRoute: false,
  // The currently-confirmed route, keyed by station description since that's
  // what calling points are labelled with. Used to trim the calling-points
  // panel down to the user's actual journey (see renderCallingPointsList).
  currentRoute: { from: null, to: null, fromDescription: null, toDescription: null },
  listeners: [],
  onUpdate(fn) {
    this.listeners.push(fn);
  },
  setTrains(trains) {
    this.trains = trains;
    this.listeners.forEach((fn) => fn(trains));
  },
};

// A train's server-provided "id" tracks its row/position in the feed, not
// the physical service - as earlier trains depart and drop off the board,
// later trains shift up and can end up wearing a different id. Notifications,
// open calling points and the bell need to stick to the actual train, so we
// key off RTT's uniqueIdentity (e.g. "gb-nr:G77089:2026-12-12"): one run of
// one service on one day. Unlike time + destination, it also tells apart two
// services leaving at the same time for the same place (replacement buses).
// On an arrivals board the same train is about its arrival instead, so it's
// watched and opened separately from its departure.
function trainKey(t) {
  return t.arriving ? `${t.uniqueIdentity}|arrival` : t.uniqueIdentity;
}

// "14:18 to Leeds", or "14:18 from Leeds" on an arrivals board.
function trainLabel(t) {
  return `${t.time} ${t.arriving ? "from" : "to"} ${t.destination}`;
}

function statusClass(status) {
  if (status === "Delayed") return "status-delayed";
  if (status === "Arrived") return "status-arrived";
  if (status === "Timetabled") return "status-timetabled";
  if (status === "Cancelled") return "status-cancelled";
  return "status-on-time";
}

// Shows a bell button as on (watched) or off.
function applyWatchState(btn, isWatched) {
  btn.classList.toggle("active", isWatched);
  btn.setAttribute("aria-pressed", isWatched ? "true" : "false");
  btn.title = isWatched
    ? "Notifications on for this train — tap to turn off"
    : "Notify me if this train is delayed or cancelled";
}

// Renders the departure cards into any container element (main page or PiP window)
const SKELETON_DEST_WIDTHS = ["62%", "78%", "48%"];

// Grey placeholder cards, shaped like real ones, shown while a new route's
// departures load - so the old route's trains never sit under its name.
function renderSkeletonCards(container) {
  const status = document.createElement("p");
  status.className = "visually-hidden";
  status.setAttribute("role", "status");
  status.textContent = "Loading trains…";
  container.appendChild(status);

  SKELETON_DEST_WIDTHS.forEach((width) => {
    const card = document.createElement("div");
    card.className = "card skeleton-card";
    card.setAttribute("aria-hidden", "true");
    card.innerHTML = `
      <span class="skeleton skeleton-icon"></span>
      <span class="skeleton-main">
        <span class="skeleton skeleton-time"></span>
        <span class="skeleton skeleton-dest"></span>
        <span class="skeleton skeleton-plat"></span>
      </span>
      <span class="skeleton skeleton-pill"></span>
    `;
    card.querySelector(".skeleton-dest").style.width = width;
    container.appendChild(card);
  });
}

function sameRoute(a, b) {
  return Boolean(a && b) && a.from === b.from && a.to === b.to
    && Boolean(a.arrivals) === Boolean(b.arrivals);
}

function refreshViews() {
  renderBoard();
  if (window.__pipRender) window.__pipRender();
}

// Shown before a route has been picked.
function renderNoRoute(container, isPip) {
  const wrap = document.createElement("div");
  wrap.className = isPip ? "no-route no-route-pip" : "no-route";
  wrap.innerHTML = `
    <div class="no-route-icon" aria-hidden="true">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
        <rect x="5" y="3" width="14" height="13" rx="3"></rect><path d="M5 10h14M9 20l-2 2M15 20l2 2"></path>
      </svg>
    </div>
    <p class="no-route-title"></p>
  `;
  wrap.querySelector(".no-route-title").textContent =
    arrivalsMode ? "Which station's arrivals?" : "Where are you travelling?";
  container.appendChild(wrap);
}

function renderTrains(trains, container, isPip = false, errorMessage = null) {
  container.innerHTML = "";
  container.setAttribute("aria-busy", window.TrainTracker.pendingRoute ? "true" : "false");

  if (window.TrainTracker.pendingRoute) {
    renderSkeletonCards(container);
    return;
  }

  if (window.TrainTracker.noRoute) {
    renderNoRoute(container, isPip);
    return;
  }

  if (!trains || trains.length === 0) {
    const empty = document.createElement("p");
    empty.className = isPip ? "pip-empty" : "loading";
    empty.textContent = errorMessage
      || ((window.TrainTracker.dataRoute || {}).arrivals ? "No upcoming arrivals." : "No upcoming departures.");
    container.appendChild(empty);
    return;
  }

  // Applied here so the main board and the PiP window always match.
  const shown = sortTrains(filterByOperator(trains));
  if (shown.length === 0) {
    const empty = document.createElement("p");
    empty.className = isPip ? "pip-empty" : "loading";
    empty.textContent = "No trains from the selected operators.";
    container.appendChild(empty);
    return;
  }

  shown.forEach((t) => {
    let card;
    if (isPip) {
      card = document.createElement("div");
      card.className = "card";
      card.innerHTML = `
        <div class="card-icon">${iconSvgFor(t)}</div>
        <div class="card-main">
          <div class="card-time"></div>
          <div class="card-dest"></div>
          <div class="card-plat"></div>
        </div>
        <div class="card-status">
          <span class="card-operator"></span>
          <span class="status-pill"></span>
        </div>
      `;
    } else {
      card = rowTemplate.content.firstElementChild.cloneNode(true);
      card.querySelector(".card-icon").innerHTML = iconSvgFor(t);
    }

    card.dataset.id = trainKey(t);
    if (!isPip) {
      card.dataset.uniqueIdentity = t.uniqueIdentity || "";
    }
    card.querySelector(".card-time").textContent = t.time;
    const destEl = card.querySelector(".card-dest");
    destEl.textContent = t.destination;
    if (t.arriving) {
      const from = document.createElement("span");
      from.className = "card-from";
      from.textContent = "from ";
      destEl.prepend(from);
    }
    const platEl = card.querySelector(".card-plat");
    platEl.textContent = t.platformEstimated
      ? `Est. ${t.platform}`
      : t.platform;
    // RTT reports the train standing at the boarding station's platform:
    // "Platform 4 · At platform", in the same style as the platform number.
    if (t.atPlatform) {
      platEl.append(" · At platform");
    } else if (t.heldAt) {
      // Standing at an earlier stop past the time it was due to leave there.
      platEl.append(` · Held at ${t.heldAt}`);
    }
    renderOperatorBadge(card.querySelector(".card-operator"), t);

    const pill = card.querySelector(".status-pill");
    pill.textContent = t.expected;
    pill.className = `status-pill ${statusClass(t.status)}`;

    const notifyBtn = card.querySelector(".notify-toggle");
    if (notifyBtn) {
      applyWatchState(notifyBtn, NotifySettings.watchedIds.has(trainKey(t)));
    }

    container.appendChild(card);

    // The board re-renders from scratch every update (new socket push, or
    // a manual route change), which would otherwise silently collapse any
    // calling-points panel the user had open. Re-fetch (cache-first) so it
    // stays open and reflects the freshest calling points.
    if (!isPip && expandedCallingPoints.has(trainKey(t))) {
      openCallingPoints(card, trainKey(t));
    }
  });
}

function renderBoard() {
  renderTrains(window.TrainTracker.trains, boardRows, false, window.TrainTracker.lastError);
}

let feedErrorFrame = null;

function retryMessage(secondsLeft) {
  if (secondsLeft <= 0) return "Too many requests, retrying now…";
  const unit = secondsLeft === 1 ? "second" : "seconds";
  return `Too many requests, retrying in ${secondsLeft} ${unit}…`;
}

// retryAfter / retryTotal come from the server while RTT has us rate limited
// (HTTP 429): the seconds left and the whole Retry-After wait. Both are
// relative, so the countdown doesn't depend on this computer's clock.
function updateFeedErrorBanner(message, retryAfter = null, retryTotal = null) {
  const el = document.getElementById("feed-error");
  if (!el) return;
  cancelAnimationFrame(feedErrorFrame);
  feedErrorFrame = null;

  if (!message) {
    el.classList.add("hidden");
    el.replaceChildren();
    return;
  }
  el.classList.remove("hidden");

  const text = document.createElement("span");
  text.className = "feed-error-text";
  if (retryAfter == null) {
    el.classList.remove("rate-limited");
    text.textContent = message;
    el.replaceChildren(text);
    return;
  }

  el.classList.add("rate-limited");
  const totalMs = Math.max(retryTotal || 0, retryAfter, 0.1) * 1000;
  const deadline = performance.now() + retryAfter * 1000;
  // A tint behind the text and a thin bar underneath both shrink right to
  // left over the whole wait.
  const drains = ["feed-error-fill", "feed-error-bar"].map((cls) => {
    const layer = document.createElement("span");
    layer.className = `feed-error-drain ${cls}`;
    layer.setAttribute("aria-hidden", "true");
    return layer;
  });
  // Screen readers hear the message once; the per-second countdown is
  // visual only, or it would be read out every second.
  const spoken = document.createElement("span");
  spoken.className = "visually-hidden";
  spoken.textContent = retryMessage(Math.ceil(retryAfter));
  text.setAttribute("aria-hidden", "true");
  el.replaceChildren(...drains, text, spoken);

  // Redrawn from the deadline on every frame rather than left to a CSS
  // animation, so the bar slides continuously and is always in the right
  // place - after the banner is rebuilt by another update, or when a
  // background tab comes back - instead of stalling and jumping.
  let shownSeconds = null;
  const frame = (now = performance.now()) => {
    const msLeft = Math.max(0, deadline - now);
    const scale = `scaleX(${msLeft / totalMs})`;
    drains.forEach((layer) => {
      layer.style.transform = scale;
    });
    const secondsLeft = Math.ceil(msLeft / 1000);
    if (secondsLeft !== shownSeconds) {
      shownSeconds = secondsLeft;
      text.textContent = retryMessage(secondsLeft);
    }
    feedErrorFrame = msLeft > 0 ? requestAnimationFrame(frame) : null;
  };
  frame();
}

// --- Calling points (per-train stop-by-stop detail) ---
const callingPointTemplate = document.getElementById("calling-point-template");
const callingPointGroupTemplate = document.getElementById("calling-point-group-template");

// Cache fetched calling points per service so re-opening a card (or a
// board refresh while it's expanded) can reuse a recent response.
const callingPointsCache = new Map();
const CALLING_POINTS_CACHE_MS = 30_000;
// Which trains (by trainKey) currently have their calling points panel
// open, so that state survives the board re-rendering on every update.
const expandedCallingPoints = new Set();
// Which collapsed "N stops" groups the user has opened (see groupStateKey),
// so they stay open across board re-renders instead of snapping shut on the
// next live update.
const expandedGroups = new Set();
// In-flight calling-points requests per service, so overlapping re-renders
// share one fetch rather than each firing their own.
const callingPointsInFlight = new Map();

// Per route too: the server marks where the journey starts and ends from
// the route's from/to stations, so another route's copy would be wrong.
function callingPointsCacheKey(uniqueIdentity) {
  const route = window.TrainTracker.currentRoute || {};
  return `${uniqueIdentity}|${route.from || ""}>${route.to || ""}${route.arrivals ? "|arrival" : ""}`;
}

// Returns cached points if they're still fresh - or, with allowStale, any
// cached points at all, so an open panel can keep showing the last known
// stops while a refresh is fetched rather than blanking to "Loading…".
function cachedCallingPoints(uniqueIdentity, { allowStale = false } = {}) {
  const cached = callingPointsCache.get(callingPointsCacheKey(uniqueIdentity));
  if (!cached) return null;
  if (allowStale || Date.now() - cached.fetchedAt < CALLING_POINTS_CACHE_MS) {
    return cached.points;
  }
  return null;
}

// Identifies a collapsed group across re-renders. Keyed by the group's first
// stop rather than its full range, so an "already departed" group stays open
// as it grows while the train moves along.
function groupStateKey(trainKeyStr, kind, groupPoints) {
  const first = groupPoints[0];
  return `${trainKeyStr}::${kind}::${first ? first.station : ""}`;
}

// Appends a collapsed "+N stops" toggle row. `forceCollapse` is used for the
// leading/trailing trim groups (stops before the user's boarding station or
// after their alighting station) so they stay hidden even when there's only
// a single stop in them - unlike the internal "already departed" groups,
// which show a lone stop plainly rather than making the user tap to reveal
// just one row. Returns the DOM node that was appended (used to measure the
// progress line - see applyProgressLineColor).
//
// Expanding a group inserts its stops as direct siblings right after the
// toggle, in the *same* top-level list, rather than in a nested sub-list -
// so they land on the same connecting line as every other stop instead of
// floating off to the right in their own indented rail.
function appendCollapsedGroup(listEl, groupPoints, { forceCollapse = false, suffix = "", onToggle, stateKey } = {}) {
  if (!groupPoints.length) return null;

  if (!forceCollapse && groupPoints.length === 1) {
    const li = buildCallingPointLi(groupPoints[0]);
    listEl.appendChild(li);
    return li;
  }

  const groupLi = callingPointGroupTemplate.content.firstElementChild.cloneNode(true);

  // Determine if the group contains any delayed or cancelled stops to color the dot
  const hasCancelled = groupPoints.some((p) => p.status === "cancelled");
  const hasDelayed = groupPoints.some((p) => p.status === "delayed" || callingPointOnTimeColor(p) === "var(--red)");

  if (hasCancelled) {
    groupLi.classList.add("cancelled");
  } else if (hasDelayed) {
    groupLi.classList.add("delayed");
  } else {
    groupLi.classList.add("on-time");
  }

  const toggle = groupLi.querySelector(".calling-point-group-toggle");
  const count = groupPoints.length;
  groupLi.classList.add(groupPoints.every((p) => p.status === "departed") ? "departed" : "future");
  const stopWord = count === 1 ? "stop" : "stops";
  const closedText = `⋯ ${count} ${stopWord}${suffix}`;
  toggle.textContent = closedText;
  groupLi._points = groupPoints; 
  listEl.appendChild(groupLi);

  let expandedRows = [];
  const setOpen = (open) => {
    if (open === expandedRows.length > 0) return;
    if (open) {
      let anchor = groupLi;
      groupPoints.forEach((gp) => {
        const li = buildCallingPointLi(gp);
        anchor.after(li);
        anchor = li;
        expandedRows.push(li);
      });
      groupLi.classList.add("is-open");
      toggle.textContent = `▲ Hide ${count} ${stopWord}${suffix}`;
    } else {
      expandedRows.forEach((li) => li.remove());
      expandedRows = [];
      groupLi.classList.remove("is-open");
      toggle.textContent = closedText;
    }
  };

  toggle.addEventListener("click", () => {
    const willOpen = expandedRows.length === 0;
    setOpen(willOpen);
    if (stateKey) {
      if (willOpen) expandedGroups.add(stateKey);
      else expandedGroups.delete(stateKey);
    }
    // Recalculate progress line dynamically when expanding/collapsing
    if (onToggle) onToggle();
  });

  // Restore a group the user had opened before this re-render. The caller
  // draws the progress line after all segments are appended, so no onToggle.
  if (stateKey && expandedGroups.has(stateKey)) setOpen(true);

  return groupLi;
}

// Splits the flat calling-point list into the row-by-row segments that get
// rendered: a leading group for anything before the user's boarding station,
// a trailing group for anything after their alighting station, and - within
// that visible window - the classic "already departed intermediate stops
// collapse behind +N stops" grouping.
function buildCallingPointSegments(points, startIdx, endIdx) {
  const lastIndex = points.length - 1;
  const segments = [];

  if (startIdx > 0) {
    segments.push({ kind: "edge", points: points.slice(0, startIdx) });
  }

  let i = startIdx;
  while (i <= endIdx) {
    const point = points[i];
    const isEdge = i === startIdx || i === endIdx;
    const collapsible = !isEdge && !point.isCurrent && !point.isTerminated && (
      point.status === "departed" || 
      point.status === "passed" || 
      point.status === "arrived" ||
      (point.expected && point.expected.toLowerCase().includes("departed"))
    );

    if (!collapsible) {
      segments.push({ kind: "single", points: [point] });
      i += 1;
      continue;
    }

    const groupStart = i;
    while (
      i <= endIdx &&
      i !== endIdx &&
      !points[i].isCurrent &&
      !points[i].isTerminated &&
      ["departed", "passed", "arrived"].includes(points[i].status)
    ) {
      i += 1;
    }
    segments.push({ kind: "internal", points: points.slice(groupStart, i) });
  }

  if (endIdx < lastIndex) {
    segments.push({ kind: "edge", points: points.slice(endIdx + 1) });
  }

  return segments;
}

// Works out whether the train was/is on time as of the user's boarding
// station, using the same schedule-vs-expected clock time comparison used
// for the top-level delay notifications.
// A bus with no live data (see timetableOnly in app.py): its stops are
// drawn plainly, in the same near-black as the times, with no line colour,
// since nothing says whether it's on time.
const TIMETABLE_ONLY_COLOR = "#333530";
const PLAIN_TRACK_COLOR = "#9e9e9e";

function callingPointOnTimeColor(point) {
  if (!point) return "var(--border)";
  if (point.timetableOnly) return TIMETABLE_ONLY_COLOR;
  if (point.status === "cancelled") return "var(--red)";
  // Still standing past its departure time: this stop and every one ahead
  // read "Delayed", station names included.
  if (point.heldDelayed) return "var(--red)";
  const scheduled = timeToMinutes(point.time);
  const expected = timeToMinutes(extractClockTime(point.expected));
  if (scheduled == null || expected == null) return "var(--mint)";
  let diff = expected - scheduled;
  if (diff < -12 * 60) diff += 24 * 60;
  if (diff > 12 * 60) diff -= 24 * 60;
  return diff > 0 ? "var(--red)" : "var(--mint)";
}

function buildCallingPointLi(point) {
  const li = callingPointTemplate.content.firstElementChild.cloneNode(true);
  const classes = ["calling-point", point.status];
  if (point.isOrigin) classes.push("origin");
  if (point.isDestination) classes.push("destination");
  if (point.isCurrent) classes.push("current");
  if (point.isTerminated) classes.push("terminated");
  li.className = classes.join(" ");
  li.style.setProperty("--calling-point-color", callingPointOnTimeColor(point));
  li.querySelector(".calling-point-time").textContent = point.time || "—";
  li.querySelector(".calling-point-station").textContent = point.station;
  const note = li.querySelector(".calling-point-note");
  note.textContent = point.isTerminated ? "Arrived · Ends here" : "";
  note.classList.toggle("hidden", !point.isTerminated);
  const due = li.querySelector(".calling-point-due");
  const hasChangedTime = Boolean(point.liveTime && point.liveTime !== point.time);
  const heldDelayed = Boolean(point.heldDelayed) && point.status !== "cancelled";
  if (point.status === "cancelled") {
    due.textContent = "Cancelled";
  } else if (point.timetableOnly) {
    // Only the timetable is known: nothing to say under the time.
    due.textContent = "";
  } else if (["departed", "arrived"].includes(point.status) && point.actual) {
    due.textContent = point.actual;
  } else if (point.noReport) {
    // Recorded at a later stop, but not here: passed, time unknown - so
    // no time under it.
    due.textContent = "";
  } else if (heldDelayed) {
    // RTT's times stop moving while a train is held, so there's no honest
    // time to show - the same "Delayed" the card shows.
    due.textContent = "Delayed";
  } else if (hasChangedTime) {
    due.textContent = point.liveTime;
  } else {
    due.textContent = point.liveTime || point.expected === "On time" ? "On time" : "—";
  }
  // Only a later time is bad news - an early one (e.g. due 22:55, now 22:54)
  // gets the on-time colour. If the live value isn't a clock time we can
  // compare, keep treating the change as a warning.
  const lateBy = minutesLate(point.time, point.liveTime);
  const isLate = heldDelayed || (hasChangedTime && (lateBy == null || lateBy > 0));
  due.classList.toggle("changed", isLate);
  due.classList.toggle("early", !heldDelayed && hasChangedTime && !isLate);
  li._points = [point]; // Store point data directly on the DOM node
  return li;
}

// Minutes the live time is behind the scheduled one (negative = early), or
// null if either isn't a clock time. Wraps across midnight.
function minutesLate(scheduled, live) {
  const s = timeToMinutes(scheduled);
  const l = timeToMinutes(extractClockTime(live));
  if (s == null || l == null) return null;
  let diff = l - s;
  if (diff < -12 * 60) diff += 24 * 60;
  if (diff > 12 * 60) diff -= 24 * 60;
  return diff;
}

function applyProgressLineColor(listEl, points, startIdx, atPlatform = false, lateAtPlatform = false) {
  const originPoint = points[startIdx];
  // Still at the platform past its departure time: late, whatever the
  // (not yet updated) calling point times say - matches the "Delayed" pill.
  const color = originPoint && originPoint.timetableOnly
    ? PLAIN_TRACK_COLOR
    : lateAtPlatform ? "var(--red)" : callingPointOnTimeColor(originPoint);

  if (!listEl || listEl.children.length === 0) return;

  // 1. Force the list to allow absolute positioning and strip original styling
  listEl.style.setProperty("position", "relative", "important");
  listEl.style.setProperty("background", "transparent", "important");
  
  // Set the real color immediately (not just inside the rAF below) so the
  // browser never has to paint the CSS's hardcoded `#00a000` fallback -
  // a flat green that reads differently from the theme's actual --mint
  // "on time" accent and, worse, keeps showing indefinitely if rAF ever
  // gets throttled (e.g. a backgrounded tab) or never resolves the live
  // element for this list in time.
  listEl.style.setProperty("--progress-color", color);

  const TRACK_AXIS = 20; // Places the exact center of our track 20px from the left edge

  // 2. Inject Bulletproof Override CSS
  const styleId = "tracker-custom-styles-v6";
  if (!document.getElementById(styleId)) {
    const style = document.createElement("style");
    style.id = styleId;
    style.textContent = `
      /* Force massive padding so text NEVER overlaps our custom line */
      .calling-point, .calling-point-group {
         padding-left: 50px !important; 
         position: relative !important;
         z-index: 5 !important;
         background: transparent !important;
      }
      /* Hide native app dots/lines aggressively */
      .calling-point::before, .calling-point::after, .calling-point-icon,
      .calling-point-group::before, .calling-point-group::after {
         display: none !important; 
      }
      
      /* Pure DOM Track Elements */
      .custom-track-bg {
         position: absolute !important; left: ${TRACK_AXIS}px !important;
         width: 2px !important; background-color: #9e9e9e !important;
         transform: translateX(-50%) !important; z-index: 1 !important;
      }
      .custom-track-fill {
         position: absolute !important; left: ${TRACK_AXIS}px !important;
         width: 6px !important; border-radius: 3px !important;
         background-color: var(--progress-color, #00a000) !important;
         transform: translateX(-50%) !important; z-index: 2 !important;
         transition: height 0.3s ease !important;
      }
      .train-progress-dot {
         position: absolute !important; left: ${TRACK_AXIS}px !important;
         width: 14px !important; height: 14px !important;
         background-color: #fff !important; border: 3px solid #222 !important;
         border-radius: 50% !important; transform: translate(-50%, -50%) !important;
         z-index: 4 !important; box-sizing: border-box !important;
         transition: top 0.3s ease !important;
         animation: train-position-ripple 3.5s ease-out infinite;
      }
      /* "Train is here" ripple: a disc starts at the ring's edge, grows to
         about twice its size while fading out (~1.3s), then rests until the
         next one. Drawn with box-shadow so it sits behind the white ring
         without covering it. Uses the list's progress colour: green when
         on time, red when late or cancelled. */
      @keyframes train-position-ripple {
         0%   { box-shadow: 0 0 0 0 color-mix(in srgb, var(--progress-color, var(--mint)) 80%, transparent); }
         37%  { box-shadow: 0 0 0 8px color-mix(in srgb, var(--progress-color, var(--mint)) 0%, transparent); }
         100% { box-shadow: 0 0 0 8px color-mix(in srgb, var(--progress-color, var(--mint)) 0%, transparent); }
      }
      @media (prefers-reduced-motion: reduce) {
         .train-progress-dot { animation: none !important; }
      }
      .custom-future-dot {
         position: absolute !important; left: ${TRACK_AXIS}px !important;
         width: 8px !important; height: 8px !important;
         background-color: #9e9e9e !important; border-radius: 50% !important;
         transform: translate(-50%, -50%) !important; z-index: 3 !important;
      }
    `;
    document.head.appendChild(style);
  }

  // 3. Wait for layout to finish to calculate precise Y coordinates
  requestAnimationFrame(() => {
      const getMinutes = (pt) => {
         if (!pt) return null;
         // noClock: its time could be another day's (see journey.js).
         const timeStr = (!pt.noClock && pt.liveTime) || "";
         const match = timeStr.match(/(\d{2}):(\d{2})/);
         if (match && !timeStr.toLowerCase().includes("delayed") && !timeStr.toLowerCase().includes("cancelled") && !timeStr.toLowerCase().includes("on time")) {
             return parseInt(match[1], 10) * 60 + parseInt(match[2], 10);
         }
         return null;
      };

      const now = new Date();
      let currentMinutes = now.getHours() * 60 + now.getMinutes() + now.getSeconds() / 60;

      let timePoints = points.map(pt => ({ pt, mins: getMinutes(pt) }));
      
      for (let i = 1; i < timePoints.length; i++) {
         if (timePoints[i].mins !== null && timePoints[i-1].mins !== null) {
            if (timePoints[i].mins < timePoints[i-1].mins - 60) {
               for (let j = i; j < timePoints.length; j++) {
                  if (timePoints[j].mins !== null) timePoints[j].mins += 24 * 60;
               }
            }
         }
      }

      if (timePoints.length > 0 && timePoints[0].mins !== null) {
         if (currentMinutes < timePoints[0].mins && (timePoints[0].mins - currentMinutes > 12 * 60)) {
            currentMinutes += 24 * 60;
         }
      }

      // Filter out our injected DOM elements so we only process actual station rows
      const items = Array.from(listEl.children).filter(c => 
         !c.classList.contains("custom-track-bg") && 
         !c.classList.contains("custom-track-fill") && 
         !c.classList.contains("train-progress-dot") && 
         !c.classList.contains("custom-future-dot")
      );
      
      let anchorIdx = -1;
      for (let i = 0; i < timePoints.length; i++) {
         if (timePoints[i].mins !== null && timePoints[i].mins <= currentMinutes) {
            anchorIdx = i;
         }
      }

      // The clock only says where the train should be by its forecasts, and
      // RTT stops moving those while a train is held - so it waits halfway to
      // the next stop until it's recorded there: a circle on that stop would
      // say it had arrived. A stop it's standing at (arrived, not yet left)
      // pins it there.
      // RTT sometimes reports it approaching the next stop: then it's drawn
      // nearly there.
      const MAX_UNRECORDED_PROGRESS = 0.5;
      const APPROACHING_PROGRESS = 0.85;
      let reachedIdx = -1;
      let heldIdx = -1;
      points.forEach((p, i) => {
         const left = p.status === "departed" || p.status === "arrived";
         if (left || p.atPlatform || p.hasArrived) reachedIdx = i;
         if (p.atPlatform || (p.hasArrived && !left)) heldIdx = i;
      });
      if (heldIdx < reachedIdx) heldIdx = -1;
      const nextIdx = reachedIdx + 1;
      let dueAtNext = false;
      if (heldIdx === -1 && anchorIdx >= nextIdx && nextIdx < points.length) {
         if (reachedIdx === -1) {
            heldIdx = nextIdx; // only just due to leave its first stop
         } else {
            dueAtNext = true;
            anchorIdx = reachedIdx;
         }
      }
      // Recorded further along than its forecasts suggest: start from there.
      if (reachedIdx > anchorIdx) anchorIdx = reachedIdx;
      const approaching = heldIdx === -1 && reachedIdx !== -1 && nextIdx < points.length
         && Boolean(points[nextIdx].approaching);

      // Dynamically find the exact center of the text row based on its physical height
      const getVisualY = (pt) => {
         let node = items.find(c => c._points && c._points.length === 1 && c._points[0] === pt);
         if (!node) node = items.find(c => c._points && c._points.includes(pt));
         return (node && typeof node.offsetTop === 'number') ? node.offsetTop + (node.offsetHeight / 2) : null;
      };

      let dotY = 0;
      let showTrainDot = true;
      if (atPlatform) {
         // RTT says it's standing at the boarding station's platform. Trust
         // that over the clock: a late train can still be there after its
         // expected time has passed, and would otherwise slide down the line.
         const boardingY = getVisualY(points[startIdx]);
         if (boardingY !== null) dotY = boardingY;
      } else if (reachedIdx === -1 && points.some((p) => p.heldDelayed)) {
         // Delayed with no stop recorded at all: where it is isn't known,
         // and the circle would say it's at its first stop - so none.
         showTrainDot = false;
      } else if (heldIdx !== -1) {
         const heldY = getVisualY(points[heldIdx]);
         if (heldY !== null) dotY = heldY;
      } else if (anchorIdx === -1) {
         // Hasn't left its first stop and isn't at the platform, so its
         // position isn't known - no circle at all.
         showTrainDot = false;
      } else if (anchorIdx === timePoints.length - 1) {
         const lastY = getVisualY(points[anchorIdx]);
         if (lastY !== null) dotY = lastY;
      } else {
         const anchorPt = timePoints[anchorIdx];
         const nextPt = timePoints[anchorIdx + 1];
         const anchorY = getVisualY(anchorPt.pt);
         const nextY = getVisualY(nextPt.pt);

         if (anchorY !== null && nextY !== null) {
            const timeDiff = nextPt.mins - anchorPt.mins;
            // !(> 0) also catches a stop with no live time (NaN).
            if (approaching) {
               dotY = anchorY + APPROACHING_PROGRESS * (nextY - anchorY);
            } else if (dueAtNext) {
               dotY = anchorY + MAX_UNRECORDED_PROGRESS * (nextY - anchorY);
            } else if (anchorY === nextY || !(timeDiff > 0)) {
               dotY = anchorY;
            } else {
               const ratio = (currentMinutes - anchorPt.mins) / timeDiff;
               const clampedRatio = Math.max(0, Math.min(MAX_UNRECORDED_PROGRESS, ratio));
               dotY = anchorY + clampedRatio * (nextY - anchorY);
            }
         } else if (anchorY !== null) {
            dotY = anchorY;
         }
      }

      const safeDotY = isNaN(dotY) ? 0 : dotY;

      // --- NEW BULLETPROOF DOM RENDERING ---
      const firstChildY = items.length > 0 ? items[0].offsetTop + (items[0].offsetHeight / 2) : 0;
      const lastChildY = items.length > 0 ? items[items.length - 1].offsetTop + (items[items.length - 1].offsetHeight / 2) : 0;

      // 1. Build Thin Grey Track
      let trackBg = listEl.querySelector(".custom-track-bg");
      if (!trackBg) { trackBg = document.createElement("div"); trackBg.className = "custom-track-bg"; listEl.appendChild(trackBg); }
      trackBg.style.top = `${firstChildY}px`;
      trackBg.style.height = `${Math.max(0, lastChildY - firstChildY)}px`;

      // 2. Build Thick Colored Fill Track
      let trackFill = listEl.querySelector(".custom-track-fill");
      if (!trackFill) { trackFill = document.createElement("div"); trackFill.className = "custom-track-fill"; listEl.appendChild(trackFill); }
      trackFill.style.top = `${firstChildY}px`;
      trackFill.style.height = `${Math.max(0, safeDotY - firstChildY)}px`;

      // 3. Build Live Train Ring
      let trainDot = listEl.querySelector(".train-progress-dot");
      if (!showTrainDot) {
        if (trainDot) trainDot.remove();
      } else {
        if (!trainDot) { trainDot = document.createElement("div"); trainDot.className = "train-progress-dot"; listEl.appendChild(trainDot); }
        trainDot.style.top = `${safeDotY}px`;
      }

      // 4. Update future dots. Text follows reported stop status, so a
      // forecast passing its time cannot fade an unconfirmed station.
      // Clean up old injected future dots to prevent clutter when toggling collapsed views
      listEl.querySelectorAll(".custom-future-dot").forEach(el => el.remove());

      items.forEach(child => {
        if (child.classList.contains("calling-points-empty")) return;
        
        const childY = child.offsetTop + (child.offsetHeight / 2);
        if (!child.classList.contains("departed") && !child.classList.contains("arrived")) {
          // Inject a physical small grey dot precisely onto the track
          let fDot = document.createElement("div");
          fDot.className = "custom-future-dot";
          fDot.style.top = `${childY}px`;
          listEl.appendChild(fDot);
        }
      });
  });
}

function renderCallingPointsList(listEl, points, trainKeyStr = "") {
  listEl.innerHTML = "";
  listEl.classList.remove("calling-points-loading");
  if (!points || points.length === 0) {
    const empty = document.createElement("li");
    empty.className = "calling-points-empty";
    empty.textContent = "No stops available for this train.";
    listEl.appendChild(empty);
    return;
  }

  const lastIndex = points.length - 1;
  const route = window.TrainTracker.currentRoute || {};
  const norm = (s) => (s || "").trim().toLowerCase();

  // Prefer the backend's isCurrent/isToStation flags, which are matched by
  // station short code (CRS) - reliable even when RTT's own calling-point
  // description for a station differs slightly from the /api/stops
  // description used elsewhere (spacing, suffixes, etc). Falling straight
  // back to a description-string match (and then to index 0/last) risks
  // silently landing on the train's actual origin/destination instead of
  // the user's boarding/alighting station, which then colors the whole
  // progress line off that wrong point's on-time status.
  let startIdx = points.findIndex((p) => p.isCurrent);
  if (startIdx === -1 && route.fromDescription) {
    startIdx = points.findIndex((p) => norm(p.station) === norm(route.fromDescription));
  }
  let endIdx = points.findIndex((p) => p.isToStation);
  if (endIdx === -1 && route.toDescription) {
    endIdx = points.findIndex((p) => norm(p.station) === norm(route.toDescription));
  }
  if (startIdx === -1) startIdx = 0;
  if (endIdx === -1) endIdx = lastIndex;
  if (startIdx > endIdx) {
    startIdx = 0;
    endIdx = lastIndex;
  }

  const segments = buildCallingPointSegments(points, startIdx, endIdx);
  // Looked up on every refresh, so the circle appears as soon as the board's
  // next update reports the train at the platform.
  const liveTrain = () => (window.TrainTracker.trains || []).find((t) => trainKey(t) === trainKeyStr);
  const refreshProgressLine = () => {
    const train = liveTrain();
    const atPlatform = Boolean(train && train.atPlatform);
    // The board's own station: where they get on, or (arrivals) get off.
    const stationIdx = route.arrivals ? endIdx : startIdx;
    applyProgressLineColor(listEl, points, stationIdx, atPlatform, atPlatform && train.status === "Delayed");
  };

  segments.forEach((seg) => {
    if (seg.kind === "single") {
      const node = buildCallingPointLi(seg.points[0]);
      listEl.appendChild(node);
    } else {
      appendCollapsedGroup(listEl, seg.points, {
        forceCollapse: seg.kind === "edge",
        onToggle: refreshProgressLine,
        stateKey: trainKeyStr ? groupStateKey(trainKeyStr, seg.kind, seg.points) : null,
      });
    }
  });

  refreshProgressLine();
}

async function loadCallingPoints(uniqueIdentity) {
  const cacheKey = callingPointsCacheKey(uniqueIdentity);
  const cached = cachedCallingPoints(uniqueIdentity);
  if (cached) return cached;
  if (callingPointsInFlight.has(cacheKey)) return callingPointsInFlight.get(cacheKey);

  const request = (async () => {
    const route = window.TrainTracker.currentRoute || {};
    const query = new URLSearchParams({ from: route.from || "", to: route.to || "" });
    if (route.arrivals) query.set("arrivals", "1");
    const res = await fetch(`/api/calling-points/${encodeURIComponent(uniqueIdentity)}?${query}`);
    const data = await res.json();
    if (!res.ok) {
      const err = new Error((data && data.error) || "Couldn't load stops.");
      if (res.status === 429) {
        const header = Number(res.headers.get("Retry-After"));
        err.retryAfter = header > 0 ? header : Number(data && data.retryAfter) || 5;
      }
      throw err;
    }
    callingPointsCache.set(cacheKey, { points: data.points || [], fetchedAt: Date.now() });
    return data.points || [];
  })().finally(() => callingPointsInFlight.delete(cacheKey));

  callingPointsInFlight.set(cacheKey, request);
  return request;
}

// Calling-points panels waiting out a 429, by card key: when to try again
// (a performance.now() time) and whether the panel shows the countdown (it
// doesn't when older stops are on screen). Kept off the DOM because the
// board re-renders every panel on each update.
const callingPointsRetries = new Map();
let callingPointsRetryTimer = null;

function liveCallingPointsCard(key) {
  return boardRows.querySelector(`.card[data-id="${CSS.escape(key)}"]`);
}

function showCallingPointsRetry(key) {
  const retry = callingPointsRetries.get(key);
  const card = liveCallingPointsCard(key);
  if (!retry || !retry.showStatus || !card) return;
  const statusEl = card.querySelector(".calling-points-status");
  const secondsLeft = Math.max(0, Math.ceil((retry.at - performance.now()) / 1000));
  showPanelStatus(statusEl, retryMessage(secondsLeft));
}

function tickCallingPointsRetries() {
  for (const [key, retry] of callingPointsRetries) {
    if (!expandedCallingPoints.has(key)) {
      callingPointsRetries.delete(key);
    } else if (performance.now() >= retry.at) {
      callingPointsRetries.delete(key);
      const card = liveCallingPointsCard(key);
      if (card) openCallingPoints(card, key);
    } else {
      showCallingPointsRetry(key);
    }
  }
  if (callingPointsRetries.size === 0) {
    clearInterval(callingPointsRetryTimer);
    callingPointsRetryTimer = null;
  }
}

function startCallingPointsRetry(key, retryAfter, showStatus) {
  callingPointsRetries.set(key, { at: performance.now() + retryAfter * 1000, showStatus });
  showCallingPointsRetry(key);
  if (!callingPointsRetryTimer) {
    callingPointsRetryTimer = setInterval(tickCallingPointsRetries, 250);
  }
}

// --- Opening and closing a panel ---
// A tap slides the panel open (or shut); the board's own re-renders, every
// update, put it back as it was without moving. While the stops load the
// panel shows grey placeholder stops shaped like the real ones, and grows
// to fit them when they arrive. Skipped for anyone who has turned off
// animations in their system settings.
const PANEL_SLIDE_MS = 260;
const SKELETON_STOP_WIDTHS = ["58%", "44%", "52%"];

// Stops arriving this soon after a tap slide straight in, rather than
// flashing the placeholder stops up for a split second first.
const QUICK_STOPS_MS = 120;
// The slide running on each panel, so a new one can take over from it.
const panelSlides = new WeakMap();

// Ends a panel's slide where it is. Measure its height first: until this
// runs, offsetHeight is the height part way through the slide.
function stopPanelSlide(wrap) {
  const running = panelSlides.get(wrap);
  if (running) running.cancel();
}

function slidePanel(wrap, from, to) {
  stopPanelSlide(wrap);
  if (!wrap.animate || matchMedia("(prefers-reduced-motion: reduce)").matches) {
    return Promise.resolve();
  }
  wrap.classList.add("sliding");
  // From nothing, the dashed line and its spacing come in with the height.
  const edge = (h) => (h === 0 ? { marginTop: "0px", paddingTop: "0px", borderTopWidth: "0px" } : {});
  const anim = wrap.animate(
    [{ height: `${from}px`, ...edge(from) }, { height: `${to}px`, ...edge(to) }],
    { duration: PANEL_SLIDE_MS, easing: "cubic-bezier(0.2, 0, 0, 1)" },
  );
  panelSlides.set(wrap, anim);
  return anim.finished.catch(() => {}).then(() => {
    // Only the latest slide unclips the panel: one that was taken over
    // finishing early must not let the newer one spill out of the card.
    if (panelSlides.get(wrap) !== anim) return;
    panelSlides.delete(wrap);
    wrap.classList.remove("sliding");
  });
}

// Fills a panel by calling fill(), sliding its height from what it is now
// (0 if it was shut, part way if it's still sliding) to what the new
// contents need.
function changePanel(wrap, fill, animate) {
  const from = wrap.classList.contains("hidden") ? 0 : wrap.offsetHeight;
  stopPanelSlide(wrap);
  wrap.classList.remove("hidden");
  fill();
  return animate ? slidePanel(wrap, from, wrap.offsetHeight) : Promise.resolve();
}

function renderCallingPointsSkeleton(listEl, statusEl) {
  // Screen readers still hear that the stops are loading.
  statusEl.textContent = "Loading stops…";
  statusEl.classList.remove("hidden");
  statusEl.classList.add("visually-hidden");
  listEl.innerHTML = "";
  listEl.classList.add("calling-points-loading");
  SKELETON_STOP_WIDTHS.forEach((width) => {
    const li = document.createElement("li");
    li.className = "calling-point-skeleton";
    li.setAttribute("aria-hidden", "true");
    li.innerHTML = `<span class="skeleton skeleton-stop-time"></span><span class="skeleton skeleton-stop-name"></span>`;
    li.querySelector(".skeleton-stop-name").style.width = width;
    listEl.appendChild(li);
  });
}

// A status line the user should see (an error or a countdown), not just
// screen readers.
function showPanelStatus(statusEl, text) {
  if (text != null && statusEl.textContent !== text) statusEl.textContent = text;
  statusEl.classList.remove("hidden", "visually-hidden");
}

function hidePanelStatus(statusEl) {
  statusEl.classList.add("hidden");
  statusEl.classList.remove("visually-hidden");
}

async function openCallingPoints(card, key, { animate = false } = {}) {
  const wrap = card.querySelector(".calling-points-wrap");
  const statusEl = card.querySelector(".calling-points-status");
  const listEl = card.querySelector(".calling-points");
  const toggle = card.querySelector(".calling-points-toggle");
  const { uniqueIdentity } = card.dataset;

  if (toggle) toggle.setAttribute("aria-expanded", "true");
  expandedCallingPoints.add(key);

  if (!uniqueIdentity) {
    changePanel(wrap, () => {
      listEl.innerHTML = "";
      showPanelStatus(statusEl, "Stops aren't available for this train.");
    }, animate);
    return;
  }

  const fresh = cachedCallingPoints(uniqueIdentity);
  if (fresh) {
    changePanel(wrap, () => {
      hidePanelStatus(statusEl);
      renderCallingPointsList(listEl, fresh, key);
    }, animate);
    return;
  }

  // On a live re-render the cached stops are usually just past their 30s
  // freshness window. Keep showing them while the refresh loads - blanking
  // the list to "Loading…" collapses the panel's height and throws the
  // page's scroll position back to the top.
  const stale = cachedCallingPoints(uniqueIdentity, { allowStale: true });

  // Still waiting out a 429: keep counting down (or keep the older stops)
  // rather than asking again every time the board re-renders.
  if (callingPointsRetries.has(key)) {
    changePanel(wrap, () => {
      listEl.innerHTML = "";
      if (stale) {
        hidePanelStatus(statusEl);
        renderCallingPointsList(listEl, stale, key);
      }
      showCallingPointsRetry(key);
    }, animate);
    return;
  }

  const loading = loadCallingPoints(uniqueIdentity);
  let placeholdersShown = null;
  if (stale) {
    changePanel(wrap, () => {
      hidePanelStatus(statusEl);
      renderCallingPointsList(listEl, stale, key);
    }, animate);
  } else {
    // After a tap, give a quick answer a moment to arrive and slide
    // straight to it; otherwise show placeholder stops while it loads.
    const quick = animate && await Promise.race([
      loading.then(() => true, () => false),
      new Promise((resolve) => setTimeout(() => resolve(false), QUICK_STOPS_MS)),
    ]);
    if (!quick && expandedCallingPoints.has(key)) {
      const liveCard = liveCallingPointsCard(key) || card;
      placeholdersShown = changePanel(liveCard.querySelector(".calling-points-wrap"),
        () => renderCallingPointsSkeleton(liveCard.querySelector(".calling-points"),
          liveCard.querySelector(".calling-points-status")), animate);
    }
  }

  try {
    const points = await loading;
    // Let the placeholders finish sliding open before the real stops
    // replace them, so they're never just a flicker.
    await placeholdersShown;
    // The user may have closed the panel while this was loading.
    if (!expandedCallingPoints.has(key)) return;
    // The card may have re-rendered (and this exact node been replaced)
    // while the fetch was in flight - re-look-up the live elements by id
    // rather than trusting the closed-over references are still attached.
    const liveCard = boardRows.querySelector(`.card[data-id="${CSS.escape(key)}"]`);
    const liveWrap = liveCard ? liveCard.querySelector(".calling-points-wrap") : wrap;
    const liveList = liveCard ? liveCard.querySelector(".calling-points") : listEl;
    const liveStatus = liveCard ? liveCard.querySelector(".calling-points-status") : statusEl;
    // Grow from the placeholder stops to the real ones; a quiet refresh of
    // stops already on screen just updates them.
    changePanel(liveWrap, () => {
      hidePanelStatus(liveStatus);
      renderCallingPointsList(liveList, points, key);
    }, !stale);
  } catch (err) {
    // Rate limited: count down to the Retry-After, then load again by itself.
    if (err.retryAfter && expandedCallingPoints.has(key)) {
      startCallingPointsRetry(key, err.retryAfter, !stale);
      return;
    }
    // A failed background refresh leaves the last known stops in place
    // rather than swapping them for an error.
    if (stale) return;
    const liveCard = liveCallingPointsCard(key);
    const liveList = liveCard ? liveCard.querySelector(".calling-points") : listEl;
    liveList.innerHTML = "";
    liveList.classList.remove("calling-points-loading");
    showPanelStatus(liveCard ? liveCard.querySelector(".calling-points-status") : statusEl,
      err.message || "Couldn't load stops.");
  }
}

function closeCallingPoints(card, key, { animate = false } = {}) {
  const wrap = card.querySelector(".calling-points-wrap");
  const toggle = card.querySelector(".calling-points-toggle");
  if (toggle) toggle.setAttribute("aria-expanded", "false");
  expandedCallingPoints.delete(key);
  callingPointsRetries.delete(key);
  const shut = () => {
    // Opened again while it was closing: leave it open.
    if (!expandedCallingPoints.has(key)) wrap.classList.add("hidden");
  };
  if (animate && !wrap.classList.contains("hidden")) {
    slidePanel(wrap, wrap.offsetHeight, 0).then(shut);
  } else {
    shut();
  }
}

// Delegated so it keeps working as rows re-render every update
boardRows.addEventListener("click", (e) => {
  const btn = e.target.closest(".calling-points-toggle");
  if (!btn) return;
  const card = btn.closest(".card");
  if (!card) return;
  const key = card.dataset.id;
  if (expandedCallingPoints.has(key)) {
    closeCallingPoints(card, key, { animate: true });
  } else {
    openCallingPoints(card, key, { animate: true });
  }
});

// --- Socket.IO live connection ---
// Each tab follows its own route. The route shown is remembered for this
// tab only (sessionStorage) and sent when connecting, so a reload or a
// server restart comes back to it. A newly opened tab starts blank and
// fetches nothing until a route is picked.
const ROUTE_STORAGE_KEY = "train-tracker-route";

// Routes used to be kept in localStorage, which reopened them in every new
// tab: clear that old copy.
try {
  localStorage.removeItem(ROUTE_STORAGE_KEY);
} catch (err) {
  /* nothing saved to clear */
}

function savedRoute() {
  try {
    const parsed = JSON.parse(sessionStorage.getItem(ROUTE_STORAGE_KEY) || "null");
    // "to" is blank for every departure from a station, and "from" for
    // every arrival at one.
    return parsed && (parsed.arrivals ? parsed.to : parsed.from) ? parsed : null;
  } catch (err) {
    return null;
  }
}

function saveRoute(route) {
  try {
    sessionStorage.setItem(ROUTE_STORAGE_KEY, JSON.stringify(route));
  } catch (err) {
    console.warn("Couldn't save the route:", err);
  }
}

// The Journey tab's journey (see journey.js), and whether this browser tab was
// last on it: then it asks for that when it connects, not for a board.
const JOURNEY_STORAGE_KEY = "train-tracker-journey";

function savedJourney() {
  try {
    return JSON.parse(sessionStorage.getItem(JOURNEY_STORAGE_KEY) || "null") || {};
  } catch (err) {
    return {};
  }
}

const socket = io({
  auth: (cb) => cb(savedJourney().active ? { journey: true } : { route: savedRoute() }),
});

socket.on("connect", () => {
  console.log("Connected to live train feed");
});

socket.on("train_update", (data) => {
  if (window.Journey.active) return; // sent just before switching to that tab
  const tracker = window.TrainTracker;
  if (data.route) tracker.dataRoute = data.route;
  if (tracker.pendingRoute) {
    // A slower refresh of the old route can land after the switch: keep
    // the skeleton up until the new route's own departures arrive.
    if (data.route && !sameRoute(data.route, tracker.pendingRoute)) return;
    tracker.pendingRoute = null;
  }
  window.TrainTracker.lastError = data.error || null;
  updateFeedErrorBanner(window.TrainTracker.lastError, data.retryAfter ?? null, data.retryTotal ?? null);
  window.TrainTracker.setTrains(data.trains);
});

window.TrainTracker.onUpdate((trainList) => {
  checkWatchedTrains(trainList);
  renderBoard();
  if (window.__pipRender) window.__pipRender();
});

// --- Delay / cancellation desktop notifications ---
// Notifications are opt-in per train (tap the bell on a row). We never read
// a delay-in-minutes field from the server - the "expected" text only ever
// carries a clock time (e.g. "Exp 20:32"), so the delay shown to the user is
// worked out here by comparing it against the scheduled "time".
const NotifySettings = {
  watchedIds: new Set(),
};

// Remembers the last status/expected/platform we notified about per train
// id, so a train sitting at "Delayed" (or on the same platform) doesn't
// re-notify every refresh - only when something actually changes (goes
// cancelled, delay grows, platform gets confirmed or changes, etc).
const notifyMemory = new Map();

function loadNotifyPrefs() {
  try {
    const raw = localStorage.getItem("train-tracker-notify-prefs");
    if (!raw) return;
    const parsed = JSON.parse(raw);
    if (Array.isArray(parsed.watchedIds)) {
      NotifySettings.watchedIds = new Set(parsed.watchedIds.map(String));
    }
  } catch (err) {
    console.warn("Couldn't load notification preferences:", err);
  }
}

function saveNotifyPrefs() {
  try {
    localStorage.setItem(
      "train-tracker-notify-prefs",
      JSON.stringify({
        watchedIds: Array.from(NotifySettings.watchedIds)
      })
    );
  } catch (err) {
    console.warn("Couldn't save notification preferences:", err);
  }
}

loadNotifyPrefs();

// Notification watches are meant to last for the current session only -
// clear them out once the app is closed so the next visit starts fresh.
function clearNotifyPrefsOnExit() {
  try {
    localStorage.removeItem("train-tracker-notify-prefs");
  } catch (err) {
    console.warn("Couldn't clear notification preferences:", err);
  }
}

window.addEventListener("pagehide", clearNotifyPrefsOnExit);

function notificationsSupported() {
  return "Notification" in window;
}

function notifyPermissionLabel() {
  if (!notificationsSupported()) return "Not supported";
  if (Notification.permission === "granted") return "Enabled";
  if (Notification.permission === "denied") return "Blocked";
  return "Enable";
}

function refreshPermissionUI() {
  const btn = document.getElementById("notify-permission-btn");
  if (!btn) return;
  const supported = notificationsSupported();
  btn.textContent = notifyPermissionLabel();
  btn.disabled = !supported || Notification.permission !== "default";
  btn.classList.toggle("granted", supported && Notification.permission === "granted");
  btn.classList.toggle("blocked", supported && Notification.permission === "denied");
}

async function ensurePermission() {
  if (!notificationsSupported()) return "unsupported";
  if (Notification.permission === "default") {
    const result = await Notification.requestPermission();
    refreshPermissionUI();
    return result;
  }
  return Notification.permission;
}

// Parses a "HH:MM" clock time into minutes since midnight.
function timeToMinutes(text) {
  const match = /^(\d{1,2}):(\d{2})$/.exec((text || "").trim());
  if (!match) return null;
  return parseInt(match[1], 10) * 60 + parseInt(match[2], 10);
}

// Pulls a clock time out of an "expected" string like "Exp 20:32".
function extractClockTime(text) {
  const match = /(\d{1,2}:\d{2})/.exec(text || "");
  return match ? match[1] : null;
}

// Infers how many minutes late a train is by diffing its scheduled "time"
// against the clock time embedded in "expected" - no delay field needed.
function inferDelayMinutes(train) {
  const scheduled = timeToMinutes(train.time);
  const expected = timeToMinutes(extractClockTime(train.expected));
  if (scheduled == null || expected == null) return null;
  let diff = expected - scheduled;
  if (diff < 0) diff += 24 * 60; // crossed midnight
  return diff;
}

function sendDesktopNotification(train, prevDelay = 0, platformText = platformSuffix(train)) {
  if (!notificationsSupported() || Notification.permission !== "granted") return;

  let title;
  let body;

  if (train.status === "Cancelled") {
    title = `Cancelled — ${trainLabel(train)}`;
    body = "This train has been cancelled.";
  } else if (train.status === "Delayed") {
    const minutes = inferDelayMinutes(train);
    title = `Delayed — ${trainLabel(train)}`;

    if (minutes != null) {
    if (prevDelay > minutes && minutes > 0) {
      // Train made up time! (still running late)
      title = `Earlier Expected — ${trainLabel(train)}`;
      body = `Delay reduced to ${minutes} min${minutes === 1 ? "" : "s"} (was ${prevDelay} mins)`;
    } else if (prevDelay > 0 && minutes > prevDelay) {
      // Delay increased
      title = `Delayed — ${trainLabel(train)}`;
      body = `Delay increased to ${minutes} min${minutes === 1 ? "" : "s"} (was ${prevDelay} mins)`;
    } else {
      // Initial delay notification (or 0 min fallback)
      title = `Delayed — ${trainLabel(train)}`;
      body = `Delayed by ${minutes} minute${minutes === 1 ? "" : "s"}`;
    }
  } else if (train.atPlatform) {
    body = "Still at the platform after its departure time";
  } else if (train.notReportedAt) {
    body = `Not reported at ${train.notReportedAt} yet, so it can't ${train.arriving ? "arrive" : "leave"} at its expected time`;
  } else if (train.arriving) {
    body = "Not reported arriving after its expected time";
  } else {
    body = "Not reported leaving after its departure time";
  }

    body += platformText;
  } else {
    title = `Back on time — ${trainLabel(train)}`;
    body = `This train is now running on time.${platformText}`;
  }

  try {
    new Notification(title, { body, tag: `train-${trainKey(train)}`, renotify: true });
  } catch (err) {
    console.error("Failed to show desktop notification:", err);
  }
}

// Notifies when a watched train's platform gets confirmed (even if the number
// is the one that was estimated), or a confirmed one changes.
function sendPlatformNotification(train, prev, isConfirmationOnly) {
  const was = prev && prev.platform && prev.platform !== "—" ? prev.platform : null;
  const changed = was && !isConfirmationOnly;
  // Its own tag, so it doesn't replace a delay alert that's still showing.
  showNotification(
    `Platform ${changed ? "Changed" : "Confirmed"} — ${trainLabel(train)}`,
    changed ? `Now confirmed platform ${train.platform} (was ${was}).` : `Platform ${train.platform} is now confirmed.`,
    `train-platform-${trainKey(train)}`
  );
}

// The platform part of a delay alert, which also carries any platform news
// from the same update instead of sending a second alert.
function platformNews(train, prev, isConfirmationOnly) {
  const was = prev && prev.platform && prev.platform !== "—" ? prev.platform : null;
  return was && !isConfirmationOnly
    ? ` · Platform changed to ${train.platform} (was ${was})`
    : ` · Platform ${train.platform} confirmed`;
}

function platformSuffix(train) {
  return train.platform && train.platform !== "—" ? ` · Platform ${train.platform}` : "";
}

function showNotification(title, body, tag) {
  if (!notificationsSupported() || Notification.permission !== "granted") return;
  try {
    new Notification(title, { body, tag, renotify: true });
  } catch (err) {
    console.error("Failed to show notification:", err);
  }
}

// The watched train has pulled in (or is standing) at the platform.
function sendAtPlatformNotification(train, prev) {
  if (train.arriving) {
    const known = train.platform && train.platform !== "—";
    showNotification(`Arrived — ${trainLabel(train)}`,
      known ? `At platform ${train.platform}.` : "The train has arrived.", `train-${trainKey(train)}`);
    return;
  }
  const prevPlatform = prev && prev.platform && prev.platform !== "—" ? prev.platform : null;
  const moved = prevPlatform && prevPlatform !== train.platform ? ` (changed from ${prevPlatform})` : "";
  // The title already gives the departure time, so no times here.
  const late = train.status === "Delayed" ? ", running late" : "";
  const body = `Your train is at platform ${train.platform}${moved}${late}.`;
  showNotification(`At platform — ${trainLabel(train)}`, body, `train-${trainKey(train)}`);
}

// The watched train is still at the platform after it should have left, or
// held at an earlier stop long enough that it can't leave on time.
function sendHeldNotification(train, platformText = "") {
  const where = train.platform && train.platform !== "—" ? `platform ${train.platform}` : "the platform";
  const body = train.atPlatform
    ? `Still at ${where} after its ${train.time} departure time`
    : `Held at ${train.heldAt}, so it can't ${train.arriving ? "arrive" : "leave"} at its expected time${platformText}`;
  showNotification(`Delayed — ${trainLabel(train)}`, body, `train-${trainKey(train)}`);
}

// A later train now arrives before the watched one.
function sendFasterTrainNotification(watched, faster) {
  const to = (window.TrainTracker.currentRoute || {}).toDescription || faster.destination;
  showNotification(
    `Faster train — ${faster.time} to ${faster.destination}`,
    `Gets to ${to} at ${arrivalClock(faster)}, before your ${watched.time} (${arrivalClock(watched)})${platformSuffix(faster)}`,
    `train-faster-${trainKey(watched)}`
  );
}

// At the board's station: standing at the platform or, on an arrivals board,
// recorded as arrived.
function isHere(t) {
  return t.arriving ? t.status === "Arrived" : Boolean(t.atPlatform);
}

// Standing somewhere - at the boarding platform, or at an earlier stop
// ("heldAt") - as RTT reports it.
function isStanding(t) {
  return Boolean(t.atPlatform) || Boolean(t.heldAt);
}

// Held past its departure time with no new time from RTT: the server shows
// these as plain "Delayed" (no clock time).
function isHeldAtPlatform(t) {
  return isStanding(t) && isPlainDelayed(t);
}

// "Delayed" with no new time: held, or not reported when it should have been.
function isPlainDelayed(t) {
  return t.status === "Delayed" && inferDelayMinutes(t) == null;
}

// How far a train's time has to move from what they were last told to alert.
// 5 minutes is the usual time allowed for changing trains, so less than that
// rarely matters. Sooner counts for more: a train that makes up time can be
// missed.
const LATER_ALERT_MINUTES = 5;
const SOONER_ALERT_MINUTES = 3;

// The arrival clock time ("22:07") the board sorts by, for alerts.
function arrivalClock(t) {
  return t && t.arrivalSort ? t.arrivalSort.slice(11, 16) : null;
}

// A train that leaves after `watched` but now gets to the "to" station at
// least 5 minutes before it (e.g. overtaking a badly delayed train). Only
// trains on the board are compared, not ones hidden by the operator filter.
// The list comes from the server in departure order, so "leaves after" is
// "later in the list". Returns the one arriving soonest, or null.
const FASTER_MARGIN_MINUTES = 5;
function fasterTrainThan(watched, trainList) {
  const onBoard = filterByOperator(trainList);
  const idx = onBoard.indexOf(watched);
  if (idx === -1 || !watched.arrivalSort) return null;
  const watchedArr = Date.parse(watched.arrivalSort);
  let best = null;
  onBoard.slice(idx + 1).forEach((other) => {
    if (!other.arrivalSort || other.status === "Cancelled") return;
    const gain = (watchedArr - Date.parse(other.arrivalSort)) / 60000;
    if (gain < FASTER_MARGIN_MINUTES) return;
    if (!best || other.arrivalSort < best.arrivalSort) best = other;
  });
  return best;
}

// What we remember about a train between updates, to alert only on change.
function notifySnapshot(t, trainList, overrides = {}) {
  const faster = fasterTrainThan(t, trainList);
  return {
    status: t.status,
    expected: t.expected,
    delayMinutes: inferDelayMinutes(t) || 0,
    platform: t.platform,
    platformEstimated: t.platformEstimated,
    atPlatform: isHere(t),
    heldNotified: isHeldAtPlatform(t),
    // Whether they know it's late, and that its new time isn't known.
    toldLate: isPlainDelayed(t) || (inferDelayMinutes(t) || 0) >= LATER_ALERT_MINUTES,
    toldNoTime: isPlainDelayed(t),
    fasterAlerted: faster ? [trainKey(faster)] : [],
    // Arrival times only come while they're used (watching a train asks
    // for them, but they can take a refresh): see checkWatchedTrains.
    arrivalsKnown: Boolean(t.arrivalSort),
    ...overrides,
  };
}

// Showing another operator's trains can put a faster one on the board: the
// user has just brought it up, so it isn't news to alert about.
function rememberFasterTrains() {
  const trainList = window.TrainTracker.trains || [];
  trainList.forEach((t) => {
    const prev = notifyMemory.get(trainKey(t));
    const faster = prev && fasterTrainThan(t, trainList);
    if (!faster) return;
    prev.fasterAlerted = [...new Set([...(prev.fasterAlerted || []), trainKey(faster)])];
  });
}

function checkWatchedTrains(trainList, isWatched = (key) => NotifySettings.watchedIds.has(key)) {
  trainList = trainList || [];
  trainList.forEach((t) => {
    const idKey = trainKey(t);
    const prev = notifyMemory.get(idKey);
    if (!prev) {
      notifyMemory.set(idKey, notifySnapshot(t, trainList));
      return;
    }
    const watched = isWatched(idKey);

    // At the platform: alert once when the train arrives at it, and once if
    // it's then held there past its departure time (the arrival alert covers
    // both if it's already late when it pulls in). Both stay "sent" until
    // the train leaves the platform.
    const held = isHeldAtPlatform(t);
    const arrivedAtPlatform = isHere(t) && !prev.atPlatform;
    // Kept while it moves from held up the line to standing at the platform,
    // so pulling in late doesn't alert as a second hold.
    const heldNotified = isStanding(t) && (prev.heldNotified || held);
    const shouldNotifyHeld = watched && held && !prev.heldNotified && !arrivedAtPlatform;
    const shouldNotifyAtPlatform = watched && arrivedAtPlatform && t.status !== "Cancelled";

    // A plain "Delayed" (held, or not reported leaving) has no new time, so
    // keep the last known delay rather than reading it as 0 - otherwise
    // "Exp 20:55" -> "Delayed" -> "Exp 21:00" would alert at every step.
    const knownDelay = inferDelayMinutes(t);
    const currentDelay =
      knownDelay == null ? (t.status === "Delayed" ? prev.delayMinutes || 0 : 0) : knownDelay;
    const prevDelay = prev.delayMinutes || 0;

    // Only a running train's times count: "Arrived 15:12" isn't a delay.
    const running = t.status === "Delayed" || t.status === "On time";
    const later = currentDelay - prevDelay >= LATER_ALERT_MINUTES;
    // Once it's at the platform, a sooner time after being held isn't news.
    const sooner = prevDelay - currentDelay >= SOONER_ALERT_MINUTES && !(prev.heldNotified && isStanding(t));
    // A plain "Delayed" is news unless they already know it's late, and so is
    // the first time given (or "On time") after being told that.
    const noTime = isPlainDelayed(t);
    const stuck = noTime && !prev.toldLate;
    const timeKnown = prev.toldNoTime && !noTime && !t.atPlatform;
    const cancelledChanged = (t.status === "Cancelled") !== (prev.status === "Cancelled");
    const shouldNotifyStatus =
      watched &&
      !shouldNotifyHeld &&
      !shouldNotifyAtPlatform && // that alert already says it's late
      (cancelledChanged || (running && (later || sooner || stuck || timeKnown)));

    // Platform: notify once it's confirmed ("actual", not the "planned"
    // estimate) - even if the number doesn't change - and any time a confirmed
    // one changes. The "at platform" alert already gives the platform, so skip
    // it then; a delay alert carries the news itself.
    const hasPlatform = !!t.platform && t.platform !== "—";
    const prevHasPlatform = !!prev.platform && prev.platform !== "—";
    const platformValueChanged = prevHasPlatform && hasPlatform && prev.platform !== t.platform;
    const platformNewlyKnown = !prevHasPlatform && hasPlatform;
    const platformConfirmed =
      prevHasPlatform && !!prev.platformEstimated && !t.platformEstimated && hasPlatform;
    const shouldNotifyPlatform =
      watched &&
      !shouldNotifyAtPlatform &&
      hasPlatform &&
      !t.platformEstimated &&
      (platformValueChanged || platformNewlyKnown || platformConfirmed);

    // Another train now gets there first: alert once per train that does,
    // even if it drops in and out of the margin as the times move.
    const faster = fasterTrainThan(t, trainList);
    const fasterKey = faster ? trainKey(faster) : null;
    // The first update with arrival times shows how things already were
    // when the bell was pressed (or the times came back), so it isn't news:
    // a faster train then is remembered without an alert.
    const arrivalsKnown = Boolean(t.arrivalSort);
    const arrivalsNew = arrivalsKnown && !prev.arrivalsKnown;
    const fasterAlerted = [...(prev.fasterAlerted || [])];
    if (arrivalsNew && fasterKey && !fasterAlerted.includes(fasterKey)) fasterAlerted.push(fasterKey);
    const shouldNotifyFaster = watched && fasterKey && !fasterAlerted.includes(fasterKey);

    const confirmationOnly = platformConfirmed && !platformValueChanged;
    const news = shouldNotifyPlatform ? platformNews(t, prev, confirmationOnly) : undefined;
    if (shouldNotifyStatus) {
      sendDesktopNotification(t, prevDelay, news);
    }
    if (shouldNotifyHeld) {
      sendHeldNotification(t, news);
    }
    if (shouldNotifyAtPlatform) {
      sendAtPlatformNotification(t, prev);
    }
    if (shouldNotifyPlatform && !shouldNotifyStatus && !shouldNotifyHeld) {
      sendPlatformNotification(t, prev, confirmationOnly);
    }
    if (shouldNotifyFaster) {
      sendFasterTrainNotification(t, faster);
    }

    // The delay/platform fields record what we last alerted about; the
    // at-platform and faster-train fields always follow the latest update. A
    // platform alert doesn't give the delay, so it leaves that as it was.
    const lateAlert = shouldNotifyStatus || shouldNotifyHeld || shouldNotifyAtPlatform;
    let base = prev;
    if (lateAlert) {
      base = notifySnapshot(t, trainList, { delayMinutes: currentDelay });
    } else if (shouldNotifyPlatform) {
      base = { ...prev, platform: t.platform, platformEstimated: t.platformEstimated };
    }
    notifyMemory.set(idKey, {
      ...base,
      atPlatform: isHere(t),
      heldNotified,
      toldLate: t.status === "Delayed" && (prev.toldLate || lateAlert),
      toldNoTime: lateAlert ? noTime : prev.toldNoTime,
      fasterAlerted: shouldNotifyFaster ? [...fasterAlerted, fasterKey] : fasterAlerted,
      arrivalsKnown,
    });
  });
}

async function toggleWatch(id) {
  const idKey = String(id);

  if (NotifySettings.watchedIds.has(idKey)) {
    NotifySettings.watchedIds.delete(idKey);
  } else {
    NotifySettings.watchedIds.add(idKey);
    // Seed memory with the train's current status/expected instead of
    // clearing it, so the next update only notifies on an actual change
    // (more delayed, less delayed, cancelled, back on time) rather than
    // firing immediately just because we pressed the bell.
    const trains = window.TrainTracker.trains || [];
    const current = trains.find((t) => trainKey(t) === idKey);
    if (current) {
      notifyMemory.set(idKey, notifySnapshot(current, trains));
    } else {
      notifyMemory.delete(idKey);
    }
  }
  sendArrivalNeed();

  // Flip just this train's bell straight away. Rebuilding the whole board
  // here made the tap feel laggy, and waiting on the permission prompt first
  // left the bell unchanged until the prompt was answered.
  const isWatched = NotifySettings.watchedIds.has(idKey);
  boardRows.querySelectorAll(".card").forEach((card) => {
    if (card.dataset.id !== idKey) return;
    const btn = card.querySelector(".notify-toggle");
    if (btn) applyWatchState(btn, isWatched);
  });
  saveNotifyPrefs();

  if (isWatched) {
    await ensurePermission();
  }
}

// --- Notification settings panel wiring ---
const notifySettingsBtn = document.getElementById("notify-settings-btn");
const notifyPanel = document.getElementById("notify-panel");
const notifyPermissionBtn = document.getElementById("notify-permission-btn");

if (notifyPermissionBtn) {
  notifyPermissionBtn.addEventListener("click", () => {
    ensurePermission();
  });
}

if (notifySettingsBtn && notifyPanel) {
  notifySettingsBtn.addEventListener("click", (e) => {
    e.stopPropagation();
    const willOpen = notifyPanel.classList.contains("hidden");
    notifyPanel.classList.toggle("hidden", !willOpen);
    notifySettingsBtn.setAttribute("aria-expanded", willOpen ? "true" : "false");
  });

  document.addEventListener("click", (e) => {
    if (!notifyPanel.classList.contains("hidden") && !notifyPanel.contains(e.target) && e.target !== notifySettingsBtn) {
      notifyPanel.classList.add("hidden");
      notifySettingsBtn.setAttribute("aria-expanded", "false");
    }
  });
}

// Per-row bell taps, delegated so it keeps working as rows re-render
boardRows.addEventListener("click", (e) => {
  const btn = e.target.closest(".notify-toggle");
  if (!btn) return;
  const card = btn.closest(".card");
  if (!card) return;
  toggleWatch(card.dataset.id);
});

refreshPermissionUI();

// --- Operator filter ---
// Lets each viewer hide operators they can't use (e.g. on an operator-only
// ticket). Unlike the route, which is shared by everyone, this is a personal
// view setting: saved in localStorage per from/to route, so hiding Northern
// on one journey doesn't hide it on another. We store the operators to
// *hide*, so an operator that newly turns up on the board shows by default.
const OPERATOR_FILTER_STORAGE_KEY = "train-tracker-hidden-operators";
let operatorRouteKey = null;
let hiddenOperators = new Set();

const filterWrap = document.getElementById("filter-wrap");
const operatorFilterBtn = document.getElementById("operator-filter-btn");
const operatorFilterValue = document.getElementById("operator-filter-value");
const operatorMenu = document.getElementById("operator-menu");
const filterNote = document.getElementById("filter-note");
const filterNoteText = document.getElementById("filter-note-text");
const filterShowAllBtn = document.getElementById("filter-show-all");
const operatorFilterEl = document.getElementById("operator-filter");
const sortToggle = document.getElementById("sort-toggle");

// --- Leaving first / Arriving first ---
// Also a personal view setting saved per route, like the operator filter.
// Defaults to "Leaving first". "Arriving first" reorders the trains on the
// board; any with no known arrival (cancelled, or RTT didn't say) go to the
// bottom in departure order.
const SORT_STORAGE_KEY = "train-tracker-sort-order";
let sortOrder = "dep";

function readSortStore() {
  try {
    const parsed = JSON.parse(localStorage.getItem(SORT_STORAGE_KEY) || "{}");
    return parsed && typeof parsed === "object" ? parsed : {};
  } catch (err) {
    console.warn("Couldn't load sort order:", err);
    return {};
  }
}

function saveSortOrder() {
  if (!operatorRouteKey) return;
  const store = readSortStore();
  store[operatorRouteKey] = sortOrder;
  try {
    localStorage.setItem(SORT_STORAGE_KEY, JSON.stringify(store));
  } catch (err) {
    console.warn("Couldn't save sort order:", err);
  }
}

// arrivalSort is a "YYYY-MM-DDTHH:MM" string from the server, so it sorts
// correctly as text, including past midnight. Array sort is stable, so
// trains arriving at the same time stay in departure order.
function sortTrains(trains) {
  if (sortOrder !== "arr") return trains;
  return trains.slice().sort((a, b) => {
    if (!a.arrivalSort || !b.arrivalSort) return (a.arrivalSort ? 0 : 1) - (b.arrivalSort ? 0 : 1);
    return a.arrivalSort < b.arrivalSort ? -1 : a.arrivalSort > b.arrivalSort ? 1 : 0;
  });
}

// Only a journey (from and to) has arrival times to sort by. They're there
// only while something uses them (see sendArrivalNeed), so this can't wait
// for them to turn up.
function boardCanSortByArrival() {
  const route = window.TrainTracker.dataRoute;
  return Boolean(route && route.to && !route.arrivals);
}

// The server only fetches arrival times for a board while one of its tabs
// uses them: to sort by "Arriving first", or for the alert about a faster
// train to a watched one still on the board. Each tab tells it whenever
// that changes (checked on every update too, as watched trains leave), and
// again on every route_updated, as that's a new route or a new connection.
let arrivalNeedSent = null;
function sendArrivalNeed(force = false) {
  const watchedHere = (window.TrainTracker.trains || [])
    .some((t) => NotifySettings.watchedIds.has(trainKey(t)));
  const on = sortOrder === "arr" || watchedHere;
  if (!force && on === arrivalNeedSent) return;
  arrivalNeedSent = on;
  socket.emit("needs_arrivals", { on });
}

function renderSortToggle() {
  if (!sortToggle) return;
  sortToggle.classList.toggle("hidden", !boardCanSortByArrival());
  sortToggle.querySelectorAll("button").forEach((btn) => {
    btn.setAttribute("aria-pressed", btn.dataset.sort === sortOrder ? "true" : "false");
  });
}

// The bar holds the order toggle and operator dropdown; hide it when neither
// is showing so it doesn't leave an empty gap.
function updateFilterBarVisibility() {
  if (!filterWrap) return;
  const anyShown = [sortToggle, operatorFilterEl, filterNote]
    .some((el) => el && !el.classList.contains("hidden"));
  filterWrap.classList.toggle("hidden", !anyShown);
}

if (sortToggle) {
  sortToggle.addEventListener("click", (e) => {
    const btn = e.target.closest("button[data-sort]");
    if (!btn || btn.dataset.sort === sortOrder) return;
    sortOrder = btn.dataset.sort;
    saveSortOrder();
    sendArrivalNeed();
    renderSortToggle();
    renderBoard();
    if (window.__pipRender) window.__pipRender();
  });
}

function readOperatorFilterStore() {
  try {
    const parsed = JSON.parse(localStorage.getItem(OPERATOR_FILTER_STORAGE_KEY) || "{}");
    return parsed && typeof parsed === "object" ? parsed : {};
  } catch (err) {
    console.warn("Couldn't load operator filter:", err);
    return {};
  }
}

function saveHiddenOperators() {
  if (!operatorRouteKey) return;
  const store = readOperatorFilterStore();
  if (hiddenOperators.size) {
    store[operatorRouteKey] = Array.from(hiddenOperators);
  } else {
    delete store[operatorRouteKey];
  }
  try {
    localStorage.setItem(OPERATOR_FILTER_STORAGE_KEY, JSON.stringify(store));
  } catch (err) {
    console.warn("Couldn't save operator filter:", err);
  }
}

function filterByOperator(trains) {
  if (!hiddenOperators.size) return trains || [];
  return (trains || []).filter((t) => !hiddenOperators.has(t.operatorCode));
}

// Operators on the current board as [code, name] pairs, sorted by name.
// Trains without an operator code are never filtered, so they're not listed.
function boardOperators() {
  const ops = new Map();
  (window.TrainTracker.trains || []).forEach((t) => {
    if (t.operatorCode && !ops.has(t.operatorCode)) {
      ops.set(t.operatorCode, t.operatorName || t.operatorCode);
    }
  });
  return Array.from(ops).sort((a, b) => a[1].localeCompare(b[1]));
}

function setOperatorMenuOpen(open) {
  if (!operatorMenu || !operatorFilterBtn) return;
  operatorMenu.classList.toggle("hidden", !open);
  operatorFilterBtn.setAttribute("aria-expanded", open ? "true" : "false");
}

// Re-draws everything that depends on the filter after it changes.
function applyOperatorFilterChange() {
  saveHiddenOperators();
  rememberFasterTrains();
  renderOperatorFilter();
  renderBoard();
  if (window.__pipRender) window.__pipRender();
}

function operatorOption(label, checked, onChange, operator) {
  const row = document.createElement("label");
  row.className = operator ? "operator-option" : "operator-option operator-option-all";

  const box = document.createElement("input");
  box.type = "checkbox";
  box.checked = checked === true;
  box.indeterminate = checked === "mixed";
  box.addEventListener("change", onChange);
  row.appendChild(box);

  if (operator) {
    const logoSlot = document.createElement("span");
    logoSlot.className = "operator-option-logo";
    // The name is right next to it, so a missing logo shows the code, and
    // screen readers don't need the name twice.
    renderOperatorBadge(logoSlot, operator, { showName: false });
    const img = logoSlot.querySelector("img");
    if (img) img.alt = "";
    row.appendChild(logoSlot);
  }

  const text = document.createElement("span");
  text.textContent = label;
  row.appendChild(text);
  return row;
}

function renderOperatorFilter() {
  if (!filterWrap) return;
  const ops = boardOperators();
  const shownOps = ops.filter(([code]) => !hiddenOperators.has(code));
  const isFiltered = shownOps.length !== ops.length;

  // Nothing to choose between with a single operator - unless it's one
  // they've hidden, or they'd have no way to bring it back.
  const showControl = ops.length > 1 || isFiltered;
  if (operatorFilterEl) operatorFilterEl.classList.toggle("hidden", !showControl);
  if (!showControl) setOperatorMenuOpen(false);
  renderSortToggle();

  if (!isFiltered) {
    operatorFilterValue.textContent = "All";
  } else if (shownOps.length === 0) {
    operatorFilterValue.textContent = "None";
  } else if (shownOps.length === 1) {
    operatorFilterValue.textContent = `${shownOps[0][1]} only`;
  } else {
    operatorFilterValue.textContent = `${shownOps.length} of ${ops.length}`;
  }
  operatorFilterBtn.classList.toggle("filtered", isFiltered);

  const allState = !isFiltered ? true : shownOps.length ? "mixed" : false;
  const options = [
    operatorOption("All operators", allState, () => {
      if (isFiltered) {
        ops.forEach(([code]) => hiddenOperators.delete(code));
      } else {
        ops.forEach(([code]) => hiddenOperators.add(code));
      }
      applyOperatorFilterChange();
    }),
  ];
  ops.forEach(([code, name]) => {
    options.push(
      operatorOption(name, !hiddenOperators.has(code), () => {
        if (hiddenOperators.has(code)) {
          hiddenOperators.delete(code);
        } else {
          hiddenOperators.add(code);
        }
        applyOperatorFilterChange();
      }, { operatorCode: code, operatorName: name })
    );
  });
  operatorMenu.replaceChildren(...options);

  const trains = window.TrainTracker.trains || [];
  const hiddenCount = trains.length - filterByOperator(trains).length;
  filterNote.classList.toggle("hidden", hiddenCount === 0);
  filterNoteText.textContent = `${hiddenCount} train${hiddenCount === 1 ? "" : "s"} hidden ·`;
  updateFilterBarVisibility();
}

if (filterWrap && operatorFilterBtn && operatorMenu) {
  operatorFilterBtn.addEventListener("click", (e) => {
    e.stopPropagation();
    setOperatorMenuOpen(operatorMenu.classList.contains("hidden"));
  });

  document.addEventListener("click", (e) => {
    // composedPath() rather than contains(): ticking an option rebuilds the
    // menu, which can detach the clicked element before this runs.
    const path = e.composedPath();
    if (!operatorMenu.classList.contains("hidden") && !path.includes(operatorMenu)
        && !path.includes(operatorFilterBtn)) {
      setOperatorMenuOpen(false);
    }
  });

  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && !operatorMenu.classList.contains("hidden")) {
      setOperatorMenuOpen(false);
      operatorFilterBtn.focus();
    }
  });

  filterShowAllBtn.addEventListener("click", () => {
    hiddenOperators.clear();
    applyOperatorFilterChange();
  });

  // Each route has its own filter.
  socket.on("route_updated", (route) => {
    const key = `${(route && route.from) || ""}>${(route && route.to) || ""}${route && route.arrivals ? ">arrivals" : ""}`;
    if (key === operatorRouteKey) return;
    operatorRouteKey = key;
    const saved = readOperatorFilterStore()[key];
    hiddenOperators = new Set(Array.isArray(saved) ? saved : []);
    sortOrder = readSortStore()[key] === "arr" ? "arr" : "dep";
    setOperatorMenuOpen(false);
    renderOperatorFilter();
    renderBoard();
    if (window.__pipRender) window.__pipRender();
  });

  window.TrainTracker.onUpdate(renderOperatorFilter);
}

// --- Station autocomplete + live from/to route selection ---
let allStops = [];
// Whether the form (and so the next board) is for arrivals.
let arrivalsMode = false;

// The last few boards looked at, newest first, offered when someone clicks
// into the first station box: journeys between two stations, and single
// stations. Departures and arrivals each have their own. One more of each
// is kept than is shown, as the board on screen is left out.
const RECENT_STORAGE_KEY = "train-tracker-recent";
const RECENT_SHOWN = 3;
const RECENT_KEPT = RECENT_SHOWN + 1;

function isJourney(route) {
  return Boolean(route.from && route.to);
}

function recentBoards(arrivals) {
  try {
    const saved = JSON.parse(localStorage.getItem(RECENT_STORAGE_KEY) || "{}");
    const list = saved[arrivals ? "arrivals" : "departures"];
    return Array.isArray(list) ? list.filter((r) => r && (arrivals ? r.to : r.from)) : [];
  } catch (err) {
    return [];
  }
}

function rememberBoard(route) {
  const board = {
    ...routeCodesOf(route),
    fromName: route.from_description || route.from || "",
    toName: route.to_description || route.to || "",
  };
  const lists = { departures: recentBoards(false), arrivals: recentBoards(true) };
  const kind = route.arrivals ? "arrivals" : "departures";
  const all = [board, ...lists[kind].filter((r) => !sameRoute(r, board))];
  lists[kind] = [
    ...all.filter(isJourney).slice(0, RECENT_KEPT),
    ...all.filter((r) => !isJourney(r)).slice(0, RECENT_KEPT),
  ];
  try {
    localStorage.setItem(RECENT_STORAGE_KEY, JSON.stringify(lists));
  } catch (err) {
    console.warn("Couldn't save recent searches:", err);
  }
}

async function loadStops() {
  try {
    const res = await fetch("/api/stops");
    const data = await res.json();
    allStops = data.stops || [];
  } catch (err) {
    console.error("Failed to load station list:", err);
  }
}

// renderEmpty(list) fills the list for an empty box and returns whether it
// added anything (used for recent searches).
function setupAutocomplete(inputId, codeInputId, listId, renderEmpty = null) {
  const input = document.getElementById(inputId);
  const codeInput = document.getElementById(codeInputId);
  const list = document.getElementById(listId);

  // Scores how well a stop matches the typed query, lower is better. Plain
  // substring matching (the old behaviour) left results in whatever order
  // allStops happened to be in - alphabetical by description - so typing
  // "ear" showed "Bearley" above "Earley" even though "EAR" is Earley's
  // exact short code. Ranking by match quality first fixes that.
  function matchScore(stop, q) {
    const name = stop.description.toLowerCase();
    const code = stop.shortCode.toLowerCase();

    if (code === q) return 0; // exact short code, e.g. "ear" -> EAR
    if (name.startsWith(q)) return 1; // name starts with query
    if (code.startsWith(q)) return 2; // code starts with query
    if (name.includes(` ${q}`)) return 3; // query starts a later word
    if (name.includes(q) || code.includes(q)) return 4; // buried anywhere else
    return -1; // no match
  }

  function renderSuggestions(query) {
    list.innerHTML = "";
    const q = query.trim().toLowerCase();
    // Recent routes are wider than a station name, so their list gets
    // to grow past the box (see .suggestions.recent).
    list.classList.remove("recent");
    if (!q) {
      const shown = Boolean(renderEmpty && renderEmpty(list));
      list.classList.toggle("recent", shown);
      list.classList.toggle("open", shown);
      return;
    }

    const matches = allStops
      .map((s) => ({ stop: s, score: matchScore(s, q) }))
      .filter((m) => m.score !== -1)
      .sort((a, b) => a.score - b.score || a.stop.description.localeCompare(b.stop.description))
      .slice(0, 8)
      .map((m) => m.stop);

    if (matches.length === 0) {
      list.classList.remove("open");
      return;
    }

    matches.forEach((s) => {
      const li = document.createElement("li");
      li.textContent = `${s.description} (${s.shortCode})`;
      // mousedown fires before the input's blur, so the click registers
      // before we hide the suggestion list on blur
      li.addEventListener("mousedown", (e) => {
        e.preventDefault();
        input.value = s.description;
        codeInput.value = s.shortCode;
        list.classList.remove("open");
      });
      list.appendChild(li);
    });

    list.classList.add("open");
  }

  input.addEventListener("input", () => {
    codeInput.value = "";
    renderSuggestions(input.value);
  });

  // With a station already picked, treat the box as empty: matches for the
  // name that's there are no use until it's being changed.
  input.addEventListener("focus", () => {
    renderSuggestions(codeInput.value ? "" : input.value);
  });

  input.addEventListener("blur", () => {
    setTimeout(() => list.classList.remove("open"), 100);
  });

  return { input, codeInput };
}

// Recent journeys, then recent stations - or for arrivals, just stations.
// Picking one fills in the form and shows it straight away.
function renderRecentBoards(list) {
  const onScreen = window.TrainTracker.dataRoute;
  const recent = recentBoards(arrivalsMode).filter((r) => !sameRoute(r, onScreen));

  const pick = (r) => {
    const ends = [[r.from, r.fromName], [r.to, r.toName]];
    if (arrivalsMode) ends.reverse();
    [fromField, toField].forEach((field, i) => {
      [field.codeInput.value, field.input.value] = ends[i];
    });
    list.classList.remove("open");
    document.activeElement.blur();
    routeForm.requestSubmit();
  };

  const addSection = (title, boards) => {
    if (boards.length === 0) return;
    const heading = document.createElement("li");
    heading.className = "suggestions-heading";
    heading.textContent = title;
    // Clicking the heading shouldn't close the list.
    heading.addEventListener("mousedown", (e) => e.preventDefault());
    list.appendChild(heading);
    boards.slice(0, RECENT_SHOWN).forEach((r) => {
      const li = document.createElement("li");
      li.className = "suggestion-route";
      li.textContent = [r.fromName, r.toName].filter(Boolean).join(" → ");
      li.addEventListener("mousedown", (e) => {
        e.preventDefault();
        pick(r);
      });
      list.appendChild(li);
    });
  };

  if (!arrivalsMode) addSection("Recent journeys", recent.filter(isJourney));
  addSection("Recent stations", recent.filter((r) => !isJourney(r)));
  return list.children.length > 0;
}

const fromField = setupAutocomplete("from-input", "from-code", "from-suggestions", renderRecentBoards);
const toField = setupAutocomplete("to-input", "to-code", "to-suggestions");

document.getElementById("swap-btn").addEventListener("click", () => {
  const fromVal = fromField.input.value;
  const fromCode = fromField.codeInput.value;
  fromField.input.value = toField.input.value;
  fromField.codeInput.value = toField.codeInput.value;
  toField.input.value = fromVal;
  toField.codeInput.value = fromCode;
});

// --- Departures / Arrivals ---
// The first box is always the board's own station: "From" for departures,
// "Arriving at" for arrivals. The second is the other end of the journey,
// and can be left blank for anywhere.
const boardToggle = document.getElementById("board-toggle");

function showPressedTab() {
  const tab = window.Journey.active ? "jny" : arrivalsMode ? "arr" : "dep";
  boardToggle.querySelectorAll("button").forEach((btn) => {
    btn.setAttribute("aria-pressed", String(btn.dataset.board === tab));
  });
}

function setArrivalsMode(on) {
  arrivalsMode = on;
  showPressedTab();
  document.getElementById("from-label").textContent = on ? "Arriving at" : "From";
  document.getElementById("to-label").textContent = on ? "From" : "To";
  document.getElementById("update-btn").textContent = on ? "Show arrivals" : "Show departures";
  // The switch itself turns the board round, so there's nothing to swap.
  document.getElementById("swap-btn").classList.toggle("hidden", on);
}

// Turns the form round for the other board. With both ends filled in the
// boxes swap, so York to Leeds is still York to Leeds, seen arriving. With
// just the one station it stays put: York's departures become its arrivals.
function flipBoard() {
  if (toField.codeInput.value) {
    ["input", "codeInput"].forEach((part) => {
      [fromField[part].value, toField[part].value] = [toField[part].value, fromField[part].value];
    });
  }
  setArrivalsMode(!arrivalsMode);
}

// Shows the other board straight away, if there's a station to show.
boardToggle.addEventListener("click", (e) => {
  const btn = e.target.closest("button[data-board]");
  if (!btn || btn.getAttribute("aria-pressed") === "true") return;
  routeError.classList.add("hidden");
  if (btn.dataset.board === "jny") {
    window.Journey.open();
    return;
  }
  const wasJourney = window.Journey.active;
  if (wasJourney) window.Journey.close();
  if ((btn.dataset.board === "arr") !== arrivalsMode) flipBoard();
  if (fromField.codeInput.value) {
    routeForm.requestSubmit();
  } else {
    if (wasJourney) window.TrainTracker.noRoute = true;
    refreshViews();
  }
});

const routeForm = document.getElementById("route-form");
const routeError = document.getElementById("route-error");
const routeSubtitle = document.getElementById("route-subtitle");

routeForm.addEventListener("submit", (e) => {
  e.preventDefault();
  routeError.classList.add("hidden");

  const station = { code: fromField.codeInput.value, name: fromField.input.value };
  const other = { code: toField.codeInput.value, name: toField.input.value };

  // The second box can be left blank, for anywhere - but something typed
  // there and not picked is a mistake, not a blank.
  const otherUnpicked = !other.code && other.name.trim();
  if (!station.code || otherUnpicked) {
    const label = (id) => document.getElementById(id).textContent;
    routeError.textContent = otherUnpicked
      ? `Pick a "${label("to-label")}" station from the suggestions, or clear it to see all ${arrivalsMode ? "arrivals" : "departures"}.`
      : `Pick a "${label("from-label")}" station from the suggestions.`;
    routeError.classList.remove("hidden");
    return;
  }
  if (station.code === other.code) {
    routeError.textContent = "Those are the same station. Pick two different ones.";
    routeError.classList.remove("hidden");
    return;
  }

  const [from, to] = arrivalsMode ? [other, station] : [station, other];
  const route = routeCodesOf({ from: from.code, to: to.code, arrivals: arrivalsMode });
  socket.emit("set_route", {
    ...route,
    fromDescription: from.code ? from.name : "",
    toDescription: to.code ? to.name : "",
  });
  window.TrainTracker.pendingRoute = route;
  refreshViews();
});

// Just the parts that say which board it is, as the server sends them back
// with every update.
function routeCodesOf(route) {
  const codes = { from: route.from || "", to: route.to || "" };
  if (route.arrivals) codes.arrivals = true;
  return codes;
}

socket.on("no_route", () => {
  // First visit, or the remembered route is no longer valid: start blank.
  const tracker = window.TrainTracker;
  tracker.noRoute = true;
  tracker.pendingRoute = null;
  tracker.dataRoute = null;
  try {
    sessionStorage.removeItem(ROUTE_STORAGE_KEY);
  } catch (err) {
    /* nothing saved to clear */
  }
  routeSubtitle.textContent = "";
  routeSubtitle.classList.add("hidden");
  tracker.setTrains([]);
});

socket.on("route_updated", (route) => {
  window.TrainTracker.noRoute = false;
  routeSubtitle.classList.remove("hidden");
  // The server has put this tab on a route (on connecting, or after a
  // route change): show the skeleton until its departures arrive, unless
  // the departures already on screen are this route's (e.g. a reconnect).
  const tracker = window.TrainTracker;
  const routeCodes = routeCodesOf(route);
  if (!tracker.dataRoute || !sameRoute(tracker.dataRoute, routeCodes)) {
    tracker.pendingRoute = routeCodes;
    refreshViews();
    rememberBoard(route);
  }
  saveRoute(routeCodes);

  const fromDesc = route.from_description || route.from;
  const toDesc = route.to_description || route.to;
  routeSubtitle.textContent = [fromDesc, toDesc].filter(Boolean).join(" → ");
  setArrivalsMode(Boolean(route.arrivals));
  window.TrainTracker.currentRoute = {
    ...routeCodes,
    fromDescription: fromDesc,
    toDescription: toDesc,
  };

  // Keep the form showing the route on the board - but don't stomp on a
  // field the user is typing a new search into, or what they were about to
  // select would be wiped out.
  const show = (field, code, name) => {
    if (document.activeElement === field.input) return;
    if (name || !code) field.input.value = name || "";
    field.codeInput.value = code || "";
  };
  const ends = [[route.from, route.from_description], [route.to, route.to_description]];
  if (route.arrivals) ends.reverse();
  show(fromField, ...ends[0]);
  show(toField, ...ends[1]);
});

socket.on("route_error", (err) => {
  const tracker = window.TrainTracker;
  tracker.pendingRoute = null;
  // Back to the board still on screen.
  if (tracker.dataRoute && Boolean(tracker.dataRoute.arrivals) !== arrivalsMode) flipBoard();
  refreshViews();
  routeError.textContent = (err && err.message) || "Couldn't update the route.";
  routeError.classList.remove("hidden");
});

// Registered after the other route_updated handlers, so the route's own
// sort order has been loaded by the time it's sent.
socket.on("route_updated", () => sendArrivalNeed(true));
window.TrainTracker.onUpdate(() => sendArrivalNeed());

loadStops();

// Replaced by journey.js, which loads next.
window.Journey = window.Journey || { active: Boolean(savedJourney().active) };

// Expose the render function for pip.js to reuse
window.renderTrainsInto = renderTrains;
