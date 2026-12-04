#!/usr/bin/env node
// Node harness for the web UI (tankie/data/script.js) — issue #32.
//
// Loads the REAL script.js in a VM sandbox with a stub WebSocket + stub
// DOM/joystick, then asserts:
//   1. every outgoing message is valid JSON (no key=value strings)
//   2. the outgoing messages are exactly the protocol-contract shapes
//      (drive / pan / tilt / stop)
//   3. the incoming state/ack/error/watchdog/hello messages are handled
//      (fields rendered, status hints shown, no exceptions)
//
// Usage: node tests/web_ui_harness.js
'use strict';

const fs = require('fs');
const path = require('path');
const vm = require('vm');

const scriptSrc = fs.readFileSync(
  path.join(__dirname, '..', 'tankie', 'data', 'script.js'), 'utf8');

// --- stubs -----------------------------------------------------------------
const sent = [];                 // every websocket.send() payload
let ws;                          // the stub WebSocket instance

class StubWebSocket {
  constructor(url) {
    this.url = url;
    this.readyState = StubWebSocket.OPEN;
    StubWebSocket.last = this;
  }
  send(payload) { sent.push(payload); }
  // test hook: deliver an incoming frame
  _receive(text) {
    if (this.onmessage) this.onmessage({ data: text });
  }
}
StubWebSocket.CONNECTING = 0;
StubWebSocket.OPEN = 1;
StubWebSocket.CLOSING = 2;
StubWebSocket.CLOSED = 3;

const elements = {};
function el(id) {
  if (!elements[id]) elements[id] = { id, value: '', textContent: '', src: '',
                                     style: {}, onerror: null };
  return elements[id];
}

const joy1 = { x: 0, y: 0 };
const joy2 = { x: 0, y: 0 };
function JoyStick(div, param) {
  return {
    GetX: () => (div === 'joy1Div' ? joy1.x : joy2.x),
    GetY: () => (div === 'joy1Div' ? joy1.y : joy2.y),
  };
}

const timers = [];
let timerSeq = 0;
const POLL_MS = 50;              // joystick poll interval in script.js
let loadListener = null;
// Every listener registered on window / document, by event type (issue #148
// fail-safe: blur, pagehide, visibilitychange).
const winListeners = {};
const docListeners = {};
function addListener(table, ev, fn) {
  (table[ev] = table[ev] || []).push(fn);
}
const sandbox = {
  console,
  // `battery` is a free global in script.js (browser implicit global by id);
  // expose the same object the DOM stub returns for it.
  battery: el('battery'),
  window: {
    addEventListener: (ev, fn) => {
      if (ev === 'load') loadListener = fn;
      addListener(winListeners, ev, fn);
    },
    location: { hostname: 'tankie.local' },
  },
  document: {
    getElementById: (id) => el(id),
    addEventListener: (ev, fn) => addListener(docListeners, ev, fn),
    visibilityState: 'visible',
  },
  WebSocket: StubWebSocket,
  JoyStick,
  setInterval: (fn, ms) => { const id = ++timerSeq; timers.push({ id, fn, ms }); return id; },
  clearInterval: (id) => {
    const i = timers.findIndex((t) => t.id === id);
    if (i !== -1) timers.splice(i, 1);
  },
  setTimeout: (fn, ms) => 0,
  clearTimeout: () => {},
};
sandbox.window.WebSocket = StubWebSocket;
sandbox.globalThis = sandbox;

vm.createContext(sandbox);
vm.runInContext(scriptSrc, sandbox, { filename: 'script.js' });
if (loadListener) loadListener();   // fires initWebSocket() (stub connects)

// --- helpers ----------------------------------------------------------------
let failures = 0;
function check(cond, what) {
  if (cond) {
    console.log('  PASS  ' + what);
  } else {
    console.error('  FAIL  ' + what);
    failures++;
  }
}
// One joystick poll: runs only the 50 ms pollers, not the drive re-send timer.
function tick() {
  for (const t of timers.slice()) if (t.ms === POLL_MS) t.fn();
}
// Fire only the drive re-send timer(s) (issue #148), not the joystick pollers.
function fireKeepAlive() {
  for (const t of timers.slice()) if (t.ms !== POLL_MS) t.fn();
}
function keepAliveTimerCount() {
  return timers.filter((t) => t.ms !== POLL_MS).length;
}
function lastSent() { return sent[sent.length - 1]; }
function assertAllJson() {
  let ok = true;
  for (const p of sent) { try { JSON.parse(p); } catch (e) { ok = false; } }
  check(ok, 'every sent payload is valid JSON');
}
function assertNoKeyValue() {
  let ok = true;
  for (const p of sent) {
    if (/^[a-z]+=(-?\d+)/i.test(p)) { console.error('    key=value: ' + p); ok = false; }
  }
  check(ok, 'no key=value messages sent');
}

