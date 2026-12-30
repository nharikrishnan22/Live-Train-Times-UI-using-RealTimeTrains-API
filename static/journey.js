// journey.js - the Journey tab: a journey with changes, tracked train by train.
// The server picks the trains and works out each change (see journeys.py); this
// draws them with the same parts as the boards in app.js, which loads first.
(() => {
  const formEl = document.getElementById("journey-form");
  const rowsEl = document.getElementById("journey-rows");
  const addBtn = document.getElementById("journey-add");
  const errorEl = document.getElementById("journey-error");
  const resultEl = document.getElementById("journey");
  const MAX_CHANGES = Number(formEl.dataset.maxChanges);
  const DEFAULT_CHANGE_MINUTES = 5;
  const WARNING_SVG = `<svg class="journey-warning" viewBox="0 0 24 24" fill="none" aria-hidden="true">
    <path d="M12 4 2.8 20h18.4L12 4Z" stroke="currentColor" stroke-width="2" stroke-linejoin="round"/>
    <path d="M12 10v4.5M12 17v.3" stroke="currentColor" stroke-width="2" stroke-linecap="round"/></svg>`;

  const saved = savedJourney();
  // What's in the form: a station is {code, name}, blank until one's picked.
  // "out" is where the next train leaves from, if it isn't where they arrive.
  let form = saved.form || null;
  // The journey last asked for, to ask again on a reconnect.
  let asked = saved.asked || null;
  let bell = Boolean(saved.bell);
  let latest = null; // the server's last journey_update
  let loading = false;
  const openStops = new Set(); // trains with their stops showing
  const changeMemory = new Map(); // what's been alerted about each change

  const blank = () => ({ code: "", name: "" });
  const el = (tag, className, text) => {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  };
  const button = (className, text, data = {}) => {
    const node = el("button", className, text);
    node.type = "button";
    Object.assign(node.dataset, data);
    return node;
  };
  // "1h 58m"
  const duration = (minutes) => {
    const hours = Math.floor(minutes / 60);
    return [hours && `${hours}h`, (minutes % 60 || !hours) && `${minutes % 60}m`].filter(Boolean).join(" ");
  };

  // "Wednesday 30 December", from "2026-12-30". At midday, so it's that day
  // whatever the browser's timezone does with it.
  const longDate = (iso) => new Date(`${iso}T12:00`)
    .toLocaleDateString("en-GB", { weekday: "long", day: "numeric", month: "long" }).replace(",", "");

  function save() {
    try {
      sessionStorage.setItem(JOURNEY_STORAGE_KEY, JSON.stringify({ active: Journey.active, form, asked, bell }));
    } catch (err) {
      console.warn("Couldn't save the journey:", err);
    }
  }

  // --- The form ---
  function newForm() {
    const route = window.TrainTracker.currentRoute || {};
    const now = new Date();
    return {
      stations: [
        { code: route.from || "", name: (route.from && route.fromDescription) || "" },
        { code: route.to || "", name: (route.to && route.toDescription) || "" },
      ],
      out: [],
      min: [],
      day: "today",
      leaving: `${String(now.getHours()).padStart(2, "0")}:${String(now.getMinutes()).padStart(2, "0")}`,
    };
  }

  function field(id, labelText, className = "") {
    const wrap = el("div", `route-field ${className}`.trim());
    const label = el("label", "", labelText);
    label.htmlFor = id;
    const input = el("input");
    input.id = id;
    wrap.append(label, input);
    return { wrap, input };
  }

  function stationField(id, labelText, station) {
    const { wrap, input } = field(id, labelText);
    input.type = "text";
    input.value = station.name;
    const code = el("input");
    code.type = "hidden";
    code.id = `${id}-code`;
    code.value = station.code;
    const list = el("ul", "suggestions");
    list.id = `${id}-suggestions`;
    wrap.append(code, list);
    return wrap;
  }

  function dayField() {
    const wrap = el("div", "route-field journey-small");
    const label = el("label", "", "Leaving");
    const select = el("select");
    select.id = label.htmlFor = "journey-day";
    select.append(new Option("Today", "today"), new Option("Tomorrow", "tomorrow"));
    select.value = form.day === "tomorrow" ? "tomorrow" : "today";
    wrap.append(label, select);
    return wrap;
  }

  function removeButton(label, data) {
    const btn = button("journey-remove", "✕", data);
    btn.setAttribute("aria-label", label);
    return btn;
  }

  function renderForm() {
    const last = form.stations.length - 1;
    rowsEl.replaceChildren();
    const fields = [];
    form.stations.forEach((station, i) => {
      const via = i > 0 && i < last;
      const row = el("div", "journey-row");
      fields.push(`journey-station-${i}`);
      row.append(stationField(`journey-station-${i}`, via ? "Change at" : i ? "To" : "From", station));
      if (i === 0) {
        row.classList.add("journey-first-row");
        const { wrap, input } = field("journey-leaving", "Time", "journey-small");
        input.type = "time";
        input.value = form.leaving;
        row.append(dayField(), wrap);
      }
      rowsEl.append(row);
      if (!via) return;

      const { wrap, input } = field(`journey-min-${i}`, "Min. minutes", "journey-small");
      Object.assign(input, { type: "number", min: 1, max: 240, value: form.min[i - 1] });
      row.append(wrap, removeButton("Remove this change", { removeChange: i }));
      if (form.out[i - 1]) {
        const outRow = el("div", "journey-row");
        fields.push(`journey-out-${i}`);
        outRow.append(stationField(`journey-out-${i}`, "Then leave from", form.out[i - 1]),
          removeButton("Leave from the same station", { sameStation: i }));
        rowsEl.append(outRow);
      } else {
        rowsEl.append(button("journey-link journey-other", "Leave from a different station", { otherStation: i }));
      }
    });
    fields.forEach((id) => setupAutocomplete(id, `${id}-code`, `${id}-suggestions`));
    addBtn.classList.toggle("hidden", last - 1 >= MAX_CHANGES);
  }

  // Takes what's been typed into `form`.
  function readForm() {
    const value = (id) => document.getElementById(id).value;
    const station = (id) => ({ code: value(`${id}-code`), name: value(id) });
    form.stations = form.stations.map((_, i) => station(`journey-station-${i}`));
    form.out = form.out.map((out, i) => out && station(`journey-out-${i + 1}`));
    form.min = form.min.map((_, i) => value(`journey-min-${i + 1}`));
    form.day = value("journey-day");
    form.leaving = value("journey-leaving");
  }

  function formProblem() {
    const unpicked = [...rowsEl.querySelectorAll('input[type="hidden"]')].find((input) => !input.value);
    if (unpicked) {
      const label = unpicked.parentElement.querySelector("label").textContent;
      return `Pick a "${label}" station from the suggestions${label === "Change at" ? ", or remove the change" : ""}.`;
    }
    if (!form.leaving) return "Enter a leaving time.";
    const noMinutes = form.min.findIndex((min) => !(Number(min) >= 1));
    if (noMinutes === -1) return "";
    const out = form.out[noMinutes];
    return out
      ? `Enter how many minutes you need to get from ${form.stations[noMinutes + 1].name} to ${out.name}.`
      : "Enter how many minutes you need to change.";
  }

  function showError(message) {
    errorEl.textContent = message || "";
    errorEl.classList.toggle("hidden", !message);
  }

  formEl.addEventListener("submit", (e) => {
    e.preventDefault();
    readForm();
    const problem = formProblem();
    showError(problem);
    save();
    if (problem) return;
    asked = {
      stations: form.stations.map((s) => s.code),
      out: form.out.map((s) => s && s.code),
      min: form.min.map(Number),
      day: form.day,
      leaving: form.leaving,
    };
    latest = null;
    openStops.clear();
    changeMemory.clear();
    ask();
  });

  formEl.addEventListener("click", (e) => {
    const btn = e.target.closest("button");
    if (!btn || btn.type === "submit") return;
    readForm();
    let focus = null;
    if (btn === addBtn) {
      form.stations.splice(-1, 0, blank());
      form.out.push(null);
      form.min.push(String(DEFAULT_CHANGE_MINUTES));
      focus = `journey-station-${form.stations.length - 2}`;
    } else if (btn.dataset.removeChange) {
      const i = Number(btn.dataset.removeChange);
      form.stations.splice(i, 1);
      form.out.splice(i - 1, 1);
      form.min.splice(i - 1, 1);
    } else if (btn.dataset.otherStation) {
      const i = Number(btn.dataset.otherStation);
      form.out[i - 1] = blank();
      // Only they know how long it takes them to get across.
      form.min[i - 1] = "";
      focus = `journey-out-${i}`;
    } else if (btn.dataset.sameStation) {
      const i = Number(btn.dataset.sameStation);
      form.out[i - 1] = null;
      form.min[i - 1] = String(DEFAULT_CHANGE_MINUTES);
    }
    renderForm();
    if (focus) document.getElementById(focus).focus();
    save();
  });

  // --- Asking the server ---
  function ask() {
    save();
    loading = !latest;
    if (socket.connected) socket.emit("track_journey", asked);
    render();
  }

  socket.on("connect", () => {
    if (Journey.active && asked) ask();
  });

  socket.on("journey_update", (data) => {
    if (!Journey.active) return;
    updateFeedErrorBanner(data.error || null, data.retryAfter ?? null, data.retryTotal ?? null);
    if (!data.legs.length) return; // still loading; the banner says why
    loading = false;
    latest = data;
    asked = { ...asked, leavingAt: data.request.leavingAt, picks: data.legs.map((leg) => leg.uniqueIdentity) };
    save();
    checkAlerts();
    render();
  });

  socket.on("journey_error", (data) => {
    if (!Journey.active) return;
    loading = false;
    showError((data && data.message) || "Couldn't track that journey.");
    if (!latest) asked = null;
    save();
    render();
  });

  // --- Drawing the journey ---
  // A train that no longer runs between the two stations has no stops there.
  const pointsOf = (leg) => (leg.points.length ? [...leg.points] : [[leg.from, leg.time], [leg.to, leg.arrival]]
    .map(([station, time]) => ({ station, time, status: "cancelled", platform: "—" })));

  function endPoint(point) {
    const li = buildCallingPointLi(point);
    li.classList.add("journey-end");
    if (point.platform && point.platform !== "—") {
      li.querySelector(".calling-point-station-container")
        .append(el("div", "card-plat", `${point.platformEstimated ? "Est. " : ""}${point.platform}`));
    }
    return li;
  }

  function legStatus(leg) {
    const status = el("div", "card-status");
    const operator = el("span", "card-operator");
    renderOperatorBadge(operator, leg);
    status.append(operator);
    if (leg.status !== "Timetabled") status.append(el("span", `status-pill ${statusClass(leg.status)}`, leg.expected));
    return status;
  }

  function legIcon(leg) {
    const icon = el("div", "card-icon");
    icon.innerHTML = iconSvgFor(leg);
    return icon;
  }

  // Whether a train's stops are showing.
  const isOpen = (leg) => openStops.has(leg.uniqueIdentity)
    && (leg.points.length > 2 || leg.before.length > 0 || leg.after.length > 0);

  const isReached = (point) => ["departed", "arrived"].includes(point.status) || point.atPlatform || point.hasArrived;

  function buildLeg(leg, i) {
    const section = el("section", "journey-leg");
    const head = el("div", "journey-head");
    const dest = el("div", "card-dest", leg.destination);
    dest.prepend(el("span", "card-from", "to "));
    head.append(legIcon(leg), dest, legStatus(leg));

    const open = isOpen(leg);
    // The line covers every stop once they're showing, otherwise just theirs.
    let points = pointsOf(leg);
    let [before, after] = open ? [leg.before, leg.after] : [[], []];
    // The line places the train by clock times alone, so without this one for
    // tomorrow could look like it's on its way. One that's been recorded at an
    // earlier stop is on its way, so it's placed if that stop is showing.
    if (leg.upcoming && !before.some(isReached)) {
      [before, points, after] = [before, points, after].map((part) => part.map((p) => ({ ...p, noClock: true })));
    }
    const between = points.slice(1, -1);
    const list = el("ul", `calling-points${open ? "" : " journey-collapsed"}`);

    // Marked as "empty" so applyProgressLineColor gives it no dot.
    const middle = el("li", "calling-point journey-middle calling-points-empty");
    middle.append(el("div", "calling-point-times", duration(leg.minutes)));
    const controls = el("div", "journey-controls");
    const about = el("span", "journey-about");
    controls.append(about);
    if (!between.length) about.append(el("span", "", "This train is direct"));
    if (between.length || leg.before.length || leg.after.length) {
      const stops = button("journey-link", `${open ? "Hide" : "View"} stops`, { stops: leg.uniqueIdentity });
      stops.setAttribute("aria-expanded", String(open));
      about.append(stops);
    }
    const pick = el("span", "journey-pick");
    [["Earlier", -1, leg.canEarlier], ["Later", 1, leg.canLater]].forEach(([text, by, can]) => {
      const btn = button("journey-link", text, { leg: i, by });
      btn.disabled = !can;
      pick.append(btn);
    });
    controls.append(pick);
    middle.append(controls);
    // Stops that aren't showing are placed here, as in a closed group.
    if (!open && between.length) middle._points = between;

    const drawLine = () => applyProgressLineColor(list, [...before, ...points, ...after], before.length,
      leg.atPlatform, leg.atPlatform && leg.status === "Delayed");
    // Stops outside their part of the trip stay in a group until it's tapped,
    // as on the boards.
    const addGroup = (group) => appendCollapsedGroup(list, group, {
      forceCollapse: true, onToggle: drawLine, stateKey: groupStateKey(leg.uniqueIdentity, "journey", group),
    });
    addGroup(before);
    list.append(endPoint(points[0]), middle);
    if (open) list.append(...between.map(buildCallingPointLi));
    list.append(endPoint(points[points.length - 1]));
    addGroup(after);
    section.append(head, list);
    drawLine();
    return section;
  }

  function changeTitle(change, i) {
    if (change.cancelled) return `The ${latest.legs[i].time} is cancelled`;
    if (change.state === "waits") return "Depends on the change before";
    if (change.state === "missed") return "Not enough time to change";
    return `${duration(change.gap)} transfer time`;
  }

  // The two stations of a change they have to make their own way between.
  const isAcross = (i) => i > 0 && Boolean(latest.request.out[i - 1]);

  function changeDetail(change, i) {
    if (change.cancelled || change.state === "waits") return "";
    const [arriving, leaving] = [latest.legs[i - 1], latest.legs[i]];
    if (change.state !== "missed") return isAcross(i) ? `Make your own way to ${leaving.from}` : "";
    return change.gap > 0
      ? `${duration(change.gap)} to get to ${leaving.from}`
      : `You'd arrive ${arriving.arrival}, ${change.gap === 0 ? "as" : "after"} the ${leaving.leaves} leaves`;
  }

  function buildChange(change, i) {
    // The dotted line joins where they get off to where they get on, so it's
    // left out when other stops are showing in between.
    const [arriving, leaving] = [latest.legs[i - 1], latest.legs[i]];
    const apart = i > 0 && ((isOpen(arriving) && arriving.after.length > 0) || (isOpen(leaving) && leaving.before.length > 0));
    const row = el("div", `journey-change journey-${change.state}${i ? "" : " journey-first"}${apart ? " journey-apart" : ""}`);
    const title = el("div", "journey-title");
    if (change.state === "short" || change.state === "missed") title.innerHTML = WARNING_SVG;
    title.append(el("span", "", changeTitle(change, i)));
    row.append(title);
    const detail = changeDetail(change, i);
    if (detail) row.append(el("div", "journey-detail", detail));
    if (change.state === "missed") {
      const next = el("div", "journey-next");
      if (change.next) {
        const text = el("span", "", "Next: ");
        text.append(el("b", "", change.next.time), `, reaching ${change.next.to} at `, el("b", "", change.next.arrival));
        next.append(text, button("update-btn", "Use this train", { leg: i, by: 0 }));
      } else {
        next.append(el("span", "", "No later train found in the next few hours."));
      }
      row.append(next);
    }
    return row;
  }

  function render() {
    if (!Journey.active) return;
    routeSubtitle.textContent = latest
      ? latest.legs.flatMap((leg) => [leg.from, leg.to]).filter((name, i, all) => name !== all[i - 1]).join(" → ") : "";
    routeSubtitle.classList.toggle("hidden", !latest);
    resultEl.setAttribute("aria-busy", String(loading));
    resultEl.replaceChildren();
    if (loading) {
      renderSkeletonCards(resultEl);
    } else if (latest) {
      const count = latest.legs.length - 1;
      const changes = count ? `${count} change${count > 1 ? "s" : ""}` : "Direct";
      const summary = el("div", "journey-summary");
      const bellBtn = button("notify-toggle", undefined, { bell: "1" });
      bellBtn.innerHTML = rowTemplate.content.querySelector(".notify-toggle").innerHTML;
      applyWatchState(bellBtn, bell);
      bellBtn.title = bell ? "Notifications on for this journey — tap to turn off" : "Notify me about this journey";
      bellBtn.setAttribute("aria-label", "Notifications for this journey");
      const about = el("div");
      about.append(el("p", "journey-date", longDate(latest.date)),
        el("p", "", [latest.minutes && duration(latest.minutes), changes].filter(Boolean).join(" · ")));
      summary.append(about, bellBtn);
      const card = el("div", "journey-card");
      resultEl.append(summary, card);
      latest.legs.forEach((leg, i) => {
        if (latest.changes[i]) card.append(buildChange(latest.changes[i], i));
        card.append(buildLeg(leg, i));
      });
    }
    if (window.__pipRender) window.__pipRender();
  }

  resultEl.addEventListener("click", (e) => {
    const btn = e.target.closest("button");
    if (!btn) return;
    if (btn.dataset.stops) {
      const id = btn.dataset.stops;
      if (!openStops.delete(id)) openStops.add(id);
      render();
    } else if (btn.dataset.bell) {
      toggleBell();
    } else if (btn.dataset.leg) {
      showError("");
      // Until the answer comes back and it's drawn again.
      resultEl.querySelectorAll("button[data-leg]").forEach((other) => { other.disabled = true; });
      socket.emit("change_journey", { leg: Number(btn.dataset.leg), by: Number(btn.dataset.by) });
    }
  });

  // --- Alerts ---
  // Each train still to be caught is watched like one with its bell on, plus
  // the changes between them.
  const trainsToCatch = () => latest.legs.filter((leg) => !leg.departed);

  function toggleBell() {
    bell = !bell;
    if (bell) {
      // As things are now, so only what changes from here is alerted.
      const trains = trainsToCatch();
      trains.forEach((t) => notifyMemory.set(trainKey(t), notifySnapshot(t, trains)));
      changeMemory.clear();
      checkChanges();
      ensurePermission();
    }
    save();
    render();
  }

  function checkAlerts() {
    checkWatchedTrains(trainsToCatch(), () => bell);
    checkChanges();
  }

  function checkChanges() {
    latest.changes.forEach((change, i) => {
      if (!i || !change || change.state === "waits") return;
      const [arriving, leaving] = [latest.legs[i - 1], latest.legs[i]];
      const key = `${arriving.uniqueIdentity}>${leaving.uniqueIdentity}`;
      const prev = changeMemory.get(key);
      // Once short, always "told": the gap can hover around their minimum.
      const now = { state: change.state, toldShort: change.state !== "ok" || Boolean(prev && prev.toldShort) };
      changeMemory.set(key, now);
      // The first look isn't news, and a cancelled train has its own alert.
      if (!bell || !prev || prev.state === change.state || change.cancelled) return;
      const send = (title, body) => showNotification(title, body, `journey-change-${key}`);
      if (change.state === "missed") {
        send(`You'll miss your change at ${arriving.to}`,
          change.next ? `Next train is the ${change.next.time}, reaching ${change.next.to} at ${change.next.arrival}.` : "No later train found.");
      } else if (prev.state === "missed") {
        send(`You can make your change at ${arriving.to}`, `${change.gap} min for the ${leaving.time}.`);
      } else if (change.state === "short" && !prev.toldShort) {
        send(`Short change at ${arriving.to}`, `${change.gap} min for the ${leaving.time}, less than your ${latest.request.min[i - 1]}.`);
      }
    });
  }

  // --- Mini player: the train they're on or waiting for, and the next change ---
  function renderPip(container) {
    container.replaceChildren();
    if (loading) {
      renderSkeletonCards(container);
      return;
    }
    if (!latest) {
      container.append(el("p", "pip-empty", "No journey yet."));
      return;
    }
    const unfinished = latest.legs.findIndex((leg) => !leg.arrived);
    const i = unfinished === -1 ? latest.legs.length - 1 : unfinished;
    const leg = latest.legs[i];
    const card = el("div", "card");
    const main = el("div", "card-main");
    main.append(el("div", "card-time", leg.time), el("div", "card-dest", leg.destination),
      el("div", "card-plat", `${leg.platformEstimated ? "Est. " : ""}${leg.platform}`));
    card.append(legIcon(leg), main, legStatus(leg));
    container.append(card);
    const change = latest.changes[i + 1];
    if (!change) return;
    const next = latest.legs[i + 1];
    const row = el("div", `journey-pip-change journey-${change.state}`);
    row.append(el("span", "", `${leg.to} ${leg.arrival} → ${isAcross(i + 1) ? `${next.from} ` : ""}${next.time}`));
    const title = el("span", "journey-title");
    if (change.state === "short" || change.state === "missed") title.innerHTML = WARNING_SVG;
    title.append(change.cancelled ? "Cancelled" : change.state === "missed" ? "Too late" : change.gap == null ? "" : `${change.gap} min`);
    row.append(title);
    container.append(row);
  }

  // --- Switching tabs ---
  function show() {
    document.body.classList.toggle("journey-tab", Journey.active);
    showPressedTab();
  }

  const Journey = {
    active: Boolean(saved.active),
    open() {
      this.active = true;
      if (!form) form = newForm();
      window.TrainTracker.pendingRoute = null;
      show();
      updateFeedErrorBanner(null);
      renderForm();
      if (socket.connected) socket.emit("leave_board");
      if (asked) ask();
      else render();
      save();
    },
    close() {
      readForm();
      this.active = false;
      save();
      show();
      showError("");
      updateFeedErrorBanner(null);
      routeSubtitle.textContent = "";
      if (socket.connected) socket.emit("leave_board");
    },
    renderPip,
  };
  window.Journey = Journey;

  if (Journey.active) {
    if (!form) form = newForm();
    show();
    renderForm();
    // Already connected if this script was slow to load.
    if (asked) ask();
    else render();
  }
})();
