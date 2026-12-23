// Live dashboard. The service pushes a summary every second over /api/live;
// the job table is read again only when that summary says something changed.

const $ = (id) => document.getElementById(id);

const STATUS = {
  pending: "Waiting",
  in_progress: "Running",
  completed: "Completed",
  failed: "Failed",
  lost: "Lost with its worker",
};
const PRIORITY = ["", "Background", "Low", "Normal", "High", "Critical"];
const PAGE_SIZE = 50;

const calm = matchMedia("(prefers-reduced-motion: reduce)");

const state = {
  live: null,        // Latest summary shown on the page
  held: null,        // Latest summary received while paused
  paused: false,
  pausedText: "",
  clockOffset: 0,    // Server time minus this computer's time
  frozenAt: null,    // Server time at which the page was paused or cut off
  shownRevision: null,
  jobs: [],
  config: { python: "python", can_submit: true },
};

// ---------- Text ----------

const number = new Intl.NumberFormat();
const dateTime = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "medium" });
const clockTime = new Intl.DateTimeFormat(undefined, { timeStyle: "medium" });

const inUnit = (unit, digits = 0) => {
  const format = new Intl.NumberFormat(undefined, {
    style: "unit", unit, unitDisplay: "narrow", maximumFractionDigits: digits,
  });
  return (value) => format.format(value);
};
const milliseconds = inUnit("millisecond");
const seconds = inUnit("second");
const secondsExact = inUnit("second", 1);
const minutes = inUnit("minute");
const hours = inUnit("hour");
const days = inUnit("day");

function duration(value, exact = true) {
  const s = Math.max(0, value);
  if (exact && s < 1) return milliseconds(Math.round(s * 1000));
  if (exact && s < 10) return secondsExact(s);

  const whole = Math.floor(s);
  if (whole < 60) return seconds(whole);
  if (whole < 3600) return `${minutes(Math.floor(whole / 60))} ${seconds(whole % 60)}`;
  if (whole < 86400) return `${hours(Math.floor(whole / 3600))} ${minutes(Math.floor((whole % 3600) / 60))}`;
  return `${days(Math.floor(whole / 86400))} ${hours(Math.floor((whole % 86400) / 3600))}`;
}

const count = (n, one, many = `${one}s`) => `${number.format(n)}\u00a0${n === 1 ? one : many}`;

// Job data comes from outside, so it only ever enters the page as text.
function make(tag, properties = {}, ...children) {
  const element = Object.assign(document.createElement(tag), properties);
  element.append(...children);
  return element;
}

// "n = 10" should not break across lines at its spaces.
const keepTogether = (text) => text.replaceAll(" = ", "\u00a0=\u00a0");

function setText(element, text) {
  if (element.textContent !== text) element.textContent = text;
}

function statusIcon(status) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("aria-hidden", "true");
  const use = document.createElementNS("http://www.w3.org/2000/svg", "use");
  use.setAttribute("href", `#icon-${status}`);
  svg.append(use);
  return svg;
}

const serverNow = () => state.frozenAt ?? Date.now() / 1000 + state.clockOffset;

async function getJson(url, options) {
  let response;
  try {
    response = await fetch(url, options);
  } catch (error) {
    if (error.name === "AbortError") throw error;
    throw new Error("The dashboard service isn’t running. Start it again, then retry.");
  }
  const body = await response.json();
  if (!response.ok) throw Object.assign(new Error(body.error), { status: response.status });
  return body;
}

// ---------- Address bar: filter, page and open job ----------

function readView() {
  const query = new URLSearchParams(location.search);
  const status = query.get("status");
  return {
    status: Object.hasOwn(STATUS, status) && status !== "lost" ? status : "",
    page: Math.max(1, Number.parseInt(query.get("page"), 10) || 1),
    job: query.get("job"),
  };
}

function viewUrl(changes) {
  const view = { ...readView(), ...changes };
  const query = new URLSearchParams();
  if (view.status) query.set("status", view.status);
  if (view.page > 1) query.set("page", view.page);
  if (view.job) query.set("job", view.job);
  return `?${query}`;
}