// --- T1: joy1 drive -> {"cmd":"drive",...} ---------------------------------
console.log('T1: joy1 drive -> contract drive object');
sent.length = 0;
joy1.x = 50; joy1.y = 50;   // steer=127, speed=127
tick();
const driveMsgs = sent.filter((p) => p.startsWith('{"cmd":"drive"'));
assertAllJson();
check(driveMsgs.length === 1, 'exactly one drive message sent');
check(driveMsgs[0] === '{"cmd":"drive","speed":127,"steer":127}',
      'drive object is exact contract shape: ' + driveMsgs[0]);
assertNoKeyValue();

// --- T2: joy1 partial change -> new drive object ----------------------------
console.log('T2: joy1 change -> new drive object');
sent.length = 0;
joy1.y = 0;                  // speed=0, steer=127 (still non-zero -> drive)
tick();
const d2 = sent.filter((p) => p.startsWith('{"cmd":"drive"'));
check(d2.length === 1 && d2[0] === '{"cmd":"drive","speed":0,"steer":127}',
      'drive object after change: ' + d2[0]);

// --- T3: joy1 returns to center -> {"cmd":"stop"} ---------------------------
console.log('T3: joy1 center-return -> stop command');
sent.length = 0;
joy1.x = 0;                  // steer=0, speed=0 (was non-zero -> stop)
tick();
check(lastSent() === '{"cmd":"stop"}', 'stop object sent: ' + lastSent());
// A second tick at center must NOT re-send stop (single emission).
sent.length = 0;
tick();
check(sent.length === 0, 'no duplicate stop on repeated center ticks');

// --- T4: joy2 pan/tilt -> {"cmd":"pan"/"tilt","angle":N} --------------------
console.log('T4: joy2 pan/tilt -> contract pan/tilt objects');
sent.length = 0;
joy2.x = 50; joy2.y = 50;    // pan=135, tilt=45
tick();
check(sent.length === 2, 'two messages (pan + tilt)');
check(sent[0] === '{"cmd":"pan","angle":135}', 'pan object: ' + sent[0]);
check(sent[1] === '{"cmd":"tilt","angle":45}', 'tilt object: ' + sent[1]);
assertNoKeyValue();

// --- T5: incoming state -> all fields rendered ------------------------------
console.log('T5: incoming state -> fields rendered');
ws = StubWebSocket.last;
ws._receive('{"type":"state","seq":7,"battery":7.42,"speed":50,"steer":0,"pan":90,"tilt":30,"net_mode":"sta","net_ip":"192.168.1.42"}');
check(el('battery').value === 7.42, 'battery rendered: ' + el('battery').value);
check(String(el('joy1Speed').value) === '50', 'speed rendered: ' + el('joy1Speed').value);
check(String(el('joy1Steer').value) === '0', 'steer rendered: ' + el('joy1Steer').value);
check(String(el('joy2Pan').value) === '90', 'pan rendered: ' + el('joy2Pan').value);
check(String(el('joy2Tilt').value) === '30', 'tilt rendered: ' + el('joy2Tilt').value);
// Issue #46: net_mode + net_ip rendered into the #netStatus field.
check(String(el('netStatus').value) === 'sta 192.168.1.42',
      'netStatus rendered: ' + el('netStatus').value);

// --- T6: incoming ack/error/watchdog/hello ----------------------------------
console.log('T6: incoming ack/error/watchdog/hello');
ws._receive('{"type":"ack","seq":8}');
ws._receive('{"type":"error","seq":9,"code":"range","field":"speed"}');
check(el('status').textContent.indexOf('error: range') === 0,
      'error hint shown: ' + el('status').textContent);
ws._receive('{"type":"watchdog"}');
check(el('status').textContent === 'watchdog: motors stopped',
      'watchdog hint shown: ' + el('status').textContent);
