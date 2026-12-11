// Tankie Pi UI — tabs and the control tab (issues #197, #198).
// Plain browser JS, no build step, no CDN. Served under the same Basic-auth
// login, so the WebSocket reuses the browser's credentials for this origin.
//
// The control tab talks to /ws/control only. The server decides who drives
// (driver/watcher), so this file only shows what the server reports and
// disables what cannot be used right now.
(function () {
  "use strict";

  var HEARTBEAT_MS = 250;   // server drops the driver after 1 s of silence
  var DRIVE_TICK_MS = 50;   // how often the joystick state is checked
  var DRIVE_RESEND_MS = 100; // re-send a held stick (server freshness window: 300 ms)
  var PAN_TILT_MS = 50;     // camera stick send throttle (the old UI used 50 ms)
  var MESSAGE_MS = 4000;

  function $(id) { return document.getElementById(id); }

  // ---- tabs (issue #197) ---------------------------------------------------

  var tabs = Array.prototype.slice.call(document.querySelectorAll("[role='tab']"));

  function selectTab(name) {
    tabs.forEach(function (tab) {
      tab.setAttribute("aria-selected", tab.getAttribute("data-tab") === name ? "true" : "false");
    });
    document.querySelectorAll("[role='tabpanel']").forEach(function (panel) {
      panel.hidden = panel.id !== "panel-" + name;
    });
    if (name === "config") { loadConfig(); loadEspWifi(); }
  }

  tabs.forEach(function (tab) {
    tab.addEventListener("click", function () {
      selectTab(tab.getAttribute("data-tab"));
    });
  });

  // ---- connection -----------------------------------------------------------

  var ws = null;
  var connected = false;
  var reconnectMs = 1000;
  var last = null;          // last "state" message from the server
  var messageTimer = null;

  function wsUrl() {
    var scheme = location.protocol === "https:" ? "wss://" : "ws://";
    return scheme + location.host + "/ws/control";
  }

  function send(obj) {
    if (!ws || ws.readyState !== 1) return false;
    ws.send(JSON.stringify(obj));
    return true;
  }

  function connect() {
    ws = new WebSocket(wsUrl());
    ws.onopen = function () {
      connected = true;
      reconnectMs = 1000;
      render();
    };
    ws.onmessage = function (event) {
      var msg;
      try { msg = JSON.parse(event.data); } catch (e) { return; }
      if (msg.type === "state") {
        last = msg;
        render();
      } else if (msg.type === "error") {
        showMessage(msg.error || "error");
      } else if (msg.type === "ok" && msg.cmd === "task") {
        showMessage(msg.task ? "task sent to the brain" : "task cleared");
      }
    };
    ws.onclose = function () {
      connected = false;
      last = null;
      releaseSticks();
      render();
      setTimeout(connect, reconnectMs);
      reconnectMs = Math.min(reconnectMs * 2, 5000);
    };
  }

  setInterval(function () { send({ type: "hb" }); }, HEARTBEAT_MS);

  function showMessage(text) {
    var el = $("message");
    el.textContent = text;
    clearTimeout(messageTimer);
    messageTimer = setTimeout(function () { el.textContent = ""; }, MESSAGE_MS);
  }

  // ---- derived state ----------------------------------------------------------

  function bridge() { return (last && last.bridge) || null; }
  function control() { return (bridge() && bridge().control) || {}; }
  function isDriver() { return !!last && last.role === "driver"; }
  function bridgeUp() { return connected && !!bridge(); }
  function driveEnabled() { return bridgeUp() && isDriver() && control().drive === "human"; }
  function isCamOp() { return !!last && last.camera_role === "operator"; }
  function cameraEnabled() { return bridgeUp() && isCamOp() && control().camera === "human"; }

  // ---- joysticks (port of joy.js; see git history of tankie/data/joy.js) ----
  // A Stick is one pad with a knob. x and y run from -1 to 1, and y is up-positive
  // (joy.js's GetY). Pointer, keyboard and blur handling is shared by both sticks.
  //   drive:  springBack. Releasing the stick returns it to neutral (the old UI's
  //           drive joystick). Keys: held while an arrow key is down.
  //   camera: holds its position on release. The old joy2 used
  //           autoReturnToCenter: false, and pan/tilt are absolute angles, so a
  //           spring would move the camera back to 90 on every release. Keys: each
  //           press nudges the stick by CAM_KEY_STEP.
  var CAM_KEY_STEP = 0.05;
  var KEY_DIR = {
    ArrowLeft: { x: -1, y: 0 }, ArrowRight: { x: 1, y: 0 },
    ArrowUp: { x: 0, y: 1 }, ArrowDown: { x: 0, y: -1 }
  };
  var sticks = [];

  function clamp1(v) { return Math.max(-1, Math.min(1, v)); }

  function Stick(pad, knob, opts) {
    var stick = { x: 0, y: 0, held: false, pointerId: null, pad: pad };
    var keysDown = {};

    function radius() { return pad.clientWidth / 2 - knob.offsetWidth / 2; }

    function paint() {
      var r = radius();
      knob.style.transform = "translate(" + (stick.x * r) + "px," + (-stick.y * r) + "px)";
    }

    function setPos(x, y) {
      stick.x = clamp1(x);
      stick.y = clamp1(y);
      paint();
    }

    function fromEvent(event) {
      var rect = pad.getBoundingClientRect();
      var r = radius() || 1;
      setPos((event.clientX - (rect.left + rect.width / 2)) / r,
        -(event.clientY - (rect.top + rect.height / 2)) / r);
    }

    function release() {
      stick.held = false;
      stick.pointerId = null;
      keysDown = {};
      if (opts.springBack) setPos(0, 0);
    }
    stick.setPos = setPos;
    stick.release = release;

    pad.addEventListener("pointerdown", function (event) {
      if (!opts.enabled()) return;
      stick.held = true;
      stick.pointerId = event.pointerId;
      pad.setPointerCapture(event.pointerId);
      fromEvent(event);
      event.preventDefault();
    });
    pad.addEventListener("pointermove", function (event) {
      if (!stick.held || event.pointerId !== stick.pointerId) return;
      fromEvent(event);
      event.preventDefault();
    });
    function onPointerEnd(event) {
      if (!stick.held || event.pointerId !== stick.pointerId) return;
      release();
    }
    pad.addEventListener("pointerup", onPointerEnd);
    pad.addEventListener("pointercancel", onPointerEnd);
    // Focus leaving the pad ends a key hold (keyup never arrives). A pointer
    // drag is not affected (the other thumb may tap another control).
    pad.addEventListener("blur", function () {
      keysDown = {};
      if (stick.held && stick.pointerId === null) release();
    });

    pad.addEventListener("keydown", function (event) {
      var dir = KEY_DIR[event.key];
      if (!dir || !opts.enabled()) return;
      event.preventDefault();
      if (opts.springBack) {
        keysDown[event.key] = true;
        var x = 0, y = 0;
        Object.keys(keysDown).forEach(function (k) { x += KEY_DIR[k].x; y += KEY_DIR[k].y; });
        stick.held = true;
        stick.pointerId = null;
        setPos(x, y);
      } else {
        setPos(stick.x + dir.x * CAM_KEY_STEP, stick.y + dir.y * CAM_KEY_STEP);
      }
    });
    pad.addEventListener("keyup", function (event) {
      if (!opts.springBack || !keysDown[event.key]) return;
      delete keysDown[event.key];
      if (Object.keys(keysDown).length === 0) release();
    });

    sticks.push(stick);
    return stick;
  }

  // A lost pointerup (alt-tab, focus change) must not keep the tank moving.
  function releaseSticks() { sticks.forEach(function (s) { s.release(); }); }
  window.addEventListener("blur", releaseSticks);
  document.addEventListener("visibilitychange", function () {
    if (document.hidden) releaseSticks();
  });

  // ---- drive ---------------------------------------------------------------

  var driveStick = Stick($("drive-stick"), $("drive-knob"), { springBack: true, enabled: driveEnabled });
  var ZERO = { speed: 0, steer: 0 };
  var sent = { speed: 0, steer: 0 };
  var sentAt = 0;

  // Stick position -> drive values: the old UI's mapping, percent * 254 / 100.
  // Up is forward. The zero is returned while the controls are disabled.
  function driveWant() {
    if (!driveEnabled()) return ZERO;
    return {
      speed: Math.trunc(driveStick.y * 100 * 254 / 100),
      steer: Math.trunc(driveStick.x * 100 * 254 / 100)
    };
  }

  function sameDrive(a, b) { return a.speed === b.speed && a.steer === b.steer; }

  // Every change is sent at once. A held stick is re-sent every DRIVE_RESEND_MS.
  // Keep that below the server's drive_fresh_s (0.3 s, ui/control.py): the
  // server only keeps re-sending while these drive messages arrive.
  // Level-triggered: after any non-zero drive, the first tick with a released
  // stick sends the zero, even when the controls are disabled (bridge down,
  // role lost). The server zeroes its drive before it touches the bridge, so
  // that zero always gets through.
  function driveTick() {
    if (!connected) {
      sent = { speed: 0, steer: 0 };
      return;
    }
    var now = Date.now();
    var want = driveWant();
    if (!driveEnabled()) {
      if (!sameDrive(sent, ZERO)) {
        send({ type: "drive", speed: 0, steer: 0 });
        sent = { speed: 0, steer: 0 };
        sentAt = now;
      }
      return;
    }
    var changed = !sameDrive(want, sent);
    var refresh = !changed && (want.speed || want.steer) && now - sentAt >= DRIVE_RESEND_MS;
    if (changed || refresh) {
      send({ type: "drive", speed: want.speed, steer: want.steer });
      sent = { speed: want.speed, steer: want.steer };
      sentAt = now;
    }
  }
  setInterval(driveTick, DRIVE_TICK_MS);

  // ---- camera ----------------------------------------------------------------
  // The stick maps to absolute angles, as the old joy2 did: pan = 90 + 90 * x,
  // tilt = 90 - 90 * y (stick up gives a lower tilt, as in the old UI).
  // camSent is the last angle pair sent, or the pair the bridge reported.
  // Changed axes are sent every PAN_TILT_MS, and the tick keeps running after
  // release, so the final position is always sent.

  var cameraStick = Stick($("camera-stick"), $("camera-knob"), { springBack: false, enabled: cameraEnabled });
  var camSent = { pan: 90, tilt: 90 };

  function angleOf(v) { return Math.round(90 + v * 90); }
  function axisOf(angle) { return (angle - 90) / 90; }
  function camWant() { return { pan: angleOf(cameraStick.x), tilt: angleOf(-cameraStick.y) }; }

  function cameraTick() {
    if (!cameraEnabled()) return;
    var want = camWant();
    if (want.pan !== camSent.pan && send({ type: "pan", angle: want.pan })) {
      camSent.pan = want.pan;
    }
    if (want.tilt !== camSent.tilt && send({ type: "tilt", angle: want.tilt })) {
      camSent.tilt = want.tilt;
    }
  }
  setInterval(cameraTick, PAN_TILT_MS);

  $("center").addEventListener("click", function () {
    if (!cameraEnabled()) return;
    if (send({ type: "center" })) {
      cameraStick.setPos(0, 0);
      camSent = { pan: 90, tilt: 90 };
    }
  });

  // ---- modes, maintenance, takeover, stop ----------------------------------------

  document.querySelectorAll("#mode-drive button, #mode-camera button").forEach(function (button) {
    button.addEventListener("click", function () {
      var role = button.parentNode.id === "mode-drive" ? "drive" : "camera";
      var obj = { type: "control" };
      obj[role] = button.getAttribute("data-mode");
      send(obj);
    });
  });

  $("maintenance").addEventListener("change", function (event) {
    send({ type: "maintenance", enabled: event.target.checked });
  });

  $("takeover").addEventListener("click", function () {
    send({ type: "take_over" });
  });

  $("takeover-camera").addEventListener("click", function () {
    send({ type: "take_over_camera" });
  });

  $("stop").addEventListener("click", function () {
    var wasHeld = driveStick.held;
    driveStick.release();
    send({ type: "stop" });
    // The server latches STOP until a neutral drive arrives. A stick that was not
    // held sends that neutral now. A held stick sends it on release (driveTick),
    // so the user's release is never reported as a "stopped" error.
    if (!wasHeld && driveEnabled()) {
      send({ type: "drive", speed: 0, steer: 0 });
      sent = { speed: 0, steer: 0 };
    }
    showMessage("STOP sent");
  });

  // ---- task ------------------------------------------------------------------

  $("task-form").addEventListener("submit", function (event) {
    event.preventDefault();
    var text = $("task-text").value.trim();
    if (!text) { showMessage("type a task first"); return; }
    if (!send({ type: "task", task: text })) showMessage("not connected");
  });

  $("task-clear").addEventListener("click", function () {
    if (!send({ type: "task", task: null })) showMessage("not connected");
  });

  // ---- rendering --------------------------------------------------------------

  function text(id, value) { $(id).textContent = value; }

  function setModeButtons(id, mode, enabled) {
    document.querySelectorAll("#" + id + " button").forEach(function (button) {
      var on = button.getAttribute("data-mode") === mode;
      button.setAttribute("aria-pressed", on ? "true" : "false");
      button.disabled = !enabled;
    });
  }

  function roleText() {
    if (!connected) return "Not connected: reconnecting…";
    if (!last) return "Connecting to the bridge…";
    var b = bridge();
    if (!b) return "The bridge is unreachable (" + (last.bridge_error || "no reply") + "). Controls are disabled.";
    var drive = control().drive;
    if (isDriver()) {
      return drive === "human" ? "You are the driver. The joystick is live." : "You hold the driver role, but drive is AI.";
    }
    if (last.driver === "other") {
      return "Watching: another browser is driving. Take over to drive.";
    }
    if (drive === "human") {
      return last.needs_takeover
        ? "Driver lost: the tank was stopped. Take over to drive."
        : "Watching: nobody is driving. Take over to drive.";
    }
    return "AI is driving. Switch drive to Human to take control.";
  }

  // Camera role text: independent of the drive role (#187).
  function camRoleText() {
    if (!connected) return "camera: not connected";
    if (!last) return "camera: connecting…";
    var b = bridge();
    if (!b) return "camera: the bridge is unreachable.";
    var cam = control().camera;
    if (isCamOp()) {
      return cam === "human" ? "camera: you are the camera operator." : "camera: you hold the role, but camera is AI.";
    }
    if (cam !== "human") return "camera: AI controls the camera.";
    if (last.camera_operator === "other") return "camera: watching: another browser aims it. Take over to aim.";
    return "camera: nobody is aiming. Take over to aim.";
  }

  // ---- brain status (issue #210) -------------------------------------------
  // last.brain.state is the brain's live snapshot (its file, see brain/live_state.py).
  // Every value is set with textContent: the VLM's reason is untrusted text.

  var STALE_TEXT = {
    "missing": "brain not running (no state file)",
    "old": "brain not running (state file is old)",
    "malformed": "brain not running (state file unreadable)",
    "unsupported": "brain not running (state file unreadable)",
    "unreadable": "brain not running (state file unreadable)",
    "not configured": "not configured",
    "brain package not installed": "unavailable (brain package not installed)"
  };

  function fmtSeconds(v) { return typeof v === "number" ? v.toFixed(1) + " s" : "–"; }

  function describeAction(a) {
    if (!a) return "none";
    var parts = [String(a.cmd || "?")];
    if (a.cmd === "drive") parts.push("speed " + a.speed, "steer " + a.steer);
    if (typeof a.pan === "number") parts.push("pan " + a.pan);
    if (typeof a.tilt === "number") parts.push("tilt " + a.tilt);
    return parts.join(" · ");
  }

  function renderBrain() {
    var brain = last && last.brain ? last.brain : null;
    var st = brain && !brain.stale && brain.state ? brain.state : null;
    if (!brain) {
      text("st-brain", "–");
    } else if (!st) {
      text("st-brain", STALE_TEXT[brain.reason] || "brain not running");
    } else {
      var h = st.health || {};
      text("st-brain", "running (updated " + fmtSeconds(brain.age_s) + " ago) · reflex " +
        (h.reflex_running ? "up" : "down") + ", deliberation " + (h.deliberation_running ? "up" : "down"));
    }

    var pending = st && st.pending_action;
    text("st-pending", pending
      ? describeAction(pending.action) + (pending.action && pending.action.reason ? " — " + pending.action.reason : "") +
        " (set " + fmtSeconds(pending.age_s) + " ago)"
      : (st ? "none" : "–"));

    var vlm = st && st.last_vlm;
    if (!st) {
      text("st-vlm", "–");
    } else if (!vlm) {
      text("st-vlm", "none yet");
    } else {
      var when = typeof vlm.at === "number" ? new Date(vlm.at * 1000).toLocaleTimeString() : "–";
      var what = vlm.ok ? describeAction(vlm.action) + (vlm.reason ? " — " + vlm.reason : "")
                        : "failed: " + (vlm.error || "unknown error");
      text("st-vlm", when + " · " + what + " · latency " + fmtSeconds(vlm.latency_s));
    }

    var refl = st && st.last_reflex;
    text("st-reflex", !st ? "–" : !refl ? "none yet" :
      describeAction(refl) + (refl.preempted ? " (pre-empted the pending action)" : "") +
      (refl.reason ? " — " + refl.reason : ""));

    var m = st && st.modes;
    text("st-brain-modes", !st || !m ? "–" :
      (m.readable ? "drive " + m.drive + " · camera " + m.camera + " · maintenance " + (m.maintenance ? "on" : "off") : "drive unknown") +
      (m.paused ? " · paused" + (m.paused_reason ? " (" + m.paused_reason + ")" : "") : ""));

    var rec = st && st.human_recording;
    text("st-recording", !st || !rec ? "–" : !rec.enabled ? "off" :
      (rec.full ? "stopped: size limit reached" :
       rec.low_space ? "paused: low disk space" :
       rec.backoff ? "paused: write errors, retrying" :
       rec.recording ? "recording" : "idle") +
      " · " + (rec.samples || 0) + " sample(s)");
  }

  function render() {
    var b = bridge();
    var ctl = control();
    var up = bridgeUp();

    if (!$("video").getAttribute("src") || $("video").getAttribute("src") === "about:blank") {
      $("video").setAttribute("src", "http://" + location.hostname + ":8889/cam/");
    }

    $("role").textContent = roleText();
    var canTakeOver = up && !isDriver() && ctl.drive === "human";
    $("takeover").hidden = !canTakeOver;
    $("takeover").disabled = !canTakeOver;

    $("cam-role").textContent = camRoleText();
    var canTakeCamera = up && !isCamOp() && ctl.camera === "human";
    $("takeover-camera").hidden = !canTakeCamera;
    $("takeover-camera").disabled = !canTakeCamera;

    var driveOn = driveEnabled();
    driveStick.pad.classList.toggle("disabled", !driveOn);
    driveStick.pad.setAttribute("aria-disabled", driveOn ? "false" : "true");

    var camOn = cameraEnabled();
    cameraStick.pad.classList.toggle("disabled", !camOn);
    cameraStick.pad.setAttribute("aria-disabled", camOn ? "false" : "true");
    $("center").disabled = !camOn;

    // The camera stick follows the bridge's pan/tilt when the user is not moving
    // it. It follows the bridge only while this browser cannot control the
    // camera: the bridge's state broadcast is up to ~1.5 s old and would
    // otherwise yank the stick back after a send. While we control the camera,
    // the stick is the source of truth (Center resets it locally).
    var bs = (b && b.last_state) || {};
    var bPan = typeof bs.pan === "number" ? bs.pan : null;
    var bTilt = typeof bs.tilt === "number" ? bs.tilt : null;
    var want = camWant();
    if (!cameraStick.held && bPan !== null && bTilt !== null && !camOn) {
      cameraStick.setPos(axisOf(bPan), -axisOf(bTilt));
      camSent = { pan: bPan, tilt: bTilt };
      want = camWant();
    }
    text("cam-readout", "pan " + want.pan + " · tilt " + want.tilt);
    cameraStick.pad.setAttribute("aria-valuenow", String(want.pan));
    cameraStick.pad.setAttribute("aria-valuetext", "pan " + want.pan + ", tilt " + want.tilt);

    setModeButtons("mode-drive", ctl.drive, up);
    setModeButtons("mode-camera", ctl.camera, up);

    var maint = $("maintenance");
    maint.disabled = !up;
    if (document.activeElement !== maint && b) maint.checked = !!b.maintenance;

    $("task-send").disabled = !connected;
    $("task-clear").disabled = !connected;

    var s = (b && b.last_state) || {};
    text("st-link", b ? (b.link_up ? "up" : "DOWN") : "unreachable (" + (last && last.bridge_error ? last.bridge_error : "no state") + ")");
    var linkdd = document.getElementById("st-link");
    if (linkdd) linkdd.className = (b && !b.link_up) ? "st-down" : "";
    text("st-battery", typeof s.battery === "number" ? s.battery + " V" : "–");
    text("st-speed", typeof s.speed === "number" ? s.speed + " / " + (typeof s.steer === "number" ? s.steer : "–") : "–");
    text("st-watchdog", b ? (b.watchdog_fired ? "FIRED (the ESP stopped the motors; clears on ESP reboot)" : "ok") : "–");
    text("st-role", !last ? "–" : isDriver() ? "driver (this browser)" : last.driver === "other" ? "watching" : "nobody is driving");
    text("st-cam-role", !last ? "–" : isCamOp() ? "operator (this browser)" : last.camera_operator === "other" ? "watching" : "nobody is aiming");
    text("st-task", last && last.brain && last.brain.task ? last.brain.task : "none");
    renderBrain();
    var driveNow = driveWant();
    text("drive-readout", "speed " + driveNow.speed + " · steer " + driveNow.steer);
    driveStick.pad.setAttribute("aria-valuetext", "speed " + driveNow.speed + ", steer " + driveNow.steer);
    if (!driveStick.held && !driveOn) driveStick.setPos(0, 0);
  }


  // ---- config tab (issue #199) --------------------------------------------
  // Forms are static in index.html. Values come from GET /api/config, and each
  // group is saved with POST /api/config/<group>. The server validates; this
  // code only converts types and shows the errors it returns.

  var ACCOUNT_FIELDS = ["username", "current_password", "new_password", "new_password_again"];

  function configForms() {
    return Array.prototype.slice.call(document.querySelectorAll(".config-form:not(.esp-form)"));
  }

  function fieldOf(form, name) {
    return form.querySelector("[name='" + name + "']");
  }

  function setResult(form, text, isError) {
    var node = form.querySelector(".result");
    if (!node) { return; }
    node.textContent = text;
    node.className = "result" + (isError ? " bad" : "");
  }

  function clearErrors(form) {
    form.querySelectorAll("[data-error-for]").forEach(function (node) { node.textContent = ""; });
    setResult(form, "", false);
  }

  function showErrors(form, errors) {
    Object.keys(errors || {}).forEach(function (name) {
      var node = form.querySelector("[data-error-for='" + name + "']");
      if (node) { node.textContent = String(errors[name]); }
    });
  }

  function fillForm(form, values) {
    Object.keys(values || {}).forEach(function (name) {
      var el = fieldOf(form, name);
      if (!el || ACCOUNT_FIELDS.indexOf(name) !== -1) { return; }
      if (el.type === "checkbox") { el.checked = values[name] === true; }
      else { el.value = String(values[name]); }
    });
  }

  function collect(form) {
    var out = {};
    Array.prototype.forEach.call(form.querySelectorAll("[name]"), function (el) {
      var name = el.getAttribute("name");
      if (ACCOUNT_FIELDS.indexOf(name) !== -1) { return; }
      var kind = el.getAttribute("data-kind");
      if (kind === "bool") { out[name] = el.checked; return; }
      var raw = el.value.trim();
      // Numbers are sent as numbers when they parse; anything else is sent as
      // text so the server reports the error.
      if ((kind === "int" || kind === "float") && raw !== "" && isFinite(Number(raw))) {
        out[name] = Number(raw);
      } else {
        out[name] = raw;
      }
    });
    return out;
  }

  // The login part of the UI form. Returns null when no login change is asked.
  function accountPayload(form) {
    var current = fieldOf(form, "current_password").value;
    var pass = fieldOf(form, "new_password").value;
    if (current === "" && pass === "") { return null; }
    return {
      username: fieldOf(form, "username").value.trim(),
      current_password: current,
      new_password: pass,
      confirm: fieldOf(form, "new_password_again").value
    };
  }

  function setConfigMessage(text, isError) {
    var node = document.getElementById("config-message");
    node.textContent = text;
    node.style.color = isError ? "#b3261e" : "";
  }

  function applyUiValues(form, values) {
    var user = fieldOf(form, "username");
    if (user && values.username) { user.value = values.username; }
    var hint = document.getElementById("ui-default-password");
    if (hint) { hint.hidden = values.password_is_default !== true; }
  }

  function loadConfig() {
    fetch("/api/config", { credentials: "same-origin", cache: "no-store" })
      .then(function (r) {
        if (r.status === 401) { throw new Error("login expired: reload the page"); }
        return r.json();
      })
      .then(function (body) {
        var groups = (body && body.groups) || {};
        configForms().forEach(function (form) {
          var group = form.getAttribute("data-group");
          var info = groups[group] || {};
          if (info.values) {
            fillForm(form, info.values);
            if (group === "ui") { applyUiValues(form, info.values); }
          } else {
            setResult(form, info.error || "could not load these settings", true);
          }
        });
      })
      .catch(function (err) {
        setConfigMessage(String(err.message || err), true);
      });
  }

  function saveGroup(form) {
    var group = form.getAttribute("data-group");
    var payload = collect(form);
    var account = group === "ui" ? accountPayload(form) : null;
    clearErrors(form);
    if (account) {
      if (account.new_password !== account.confirm) {
        showErrors(form, { new_password_again: "does not match the new password" });
        setResult(form, "Fix the highlighted fields.", true);
        return;
      }
      delete account.confirm;
      Object.keys(account).forEach(function (key) { payload[key] = account[key]; });
    }
    var submit = form.querySelector("button[type='submit']");
    submit.disabled = true;
    setResult(form, "saving…", false);
    fetch("/api/config/" + group, {
      method: "POST",
      credentials: "same-origin",
      cache: "no-store",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload)
    })
      .then(function (r) {
        return r.json().catch(function () { return { ok: false, error: "unexpected response" }; })
          .then(function (body) { return { status: r.status, body: body }; });
      })
      .then(function (res) {
        var body = res.body || {};
        if (res.status === 401) {
          setResult(form, "Login expired: reload the page and log in again.", true);
          return;
        }
        if (res.status !== 200 || body.ok !== true) {
          showErrors(form, body.errors);
          setResult(form, body.errors ? "Fix the highlighted fields." : (body.error || ("save failed (" + res.status + ")")), true);
          return;
        }
        fillForm(form, body.values);
        if (group === "ui") {
          applyUiValues(form, body.values);
          ["current_password", "new_password", "new_password_again"].forEach(function (name) {
            fieldOf(form, name).value = "";
          });
        }
        setResult(form, body.message || "saved", false);
        if (account) {
          setConfigMessage("Login changed. Reloading to ask for the new login…", false);
          setTimeout(function () { location.reload(); }, 2500);
        }
      })
      .catch(function () {
        setResult(form, "Could not reach the UI. Try again.", true);
      })
      .then(function () { submit.disabled = false; });
  }

  configForms().forEach(function (form) {
    form.addEventListener("submit", function (event) {
      event.preventDefault();
      saveGroup(form);
    });
  });

  // -- ESP card (issue #199, part 2) ------------------------------------------
  // The ESP forms are separate from the config save: the server replies with
  // HTTP codes (422 field errors, 504/502/503 ESP or link failures), and the
  // password fields are cleared after a successful save and never shown back.

  function loadEspWifi() {
    var now = document.getElementById("esp-wifi-now");
    fetch("/api/esp/wifi", { credentials: "same-origin", cache: "no-store" })
      .then(function (r) {
        return r.json().catch(function () { return { ok: false, error: "unexpected response" }; })
          .then(function (body) { return { status: r.status, body: body }; });
      })
      .then(function (res) {
        if (res.status === 200 && res.body.ok === true) {
          now.textContent = "Current Wi-Fi: " + (res.body.ssid || "(none)") + ", mode " +
            (res.body.mode || "?") + ", IP " + (res.body.ip || "?") + ".";
        } else {
          now.textContent = "Current Wi-Fi: unavailable (" + (res.body.error || ("status " + res.status)) + ").";
        }
      })
      .catch(function () { now.textContent = "Current Wi-Fi: unavailable (the UI could not reach the bridge)."; });
  }

  // POST a JSON body to an ESP endpoint and show the result on the form.
  function espPost(form, url, payload, onOk) {
    var submit = form.querySelector("button[type='submit']");
    submit.disabled = true;
    setResult(form, "sending to the ESP…", false);
    fetch(url, {
      method: "POST",
      credentials: "same-origin",
      cache: "no-store",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload)
    })
      .then(function (r) {
        return r.json().catch(function () { return { ok: false, error: "unexpected response" }; })
          .then(function (body) { return { status: r.status, body: body }; });
      })
      .then(function (res) {
        var body = res.body || {};
        if (res.status === 401) {
          setResult(form, "Login expired: reload the page and log in again.", true);
        } else if (res.status === 200 && body.ok === true) {
          onOk(body);
        } else if (res.status === 422) {
          showErrors(form, body.errors);
          setResult(form, "Fix the highlighted fields.", true);
        } else {
          setResult(form, (body.error || ("failed (" + res.status + ")")) +
            (body.code ? " [" + body.code + "]" : ""), true);
        }
      })
      .catch(function () { setResult(form, "Could not reach the UI. Try again.", true); })
      .then(function () { submit.disabled = false; });
  }

  function clearPasswords(form) {
    form.querySelectorAll("input[type='password']").forEach(function (el) { el.value = ""; });
  }

  function espWifiPayload(form) {
    return {
      ssid: fieldOf(form, "ssid").value,
      pass: fieldOf(form, "pass").value,
      ip: fieldOf(form, "ip").value.trim(),
      gateway: fieldOf(form, "gateway").value.trim()
    };
  }

  var espWifiForm = document.getElementById("form-esp-wifi");
  var espOtaForm = document.getElementById("form-esp-ota");

  espWifiForm.addEventListener("submit", function (event) {
    event.preventDefault();
    clearErrors(espWifiForm);
    var ok = window.confirm("Save this Wi-Fi config? The ESP reboots to apply it. " +
      "If it cannot join the network, it starts its setup AP tankie-esp.");
    if (!ok) { return; }
    espPost(espWifiForm, "/api/esp/wifi", espWifiPayload(espWifiForm), function (body) {
      clearPasswords(espWifiForm);
      setResult(espWifiForm, body.message || "saved", false);
      loadEspWifi();
    });
  });

  document.getElementById("esp-wifi-reset").addEventListener("click", function () {
    clearErrors(espWifiForm);
    var ok = window.confirm("Reset the ESP's Wi-Fi? The ESP reboots and has no Wi-Fi " +
      "until you set it again (it then starts the setup AP tankie-esp).");
    if (!ok) { return; }
    espPost(espWifiForm, "/api/esp/wifi", { reset: true }, function (body) {
      clearPasswords(espWifiForm);
      setResult(espWifiForm, body.message || "reset", false);
      loadEspWifi();
    });
  });

  espOtaForm.addEventListener("submit", function (event) {
    event.preventDefault();
    clearErrors(espOtaForm);
    var password = fieldOf(espOtaForm, "password").value;
    if (password !== fieldOf(espOtaForm, "password_again").value) {
      showErrors(espOtaForm, { password_again: "does not match the new password" });
      setResult(espOtaForm, "Fix the highlighted fields.", true);
      return;
    }
    var payload = { user: fieldOf(espOtaForm, "user").value, password: password };
    espPost(espOtaForm, "/api/esp/ota-auth", payload, function (body) {
      clearPasswords(espOtaForm);
      setResult(espOtaForm, body.message || "saved", false);
    });
  });

  render();
  connect();
}());