function go(changes, replace = false) {
  history[replace ? "replaceState" : "pushState"](null, "", viewUrl(changes));
  showView();
}

let shownList = null;

function showView() {
  const view = readView();
  const list = `${view.status} ${view.page}`;
  showFilters();
  if (list !== shownList) {
    shownList = list;
    loadJobs();
  }
  showDetails(view.job);
}

// Plain clicks change the view in place; Ctrl-click and the like still work.
function followInPlace(link) {
  link.addEventListener("click", (event) => {
    if (event.button || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    if (!link.hasAttribute("href")) return;
    history.pushState(null, "", link.getAttribute("href"));
    showView();
  });
}

// ---------- Live updates ----------

function connect() {
  const updates = new EventSource("/api/live");

  updates.onmessage = (event) => {
    const update = JSON.parse(event.data);
    if (!update.connected) {
      showDisconnected(`${update.reason} Trying again every second.`);
      return;
    }
    if (state.paused) {
      state.held = update;
      clearDisconnected();
      setConnection("paused", state.pausedText);
      return;
    }
    showUpdate(update);
  };

  updates.onerror = () => {
    showDisconnected(
      `The dashboard service isn’t answering. If it has stopped, start it again with ${state.config.python} dashboard/dashboard.py.`,
    );
    // The browser retries by itself unless it was refused outright.
    if (updates.readyState === EventSource.CLOSED) setTimeout(connect, 3000);
  };
}

function showUpdate(update) {
  const offset = update.now - Date.now() / 1000;
  // Ignore network jitter, which would make the timeline tremble.
  if (Math.abs(offset - state.clockOffset) > 0.25) state.clockOffset = offset;

  state.live = update;
  state.frozenAt = null;
  clearDisconnected();
  setConnection("live", "Live");

  showHeadline();
  showFilters();
  showLanes();

  if (update.revision !== state.shownRevision) {
    state.shownRevision = update.revision;
    loadJobs();
    if ($("details").open) loadDetails();
  }
}

function setConnection(name, text) {
  $("connection").dataset.state = name;
  setText($("connection"), text);
}

function showDisconnected(reason) {
  if (state.live) {
    state.frozenAt ??= serverNow();
    $("main").dataset.stale = "";
    reason += ` The page shows the queue as it was at ${clockTime.format((state.frozenAt - state.clockOffset) * 1000)}.`;
  } else {
    setText($("headline"), "The queue isn’t available yet.");
    setText($("no-jobs"), "Jobs appear here once the queue server answers.");
  }
  state.shownRevision = null;
  setConnection("down", "Not connected");
  // Shown first, so that screen readers announce the text as it arrives.
  $("notice").hidden = false;
  setText($("notice"), reason);
}

function clearDisconnected() {
  $("notice").hidden = true;
  setText($("notice"), "");
  delete $("main").dataset.stale;
}

$("pause").addEventListener("click", () => {
  state.paused = !state.paused;
  setText($("pause"), state.paused ? "Resume Updates" : "Pause Updates");

  if (state.paused) {
    if (state.live) state.frozenAt ??= serverNow();
    state.pausedText = `Paused at ${clockTime.format(Date.now())}`;
    setConnection("paused", state.pausedText);
  } else {
    setConnection("waiting", "Resuming…");
    if (state.held) showUpdate(state.held);
    state.held = null;
  }
});

function showHeadline() {
  const { counts, workers } = state.live;
  const online = workers.filter((worker) => "seen_ago" in worker).length;
  const running = counts.in_progress;
  const waiting = counts.pending;
  let text;

  if (running) {
    text = `${count(running, "job")} running, ${waiting ? `${number.format(waiting)} waiting` : "none waiting"}.`;
  } else if (waiting && !online) {
    text = `${count(waiting, "job")} waiting, but no worker is connected.`;
  } else if (waiting) {
    text = `${count(waiting, "job")} waiting for a worker.`;
  } else if (online) {
    text = `Nothing to do. ${count(online, "worker is", "workers are")} idle.`;
  } else {
    text = "No jobs waiting and no workers connected.";
  }

  setText($("headline"), text);
  document.title = running || waiting
    ? `${number.format(running)} running, ${number.format(waiting)} waiting · Job Queue`
    : "Job Queue";
}

// ---------- Worker timeline ----------

const lanes = new Map();
let base = null;       // Server time that sits at the left edge of an unmoved layer
let trackWidth = 0;
let active = null;     // { lane, key, byKeyboard }: the job the tip describes

const runKey = (run) => `${run.job_id} ${run.start}`;

function splitName(workerId) {
  const cut = workerId.lastIndexOf("-");
  return cut > 0 ? [workerId.slice(0, cut), workerId.slice(cut)] : [workerId, ""];
}

function makeLane(workerId) {
  const [name, suffix] = splitName(workerId);
  const lane = { workerId, runs: [], bars: new Map() };
  lane.state = make("span", { className: "lane-state" });
  lane.layer = make("div", { className: "layer" });
  lane.track = make("div", { className: "track" }, lane.layer);
  lane.element = make("div", { className: "split lane" },
    make("p", { className: "lane-key" },
      make("span", { className: "lane-name", title: workerId, translate: false }, name, make("span", {}, suffix)),
      lane.state),
    lane.track);

  lane.track.addEventListener("pointermove", (event) => {
    if (event.pointerType !== "touch") pointAt(lane, event.clientX);
  });
  lane.track.addEventListener("pointerleave", clearActive);
  lane.track.addEventListener("click", (event) => {
    pointAt(lane, event.clientX);
    if (active) go({ job: activeRun().job_id });
  });
  lane.track.addEventListener("focus", () => {
    if (lane.track.matches(":focus-visible")) stepTo(lane, lane.runs.length - 1);
  });
  lane.track.addEventListener("blur", clearActive);
  lane.track.addEventListener("keydown", (event) => {
    const at = active?.lane === lane ? lane.runs.findIndex((run) => runKey(run) === active.key) : lane.runs.length;
    const target = {
      ArrowLeft: at - 1, ArrowDown: at - 1, ArrowRight: at + 1, ArrowUp: at + 1,
      Home: 0, End: lane.runs.length - 1,
    }[event.key];

    if (target !== undefined) {
      event.preventDefault();
      stepTo(lane, target);
    } else if (event.key === "Enter" && active) {
      // Otherwise the same key press goes on to the panel's Close button.
      event.preventDefault();
      go({ job: activeRun().job_id });
    } else if (event.key === "Escape") {
      clearActive();
    }
  });
  return lane;
}

function laneState(worker, runs) {
  const running = runs.find((run) => run.outcome === "in_progress");
  const lost = runs.findLast((run) => run.outcome === "lost");

  if (worker && "seen_ago" in worker) {
    if (worker.seen_ago > state.live.heartbeat_timeout / 2) {
      const silent = `No contact for ${duration(worker.seen_ago, false)}`;
      return [running ? `${silent}, holding ${running.job_id}` : silent, true];
    }
    return running
      ? [`Running ${running.job_id} for ${duration(serverNow() - running.start, false)}`, false]
      : ["Idle", false];
  }
  if (worker) {
    const gone = `Lost ${duration(worker.lost_ago, false)} ago`;
    return [lost ? `${gone}, ${lost.job_id} re-queued` : gone, true];
  }
  return ["Not connected", false];
}

function showLanes() {
  const { workers, runs, timeline_seconds: length } = state.live;
  base ??= serverNow() - length;

  const known = new Map(workers.map((worker) => [worker.worker_id, worker]));
  const byWorker = new Map(workers.map((worker) => [worker.worker_id, []]));
  for (const run of runs) {
    if (!byWorker.has(run.worker_id)) byWorker.set(run.worker_id, []);
    byWorker.get(run.worker_id).push(run);
  }

  for (const [workerId, lane] of lanes) {
    if (byWorker.has(workerId)) continue;
    if (active?.lane === lane) clearActive();
    lane.element.remove();
    lanes.delete(workerId);
  }

  const order = [...byWorker.keys()].sort((a, b) => a.localeCompare(b, undefined, { numeric: true }));
  order.forEach((workerId, index) => {
    let lane = lanes.get(workerId);
    if (!lane) {
      lane = makeLane(workerId);
      lanes.set(workerId, lane);
    }
    if ($("lanes").children[index] !== lane.element) {
      $("lanes").insertBefore(lane.element, $("lanes").children[index] ?? null);
    }
    lane.worker = known.get(workerId);
    lane.runs = byWorker.get(workerId).sort((a, b) => a.start - b.start);
    showBars(lane, length);
    describeTrack(lane);
  });

  const none = lanes.size === 0;
  $("timeline").hidden = $("legend").hidden = none;
  $("no-workers").hidden = !none;
  if (none && !$("no-workers").childElementCount) {
    $("no-workers").replaceChildren(
      "No workers are connected. Start one in a terminal: ",
      make("code", { translate: false }, `${state.config.python} worker/worker.py`));
  }

  const ticks = Math.round(length / 60);
  if ($("ticks").childElementCount !== ticks + 1) {
    $("timeline").style.setProperty("--minutes", ticks);
    $("ticks").replaceChildren(...Array.from({ length: ticks + 1 }, (_, i) => {
      const tick = make("li", {}, i === ticks ? "Now" : `${ticks - i}\u00a0min ago`);
      tick.style.left = `${(i / ticks) * 100}%`;
      return tick;
    }));
  }

  setText($("timeline-note"), state.live.runs_truncated ? `Only the latest ${count(runs.length, "job")} are drawn.` : "");
  $("timeline-note").hidden = !state.live.runs_truncated;

  showLaneStates();
  moveTimeline();
}

function showBars(lane, length) {
  const current = new Set();

  for (const run of lane.runs) {
    const key = runKey(run);
    current.add(key);
    let bar = lane.bars.get(key);
    if (!bar) {
      bar = make("div", { className: "bar" });
      bar.style.left = `${((run.start - base) / length) * 100}%`;
      lane.bars.set(key, bar);
      lane.layer.append(bar);
    }

    // A running job has no end yet: it is drawn too long and cut off at "Now".
    const end = run.end ?? run.start + length * 2;
    const shown = (run.end ?? serverNow()) - run.start;
    bar.style.width = `${((end - run.start) / length) * 100}%`;
    bar.dataset.outcome = run.outcome;

    const room = (shown / length) * trackWidth - 16;
    bar.toggleAttribute("data-short", (shown / length) * trackWidth < 16);
    const cutOff = run.start < serverNow() - length;
    setText(bar, !cutOff && room > run.job_type.length * 7.5 ? run.job_type : "");
  }

  for (const [key, bar] of lane.bars) {
    if (current.has(key)) continue;
    bar.remove();
    lane.bars.delete(key);
    if (active?.lane !== lane || active.key !== key) continue;

    // The job scrolled off the edge. Keyboard users move on to the next one.
    const { byKeyboard } = active;
    clearActive();
    if (byKeyboard) stepTo(lane, 0);
  }
}

function showLaneStates() {
  for (const lane of lanes.values()) {
    const [text, trouble] = laneState(lane.worker, lane.runs);
    setText(lane.state, text);
    lane.element.toggleAttribute("data-trouble", trouble);
  }
}

function moveTimeline() {
  if (!state.live || base === null) return;
  const length = state.live.timeline_seconds;
  const shift = ((serverNow() - length - base) / length) * -100;
  for (const lane of lanes.values()) lane.layer.style.transform = `translateX(${shift}%)`;
  if (active) placeTip();
}

// ---------- Timeline: pointing at a job ----------

const activeRun = () => active?.lane.runs.find((run) => runKey(run) === active.key);

function describeRun(run) {
  const ran = duration((run.end ?? serverNow()) - run.start);
  return {
    in_progress: `Running for ${ran}`,
    completed: `Completed in ${ran}`,
    failed: `Failed after ${ran}`,
    lost: `Held for ${ran}, then its worker was lost`,
  }[run.outcome];
}

// With jobs to step through, a track works like a slider over them.
function describeTrack(lane) {
  const { track, runs } = lane;
  if (!runs.length) {
    for (const name of ["role", "tabindex", "aria-label", "aria-valuemin", "aria-valuemax", "aria-valuenow", "aria-valuetext"]) {
      track.removeAttribute(name);
    }
    return;
  }
  const index = active?.lane === lane ? runs.findIndex((run) => runKey(run) === active.key) : runs.length - 1;
  const run = runs[Math.max(0, index)];
  const values = {
    role: "slider",
    tabindex: "0",
    "aria-label": `Recent jobs on ${lane.workerId}`,
    "aria-valuemin": "1",
    "aria-valuemax": String(runs.length),
    "aria-valuenow": String(Math.max(0, index) + 1),
    "aria-valuetext": `${run.job_id}, ${run.job_type}. ${describeRun(run)}`,
  };
  for (const [name, value] of Object.entries(values)) {
    if (track.getAttribute(name) !== value) track.setAttribute(name, value);
  }
}

function setActive(lane, run, byKeyboard) {
  const key = runKey(run);
  if (active?.lane === lane && active.key === key) return;
  clearActive();
  active = { lane, key, byKeyboard };
  lane.bars.get(key).dataset.active = "";
  if (byKeyboard) describeTrack(lane);
  $("tip").hidden = false;
  placeTip();
}

function clearActive() {
  if (!active) return;
  const bar = active.lane.bars.get(active.key);
  if (bar) delete bar.dataset.active;
  active = null;
  $("tip").hidden = true;
}

function stepTo(lane, index) {
  const run = lane.runs[Math.min(Math.max(index, 0), lane.runs.length - 1)];
  if (run) setActive(lane, run, true);
}

// Short jobs are a few pixels wide, so take the nearest one within reach.
function pointAt(lane, x) {
  const box = lane.track.getBoundingClientRect();
  const length = state.live.timeline_seconds;
  const time = serverNow() - length * (1 - (x - box.left) / box.width);
  const reach = (12 / box.width) * length;
  let nearest = null;
  let best = reach;

  for (const run of lane.runs) {
    const distance = Math.max(run.start - time, time - (run.end ?? serverNow()), 0);
    if (distance <= best) {
      best = distance;
      nearest = run;
    }
  }
  if (nearest) setActive(lane, nearest, false);
  else clearActive();
}

function placeTip() {
  const run = activeRun();
  if (!run) return;
  const tip = $("tip");
  setText(tip.firstElementChild, describeRun(run));
  setText(tip.lastElementChild, `${run.job_id}, ${run.job_type}`);

  const track = active.lane.track.getBoundingClientRect();
  const length = state.live.timeline_seconds;
  const at = (time) => track.right - ((serverNow() - time) / length) * track.width;
  const middle = (Math.max(at(run.start), track.left) + Math.min(at(run.end ?? serverNow()), track.right)) / 2;
  const left = Math.min(Math.max(middle - tip.offsetWidth / 2, 8), document.documentElement.clientWidth - tip.offsetWidth - 8);
  const above = track.top - tip.offsetHeight - 6;
  const top = above > 8 ? above : track.bottom + 6;
  tip.style.transform = `translate(${Math.round(left)}px, ${Math.round(top)}px)`;
}

// ---------- Job table ----------

const rows = new Map();
let listRequest = null;

function showFilters() {
  const { status } = readView();
  const counts = state.live?.counts;
  for (const link of $("filters").children) {
    const own = link.dataset.status;
    link.setAttribute("href", viewUrl({ status: own, page: 1, job: null }));
    if (own === status) link.setAttribute("aria-current", "true");
    else link.removeAttribute("aria-current");
    if (!counts) continue;
    const total = own ? counts[own] : Object.values(counts).reduce((sum, n) => sum + n, 0);
    setText(link.firstElementChild, number.format(total));
  }
}

async function loadJobs() {
  const { status, page } = readView();
  listRequest?.abort();
  const request = listRequest = new AbortController();
  const query = new URLSearchParams({ limit: PAGE_SIZE, offset: (page - 1) * PAGE_SIZE });
  if (status) query.set("status", status);

  let list;
  try {
    list = await getJson(`/api/jobs?${query}`, { signal: request.signal });
  } catch (error) {
    if (error.name === "AbortError") return;
    // Read again with the next update.
    state.shownRevision = null;
    if (!state.jobs.length) setText($("no-jobs"), error.message);
    return;
  }

  const lastPage = Math.max(1, Math.ceil(list.total / PAGE_SIZE));
  if (page > lastPage) {
    go({ page: lastPage }, true);
    return;
  }
  state.jobs = list.jobs;
  showJobs(list.total, status, page, lastPage);
}

function showJobs(total, status, page, lastPage) {
  const body = $("rows");
  const current = new Set(state.jobs.map((job) => job.job_id));

  for (const [id, row] of rows) {
    if (current.has(id)) continue;
    row.element.remove();
    rows.delete(id);
  }

  state.jobs.forEach((job, index) => {
    let row = rows.get(job.job_id);
    if (!row) {
      row = makeRow(job.job_id);
      rows.set(job.job_id, row);
    }
    if (body.children[index] !== row.element) body.insertBefore(row.element, body.children[index] ?? null);
    showRow(row, job);
  });
  showTimes();

  $("table-scroll").hidden = !total;
  $("no-jobs").hidden = Boolean(total);
  setText($("no-jobs"), status ? `No ${STATUS[status].toLowerCase()} jobs.` : "No jobs yet. Add one with the form.");

  $("pages").hidden = total <= PAGE_SIZE;
  const first = (page - 1) * PAGE_SIZE + 1;
  setText($("page-range"), `${number.format(first)}–${number.format(first + state.jobs.length - 1)} of ${number.format(total)}`);
  setPageLink($("newer"), page > 1 && page - 1);
  setPageLink($("older"), page < lastPage && page + 1);
}

function setPageLink(link, page) {
  if (page) {
    link.setAttribute("href", viewUrl({ page, job: null }));
    link.removeAttribute("aria-disabled");
  } else {
    link.removeAttribute("href");
    link.setAttribute("aria-disabled", "true");
  }
}

function makeRow(jobId) {
  const row = { cells: {} };
  const open = make("button", { type: "button" }, jobId);
  open.setAttribute("aria-label", `Open ${jobId}`);
  open.addEventListener("click", () => go({ job: jobId }));
  row.type = make("small");
  const head = make("th", { scope: "row" }, open, row.type);

  row.status = make("span", { className: "status" });
  row.retries = make("small");
  row.priority = make("td", { className: "nowrap" });
  row.input = make("span");
  row.result = make("span");
  row.worker = make("span");
  row.waited = make("td");
  row.ran = make("td");
  row.waited.dataset.number = row.ran.dataset.number = "";

  row.element = make("tr", {}, head,
    make("td", {}, row.status, row.retries),
    row.priority,
    make("td", { className: "long" }, row.input),
    make("td", { className: "long" }, row.result),
    make("td", { className: "long" }, row.worker),
    row.waited, row.ran);
  return row;
}

function showRow(row, job) {
  setText(row.type, job.job_type);
  row.type.title = job.job_type;
  setText(row.priority, `${job.priority} ${PRIORITY[job.priority]}`);
  setText(row.input, keepTogether(job.parameters) || "–");
  setText(row.result, job.error ?? job.result ?? "–");
  setText(row.worker, job.worker_id ?? "–");
  setText(row.retries, job.retry_count ? count(job.retry_count, "retry", "retries") : "");

  if (row.status.dataset.status !== job.status) {
    const changed = "status" in row.status.dataset;
    row.status.dataset.status = job.status;
    row.status.replaceChildren(statusIcon(job.status), STATUS[job.status]);
    if (changed && !calm.matches) {
      row.status.animate([{ opacity: 0, transform: "translateY(.4rem)" }, {}], { duration: 250, easing: "ease-out" });
    }
  }
}

function jobTimes(job) {
  const now = serverNow();
  const waiting = job.status === "pending";
  return {
    waited: duration((job.assign_time ?? now) - job.submit_time, !waiting),
    ran: job.assign_time === null ? "–"
      : duration((job.complete_time ?? now) - job.assign_time, job.complete_time !== null),
  };
}

function showTimes() {
  for (const job of state.jobs) {
    const row = rows.get(job.job_id);
    const { waited, ran } = jobTimes(job);
    setText(row.waited, waited);
    setText(row.ran, ran);
  }
}

// ---------- Job details ----------

let detailsJob = null;

function showDetails(jobId) {
  const dialog = $("details");
  if (!jobId) {
    detailsJob = null;
    if (dialog.open) dialog.close();
    return;
  }
  if (detailsJob === jobId && dialog.open) return;
  detailsJob = jobId;
  setText($("details-title"), jobId);
  $("details-list").replaceChildren();
  $("details-output").hidden = true;
  setText($("details-message"), "Loading…");
  $("details-message").hidden = false;
  if (!dialog.open) dialog.showModal();
  dialog.scrollTop = 0;
  loadDetails();
}

async function loadDetails() {
  const jobId = detailsJob;
  let job;
  try {
    ({ job } = await getJson(`/api/jobs/${encodeURIComponent(jobId)}`));
  } catch (error) {
    if (jobId !== detailsJob) return;
    setText($("details-message"), error.message);
    $("details-message").hidden = false;
    return;
  }
  if (jobId !== detailsJob) return;

  const at = (time) => (time === null ? "Not yet" : dateTime.format(time * 1000));
  const { waited, ran } = jobTimes(job);
  const facts = {
    Type: job.job_type,
    Status: STATUS[job.status],
    Priority: `${job.priority} ${PRIORITY[job.priority]}`,
    Input: job.parameters || "None",
    Worker: job.worker_id ?? "None yet",
    Submitted: at(job.submit_time),
    Started: at(job.assign_time),
    Finished: at(job.complete_time),
    Waited: waited,
    Ran: ran,
    Retries: number.format(job.retry_count),
  };
  $("details-message").hidden = true;
  $("details-list").replaceChildren(...Object.entries(facts).flatMap(([name, value]) =>
    [make("dt", {}, name), make("dd", {}, value)]));

  const output = job.error ?? job.result;
  $("details-output").hidden = output === null;
  setText($("output-title"), job.error ? "Error" : "Result");
  setText($("output-text"), output ?? "");
}

$("details-close").addEventListener("click", () => $("details").close());
$("details").addEventListener("click", (event) => {
  if (event.target !== $("details")) return;
  const box = $("details").getBoundingClientRect();
  if (event.clientX < box.left) $("details").close();
});
$("details").addEventListener("close", () => {
  if (readView().job) go({ job: null });
});

$("copy").addEventListener("click", async () => {
  let text = "Copied";
  try {
    await navigator.clipboard.writeText($("output-text").textContent);
  } catch {
    getSelection().selectAllChildren($("output-text"));
    text = "Press Ctrl+C";
  }
  setText($("copy"), text);
  setTimeout(() => setText($("copy"), "Copy"), 2000);
});

// ---------- Add a job ----------

let forms = [];
const selectedForm = () => forms.find((form) => form.type === $("job-type").value);

function showFields() {
  const form = selectedForm();
  setText($("job-about"), form.about);
  $("job-fields").replaceChildren(...form.fields.map((field) => {
    const id = `field-${field.name}`;
    const input = make("input", {
      id, name: field.name, type: "number", inputMode: field.decimals ? "decimal" : "numeric",
      min: field.min, max: field.max, step: field.decimals ? "any" : 1,
      value: field.value, required: true, autocomplete: "off",
    });
    input.setAttribute("aria-describedby", `${id}-hint ${id}-error`);
    input.addEventListener("input", () => {
      if (input.getAttribute("aria-invalid")) checkField(input, field);
    });
    return make("div", { className: "field" },
      make("label", { htmlFor: id }, field.label),
      input,
      make("p", { id: `${id}-hint`, className: "hint" },
        `${number.format(field.min)} to ${number.format(field.max)}`),
      make("p", { id: `${id}-error`, className: "field-error", hidden: true }));
  }));
}

function checkField(input, field) {
  const { validity } = input;
  let problem = "";
  if (validity.badInput || validity.valueMissing) problem = "Enter a number.";
  else if (validity.rangeUnderflow) problem = `Enter ${number.format(field.min)} or more.`;
  else if (validity.rangeOverflow) problem = `Enter ${number.format(field.max)} or less.`;
  else if (validity.stepMismatch) problem = "Enter a whole number.";

  const message = $(`${input.id}-error`);
  setText(message, problem);
  message.hidden = !problem;
  if (problem) input.setAttribute("aria-invalid", "true");
  else input.removeAttribute("aria-invalid");
  return !problem;
}

function showAddResult(failed, ...content) {
  $("add-result").toggleAttribute("data-failed", failed);
  $("add-result").replaceChildren(...content);
}

$("job-type").addEventListener("change", showFields);
$("add-form").addEventListener("change", () => {
  setText($("priority-name"), PRIORITY[$("add-form").elements.priority.value]);
});

$("add-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const button = $("add-button");
  if (button.getAttribute("aria-disabled")) return;

  const form = selectedForm();
  const inputs = form.fields.map((field) => $(`field-${field.name}`));
  const wrong = inputs.filter((input, i) => !checkField(input, form.fields[i]));
  if (wrong.length) {
    showAddResult(true);
    wrong[0].focus();
    return;
  }

  button.setAttribute("aria-disabled", "true");
  setText(button, "Adding…");
  try {
    const { job_id: jobId } = await getJson("/api/jobs", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        job_type: form.type,
        priority: Number($("add-form").elements.priority.value),
        parameters: Object.fromEntries(inputs.map((input) => [input.name, input.valueAsNumber])),
      }),
    });
    const link = make("a", { href: viewUrl({ job: jobId }) }, `Open ${jobId}`);
    followInPlace(link);
    showAddResult(false, `Added ${jobId}. `, link);
  } catch (error) {
    showAddResult(true, error.message);
  } finally {
    button.removeAttribute("aria-disabled");
    setText(button, "Add Job");
  }
});

async function prepareForm() {
  try {
    const [config, list] = await Promise.all([getJson("/api/config"), getJson("/job_forms.json")]);
    state.config = config;
    forms = list;
  } catch (error) {
    showAddResult(true, error.message);
    return;
  }
  $("add-form").hidden = !state.config.can_submit;
  $("add-unavailable").hidden = state.config.can_submit;
  $("job-type").replaceChildren(...forms.map((form) => make("option", { value: form.type }, form.type)));
  showFields();
}

// ---------- Start ----------

for (const link of [...$("filters").children, $("newer"), $("older")]) followInPlace(link);
addEventListener("popstate", showView);

new ResizeObserver(([entry]) => {
  trackWidth = entry.contentRect.width;
  if (state.live) showLanes();
}).observe($("ticks"));

// The timeline glides; with reduced motion it steps once a second instead.
function glide() {
  if (!calm.matches && state.frozenAt === null) moveTimeline();
  requestAnimationFrame(glide);
}
requestAnimationFrame(glide);

setInterval(() => {
  if (!state.live || state.frozenAt !== null) return;
  showLaneStates();
  showTimes();
  if (calm.matches) moveTimeline();
}, 1000);

await prepareForm();
showView();
connect();