ws._receive('{"type":"hello","proto":1,"fw":"v0.1-serial"}');
ws._receive('not json at all');          // must not throw
ws._receive('{"type":"unknown"}');       // must not throw
console.log('  PASS  no exceptions on ack/error/watchdog/hello/garbage');

// --- T7: send() during CLOSED is a no-op (reconnect window) -----------------
console.log('T7: send() while socket closed is a no-op');
ws.readyState = StubWebSocket.CLOSED;
sent.length = 0;   // clear T4 leftovers before asserting on this tick
let threw = false;
try { joy1.x = 10; tick(); } catch (e) { threw = true; }
check(!threw, 'no exception thrown');
if (sent.length) console.log('  debug: sent while closed:', JSON.stringify(sent));
check(sent.length === 0, 'nothing sent while closed');

// --- T8: stream button hidden until the Pi provides a stream_url (issue #51)
console.log('T8: stream button hidden until the Pi provides a stream_url');
// Fresh context assumption: script.js starts with streamUrl=null and the
// button hidden (onLoad ran updateStreamButton()).
check(el('streamBtn').style.display === 'none',
      'button hidden before any stream_url: display=' + el('streamBtn').style.display);
// A state message WITHOUT stream_url must not reveal the button.
ws = StubWebSocket.last;
ws._receive('{"type":"state","seq":10,"battery":7.4,"speed":0,"steer":0,"pan":90,"tilt":90,"net_mode":"sta","net_ip":"192.168.1.42"}');
check(el('streamBtn').style.display === 'none',
      'button still hidden with no stream_url field');
// connectStream() with no URL is a safe no-op (no null src).
const srcBefore = el('videoStream').src;
sandbox.connectStream();
check(el('videoStream').src === srcBefore,
      'connectStream() is a no-op without a stream_url');

// --- T9: state with stream_url -> button visible + iframe pointed at it
console.log('T9: state with stream_url -> button visible + iframe src set');
ws._receive('{"type":"state","seq":11,"battery":7.4,"speed":0,"steer":0,"pan":90,"tilt":90,"net_mode":"sta","net_ip":"192.168.1.42","stream_url":"http://192.168.1.42:8889/cam/"}');
check(el('streamBtn').style.display === '',
      'button revealed once stream_url seen: display=' + JSON.stringify(el('streamBtn').style.display));
check(sandbox.streamUrl === 'http://192.168.1.42:8889/cam/',
      'streamUrl cached: ' + sandbox.streamUrl);
sandbox.connectStream();
check(el('videoStream').src === 'http://192.168.1.42:8889/cam/',
      'iframe src set to the Pi stream URL: ' + el('videoStream').src);
check(el('streamBtn').value === 'Stop video stream',
      'button label -> Stop video stream');
// Toggling off restores the placeholder.
sandbox.connectStream();
check(el('videoStream').src === '/tankie.png',
      'iframe src reset to placeholder on stop: ' + el('videoStream').src);
check(el('streamBtn').value === 'Start video stream',
      'button label -> Start video stream');

// --- T10: a dead stream (iframe onerror) resets the button (issue #51)
console.log('T10: iframe onerror resets the stream button');
sandbox.connectStream();   // stream on again
check(el('streamBtn').value === 'Stop video stream', 'stream re-enabled');
// Simulate the browser failing to load the (dead) stream.
if (el('videoStream').onerror) el('videoStream').onerror();
check(el('videoStream').src === '/tankie.png',
      'iframe src reset after onerror: ' + el('videoStream').src);
check(el('streamBtn').value === 'Start video stream',
      'button reset to Start after onerror');

// --- T11: drive re-sent while held, stopped on release / socket close (#148)
console.log('T11: held stick re-sends drive periodically (issue #148)');
const sock = StubWebSocket.last;
sock.readyState = StubWebSocket.OPEN;
joy1.x = 0; joy1.y = 0;
sent.length = 0;
tick();                                  // centre (clears T7 leftovers)
check(keepAliveTimerCount() === 0, 'no re-send timer at centre');
sent.length = 0;

joy1.x = 50; joy1.y = 50;                // held off-centre: 127/127
tick();
check(sent.length === 1 && sent[0] === '{"cmd":"drive","speed":127,"steer":127}',
      'drive sent on stick move: ' + sent[0]);
check(keepAliveTimerCount() === 1, 'exactly one re-send timer while held');
const keepAliveTimer = timers.find((t) => t.ms !== POLL_MS);
const keepAliveMs = keepAliveTimer ? keepAliveTimer.ms : 0;
check(keepAliveMs >= 250 && keepAliveMs <= 500,
      're-send interval in 250-500 ms: ' + keepAliveMs);
sent.length = 0;
fireKeepAlive(); fireKeepAlive(); fireKeepAlive();
check(sent.length === 3 &&
      sent.every((p) => p === '{"cmd":"drive","speed":127,"steer":127}'),
      'held stick re-sends the same drive object periodically: ' + JSON.stringify(sent));

// A further stick change while the timer runs must not add a second timer.
joy1.x = 40;                             // steer=101, speed=127
tick();
check(keepAliveTimerCount() === 1, 'no duplicate re-send timer on stick change');
sent.length = 0;
fireKeepAlive();
check(sent.length === 1 && sent[0] === '{"cmd":"drive","speed":127,"steer":101}',
      're-send uses the latest drive values: ' + sent[0]);

// Release: explicit stop, then no further non-zero drive.
joy1.x = 0; joy1.y = 0;
sent.length = 0;
tick();
check(lastSent() === '{"cmd":"stop"}', 'release sends stop: ' + lastSent());
check(keepAliveTimerCount() === 0, 're-send timer stopped on release');
sent.length = 0;
fireKeepAlive(); tick();
check(sent.length === 0, 'nothing re-sent after release');

// Socket close stops the re-send; nothing goes out while closed.
joy1.x = 50; joy1.y = 50;
tick();
check(keepAliveTimerCount() === 1, 're-send timer running again while held');
sock.onclose({});
check(keepAliveTimerCount() === 0, 're-send timer stopped on socket close');
sock.readyState = StubWebSocket.CLOSED;
sent.length = 0;
fireKeepAlive();
check(sent.length === 0, 'no re-send after socket close');
// A timer started while closed must still not send (send guarded on OPEN).
joy1.x = 30;
tick();
sent.length = 0;
fireKeepAlive();
check(sent.length === 0, 'no re-send while socket is not OPEN');
joy1.x = 0; joy1.y = 0;
tick();                                  // leave the stick centred

// --- T12: fail-safe on hidden / blur / pagehide, latch until centre (#148) --
console.log('T12: page hidden / blur / pagehide force a stop, latched until centred');
const DRIVE_127_127 = '{"cmd":"drive","speed":127,"steer":127}';
function fireAll(table, ev, arg) {
  for (const fn of table[ev] || []) fn(arg);
}
const failSafeCases = [
  { name: 'visibility hidden', fire() {
      sandbox.document.visibilityState = 'hidden';
      fireAll(docListeners, 'visibilitychange', {});
      sandbox.document.visibilityState = 'visible';
  } },
  { name: 'window blur', fire() { fireAll(winListeners, 'blur', {}); } },
  { name: 'pagehide', fire() { fireAll(winListeners, 'pagehide', {}); } },
];
const failSafeSock = StubWebSocket.last;
failSafeSock.readyState = StubWebSocket.OPEN;
joy1.x = 0; joy1.y = 0;
tick();                                  // centred
sent.length = 0;
fireAll(winListeners, 'blur', {});       // idle: nothing to stop
check(sent.length === 0, 'fail-safe while idle sends nothing');
joy1.x = 50; joy1.y = 50;                // no centre-return needed after idle blur
tick();
check(sent.length === 1 && sent[0] === '{"cmd":"drive","speed":127,"steer":127}',
      'idle blur does not latch: next deflection drives: ' + JSON.stringify(sent));
joy1.x = 0; joy1.y = 0;
tick();
sent.length = 0;
// A second fail-safe event must not clear an existing latch.
joy1.x = 50; joy1.y = 50;
tick();                                  // driving
fireAll(winListeners, 'blur', {});       // latched (stop sent)
fireAll(winListeners, 'blur', {});       // lastSpeed is 0 now, stick still held
sent.length = 0;
tick();
check(sent.length === 0, 'repeated blur keeps the latch: ' + JSON.stringify(sent));
check(String(el('joy1Speed').value) === '127',
      'speed readout tracks the stick while latched: ' + el('joy1Speed').value);
joy1.x = 0; joy1.y = 0;
tick();                                  // centred poll clears the latch
check(String(el('joy1Speed').value) === '0', 'speed readout back at 0');
sent.length = 0;
for (const c of failSafeCases) {
  joy1.x = 50; joy1.y = 50;
  tick();                                // held: drive 127/127, timer running
  sent.length = 0;
  c.fire();
  check(sent.length === 1 && sent[0] === '{"cmd":"stop"}',
        c.name + ': stop sent while held: ' + JSON.stringify(sent));
  check(keepAliveTimerCount() === 0, c.name + ': re-send timer stopped');
  sent.length = 0;
  fireKeepAlive(); tick();
  joy1.x = 40;                           // still deflected, values changed
  tick();
  check(sent.length === 0, c.name + ': latched - no drive while still deflected');
  joy1.x = 0; joy1.y = 0;                // physically back to centre
  tick();
  check(sent.length === 0 && keepAliveTimerCount() === 0,
        c.name + ': centring after latch sends nothing');
  joy1.x = 50; joy1.y = 50;              // moved again
  sent.length = 0;
  tick();
  check(sent.length === 1 && sent[0] === DRIVE_127_127,
        c.name + ': driving resumes after centre + move: ' + JSON.stringify(sent));
  check(keepAliveTimerCount() === 1, c.name + ': re-send timer restarted');
  joy1.x = 0; joy1.y = 0;
  tick();                                // leave centred for the next case
  sent.length = 0;
}

// --- T13: reconnect while held re-sends drive and restarts keep-alive (#148)
console.log('T13: reconnect while held -> drive re-sent, keep-alive restarted');
const sockA = StubWebSocket.last;
sockA.readyState = StubWebSocket.OPEN;
joy1.x = 50; joy1.y = 50;
tick();
check(keepAliveTimerCount() === 1, 'held before disconnect: re-send timer running');
sockA.onclose({});
sockA.readyState = StubWebSocket.CLOSED;
check(keepAliveTimerCount() === 0, 'socket close stops the re-send timer');
sandbox.initWebSocket();                 // reconnect (what onClose schedules)
const sockB = StubWebSocket.last;
check(sockB !== sockA, 'a new socket was opened');
sockB.onopen({});
sent.length = 0;
tick();                                  // stick still held
check(sent.length === 1 && sent[0] === DRIVE_127_127,
      'held stick re-sent on the new socket: ' + JSON.stringify(sent));
check(keepAliveTimerCount() === 1, 'keep-alive restarted after reconnect');
sent.length = 0;
fireKeepAlive();
check(sent.length === 1 && sent[0] === DRIVE_127_127,
      'keep-alive re-sends after reconnect');
// Fail-safe right after a reconnect, before the poll re-sent the held stick
// (onOpen cleared lastSpeed/lastSteer): still stops and latches.
sockB.onclose({});
sockB.readyState = StubWebSocket.CLOSED;
sandbox.initWebSocket();
const sockB2 = StubWebSocket.last;
sockB2.onopen({});
sockB2.readyState = StubWebSocket.OPEN;
sent.length = 0;
fireAll(winListeners, 'blur', {});
check(sent.length === 1 && sent[0] === '{"cmd":"stop"}',
      'blur right after reconnect with stick held sends stop: ' + JSON.stringify(sent));
sent.length = 0;
tick();
check(sent.length === 0, 'blur right after reconnect latches the held stick');
joy1.x = 0; joy1.y = 0;
tick();
joy1.x = 50; joy1.y = 50;
tick();                                  // driving again on sockB2
const sockBPrev = sockB2;
// Reconnect must not bypass the latch: forceStop, then reopen while deflected.
fireAll(winListeners, 'blur', {});
sockBPrev.onclose({});
sockBPrev.readyState = StubWebSocket.CLOSED;
sandbox.initWebSocket();
const sockC = StubWebSocket.last;
sockC.onopen({});
sent.length = 0;
tick();
check(sent.length === 0, 'latched stick is not re-sent on reconnect');
joy1.x = 0; joy1.y = 0;
tick();
sent.length = 0;

// --- T14: joy.js release-path patches (#148), joy.js loaded in its own vm ----
console.log('T14: joy.js releases the stick on touchcancel, all touches, blur, buttons=0');
const joySrc = fs.readFileSync(
  path.join(__dirname, '..', 'tankie', 'data', 'joy.js'), 'utf8');
function makeCanvas() {
  const listeners = {};
  return {
    width: 0, height: 0, id: '', offsetLeft: 0, offsetTop: 0,
    offsetParent: { tagName: 'BODY', offsetLeft: 0, offsetTop: 0 },
    listeners,
    addEventListener: (ev, fn) => addListener(listeners, ev, fn),
    getContext: () => ({
      beginPath() {}, arc() {}, stroke() {}, fill() {}, clearRect() {},
      createRadialGradient: () => ({ addColorStop() {} }),
    }),
  };
}
// touch=true: the device reports 'ontouchstart' (touch branch); false: mouse.
function makeJoyEnv(touch) {
  const docL = {};
  const winL = {};
  const canvases = [];
  const doc = {
    documentElement: touch ? { ontouchstart: null } : {},
    getElementById: () => ({ style: {}, clientWidth: 200, clientHeight: 200,
                             appendChild() {} }),
    createElement: () => { const c = makeCanvas(); canvases.push(c); return c; },
    addEventListener: (ev, fn) => addListener(docL, ev, fn),
  };
  const joyCtx = vm.createContext({
    console, Math, document: doc,
    window: { addEventListener: (ev, fn) => addListener(winL, ev, fn) },
  });
  vm.runInContext(joySrc, joyCtx, { filename: 'joy.js' });
  const sticks = [
    new joyCtx.JoyStick('joy1Div', { title: 'joystick1' }),
    new joyCtx.JoyStick('joy2Div', { title: 'joystick2' }),
  ];
  return { docL, winL, canvases, sticks };
}
const xOf = (stick) => Number(stick.GetX());

// Touch branch.
{
  const T = makeJoyEnv(true);
  const [joy1s, joy2s] = T.sticks;
  const [c1, c2] = T.canvases;
  const touchDown = (canvas, id) => canvas.listeners.touchstart[0]({
    targetTouches: [{ identifier: id, target: canvas }],
  });
  const touchMove = (canvas, id, x, y) => fireAll(T.docL, 'touchmove', {
    targetTouches: [{ identifier: id, target: canvas, pageX: x, pageY: y }],
  });

  touchDown(c1, 7);
  touchMove(c1, 7, 150, 100);
  check(xOf(joy1s) > 0, 'touch: joy1 deflected by its touch');
  fireAll(T.docL, 'touchcancel', { changedTouches: [{ identifier: 7 }] });
  check(xOf(joy1s) === 0, 'touchcancel releases the stick: x=' + joy1s.GetX());

  touchDown(c1, 7);
  touchMove(c1, 7, 150, 100);
  touchDown(c2, 9);
  touchMove(c2, 9, 50, 100);
  check(xOf(joy1s) > 0 && xOf(joy2s) < 0, 'both sticks deflected');
  // Both thumbs lift in one event; joy2's touch is listed first.
  fireAll(T.docL, 'touchend', { changedTouches: [{ identifier: 9 }, { identifier: 7 }] });
  check(xOf(joy1s) === 0, 'both lifted in one event: joy1 released: x=' + joy1s.GetX());
  check(xOf(joy2s) === 0, 'both lifted in one event: joy2 released: x=' + joy2s.GetX());
}

// Mouse branch.
{
  const M = makeJoyEnv(false);
  const [m1] = M.sticks;
  const mc = M.canvases[0];
  mc.listeners.mousedown[0]({});
  fireAll(M.docL, 'mousemove', { pageX: 150, pageY: 100, buttons: 1 });
  check(xOf(m1) > 0, 'mouse: stick deflected while button held');
  fireAll(M.winL, 'blur', {});
  check(xOf(m1) === 0, 'window blur releases the mouse stick: x=' + m1.GetX());

  mc.listeners.mousedown[0]({});
  fireAll(M.docL, 'mousemove', { pageX: 150, pageY: 100, buttons: 1 });
  fireAll(M.docL, 'mousemove', { pageX: 150, pageY: 100, buttons: 0 });
  check(xOf(m1) === 0, 'mousemove with no button held releases (mouseup lost)');
}

// --- final ------------------------------------------------------------------
console.log('');
if (failures === 0) {
  console.log('ALL WEB-UI HARNESS CHECKS PASSED');
  process.exit(0);
} else {
  console.error(failures + ' CHECK(S) FAILED');
  process.exit(1);
}
