#!/usr/bin/env python3
# ---------------------------------------------------------------------------
# Offline test for raspberry_pi/flash_ota.sh against an ESP mock that uses
# HTTP Digest auth (issue #201 follow-up). No device, no network beyond
# 127.0.0.1.
#
# The mock models ElegantOTA 4.0.0 + ESPAsyncWebServer 3.1.0 as the user saw
# them on the real ESP8266 (Digest challenge, Basic refused): the guarded routes
# answer 401 with "WWW-Authenticate: Digest realm=asyncesp, qop=auth" to a
# missing or Basic Authorization header, and accept the Digest response
# (RFC 2617 / 7616, MD5, qop=auth). It is a model, not the device. /ota/metadata is unguarded. /ota/upload checks the multipart
# file's MD5 against the hash given to /ota/start. After a successful upload
# the mock drops connections for a moment to imitate the reboot.
#
# Checks:
#   - the Digest login works for every step (metadata, start, upload,
#     powersave), for fr and fs, with a password that needs escaping
#     (quote, backslash, colon, space)
#   - the rate-limited fs upload arrives complete, after the challenge, and
#     takes at least about size/rate seconds (--limit-rate still applies)
#   - a wrong password fails with a clear 401 message
#   - a password with a newline is refused before any request is sent
#   - the password never appears in curl's argv, in any /proc cmdline sampled
#     while the script runs, or in the script's output
#
# Needs python3 and curl (and md5sum, bash) on PATH. Without them the test
# prints SKIP and exits 0. Run: python3 tests/ota_digest_mock_test.py
# If /etc/tankie/flash.env is readable (run as root on the Pi), it overrides
# OTA_USER/OTA_PASS, so run this test on a dev machine or in CI.
# ---------------------------------------------------------------------------
import hashlib
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.environ.get("OTA_SCRIPT", os.path.join(REPO, "raspberry_pi", "flash_ota.sh"))
FLASH_CONF = os.path.join(REPO, "raspberry_pi", "conf", "flash.conf")
REALM = "asyncesp"
GUARDED = ("/update", "/ota/start", "/ota/upload", "/ota/powersave")
META = {"hw": "ESP8266", "ar": True, "fwa": 1712128, "fsa": 2072576, "fwu": 1}
RATE = "16k"
RATE_BPS = 16 * 1024
USER = "Tankie"
# Chosen to need curl-config escaping: quote, backslash, colon, space.
PASSWORD = 'Tk"x\\y:z 9'


def md5hex(data):
    if isinstance(data, str):
        data = data.encode()
    return hashlib.md5(data).hexdigest()


def fail(msg):
    print(f"[ota_digest_mock_test] FAIL: {msg}", file=sys.stderr)
    sys.exit(1)


class Mock:
    """Shared state of the fake ESP. Every field is read/written under lock."""

    def __init__(self, user, password, reboot_secs=2.0):
        self.user = user
        self.password = password
        self.reboot_secs = reboot_secs
        self.lock = threading.Lock()
        self.nonces = set()
        self.reboot_until = 0.0
        self.start = None        # (mode, md5) from the last authorized /ota/start
        self.uploads = []        # authorized, accepted uploads
        self.powersave = []      # values of authorized /ota/powersave calls
        self.requests = []       # every request, for the report

    def record(self, **kw):
        with self.lock:
            self.requests.append(kw)


def parse_digest(header):
    params = {}
    for key, quoted, bare in re.findall(r'(\w+)=(?:"([^"]*)"|([^,\s]*))', header[len("Digest "):]):
        params[key] = quoted if quoted else bare
    return params


def make_handler(mock):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "ESP-mock"

        def log_message(self, *args):
            pass

        def _read_body(self):
            n = int(self.headers.get("Content-Length") or 0)
            t0 = time.monotonic()
            data = self.rfile.read(n) if n else b""
            return data, time.monotonic() - t0

        def _reply(self, code, body=b"", ctype="text/plain", headers=()):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            for key, value in headers:
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(body)

        def _authed(self, method, target):
            header = self.headers.get("Authorization", "")
            if not header.startswith("Digest "):   # missing or Basic: refused
                return False
            p = parse_digest(header)
            with mock.lock:
                nonce_ok = p.get("nonce") in mock.nonces
            if p.get("username") != mock.user or p.get("realm") != REALM or not nonce_ok:
                return False
            if p.get("qop") != "auth" or p.get("uri") != target:
                return False
            ha1 = md5hex(f"{mock.user}:{REALM}:{mock.password}")
            ha2 = md5hex(f"{method}:{target}")
            expected = md5hex(f"{ha1}:{p.get('nonce')}:{p.get('nc')}:{p.get('cnonce')}:auth:{ha2}")
            return secrets.compare_digest(expected, p.get("response", ""))

        def _challenge(self):
            nonce = secrets.token_hex(16)
            with mock.lock:
                mock.nonces.add(nonce)
            value = (f'Digest realm="{REALM}", qop="auth", nonce="{nonce}", '
                     f'opaque="{secrets.token_hex(8)}"')
            self._reply(401, b"Unauthorized", headers=[("WWW-Authenticate", value)])

        @staticmethod
        def _file_part(body, boundary):
            for part in body.split(b"--" + boundary):
                head, sep, data = part.partition(b"\r\n\r\n")
                if sep and b'name="file"' in head:
                    return data[:-2] if data.endswith(b"\r\n") else data
            return None

        def _handle(self, method):
            target = self.path
            url = urlsplit(target)
            if time.monotonic() < mock.reboot_until:   # simulated reboot: no answer
                self.close_connection = True
                return
            body, read_secs = self._read_body()        # always consume the body
            authed = url.path not in GUARDED or self._authed(method, target)
            mock.record(method=method, path=url.path, authed=authed,
                        size=len(body), read_secs=round(read_secs, 3))
            if not authed:
                return self._challenge()
            query = parse_qs(url.query)
            if url.path == "/ota/metadata":
                return self._reply(200, json.dumps(META).encode(), "application/json")
            if url.path == "/update":
                return self._reply(200, b"<html>ElegantOTA</html>", "text/html")
            if url.path == "/ota/powersave":
                with mock.lock:
                    mock.powersave.append(query.get("on", [""])[0])
                return self._reply(200, b"OK")
            if url.path == "/ota/start" and method == "GET":
                mode = query.get("mode", [""])[0]
                digest = query.get("hash", [""])[0]
                if mode not in ("fr", "fs") or not re.fullmatch(r"[0-9a-f]{32}", digest):
                    return self._reply(400, b"bad mode or hash")
                with mock.lock:
                    mock.start = (mode, digest)
                return self._reply(200, b"OK")
            if url.path == "/ota/upload" and method == "POST":
                ctype = self.headers.get("Content-Type", "")
                m = re.search(r'boundary="?([^";]+)"?', ctype)
                part = self._file_part(body, m.group(1).encode()) if m else None
                with mock.lock:
                    start = mock.start
                if part is None or start is None or md5hex(part) != start[1]:
                    return self._reply(400, b"ERROR: md5 mismatch or no start")
                with mock.lock:
                    mock.uploads.append({"mode": start[0], "md5": md5hex(part),
                                         "size": len(part), "read_secs": round(read_secs, 3)})
                    mock.reboot_until = time.monotonic() + mock.reboot_secs
                return self._reply(200, b"OK")
            return self._reply(404, b"not found")

        def do_GET(self):
            self._handle("GET")

        def do_POST(self):
            self._handle("POST")

    return Handler


def start_mock(password):
    mock = Mock(USER, password)
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(mock))
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return mock, server, f"http://127.0.0.1:{server.server_address[1]}"


def basic_is_refused(base):
    """The mock must refuse Basic credentials, like the real ESP does."""
    import base64
    req = urllib.request.Request(base + "/ota/powersave?on=true", headers={
        "Authorization": "Basic " + base64.b64encode(f"{USER}:{PASSWORD}".encode()).decode()})
    try:
        urllib.request.urlopen(req, timeout=5)
    except urllib.error.HTTPError as exc:
        return exc.code == 401 and exc.headers.get("WWW-Authenticate", "").startswith("Digest ")
    return False


def make_env(tmp, base, password, user=USER, extra=None):
    """Sketch + prebuilt images in tmp, a fake arduino-cli, a logging curl wrapper."""
    sketch = os.path.join(tmp, "sketch")
    os.makedirs(os.path.join(sketch, "data"))
    for name in ("tankie.ino", "tankie.h", "tankie.cpp"):
        path = os.path.join(sketch, name)
        with open(path, "w") as fh:
            fh.write("// test sketch\n")
        os.utime(path, (946684800, 946684800))   # 2000-01-01: older than the images
    with open(os.path.join(sketch, "data", "index.html"), "w") as fh:
        fh.write("<html></html>\n")
    out = os.path.join(tmp, "out")
    os.makedirs(out)
    with open(os.path.join(out, "tankie.ino.bin"), "wb") as fh:
        fh.write(secrets.token_bytes(32 * 1024))
    with open(os.path.join(out, "tankie.ino.data.bin"), "wb") as fh:
        fh.write(secrets.token_bytes(48 * 1024))
    bindir = os.path.join(tmp, "bin")
    os.makedirs(bindir)
    with open(os.path.join(bindir, "arduino-cli"), "w") as fh:
        fh.write("#!/bin/sh\nexit 1\n")
    real_curl = shutil.which("curl")
    log = os.path.join(tmp, "curl-argv.log")
    with open(os.path.join(bindir, "curl"), "w") as fh:
        fh.write(
            "#!/usr/bin/env bash\n"
            "{ printf 'CALL'; for a in \"$@\"; do printf '\\037%s' \"$a\"; done; printf '\\n'; } >> \"$CURL_LOG\"\n"
            "prev=''\n"
            "for a in \"$@\"; do\n"
            "  if [ \"$prev\" = '-K' ]; then printf 'CFG %s mode=%s\\n' \"$a\" \"$(stat -c %a \"$a\")\" >> \"$CURL_LOG\"; fi\n"
            "  prev=\"$a\"\n"
            "done\n"
            f"exec '{real_curl}' \"$@\"\n")
    os.chmod(os.path.join(bindir, "curl"), 0o755)
    os.chmod(os.path.join(bindir, "arduino-cli"), 0o755)
    env = dict(os.environ)
    env.update({
        "PATH": bindir + os.pathsep + env.get("PATH", ""),
        "CURL_LOG": log,
        "TANKIE_FLASH_CONF": FLASH_CONF,
        "TANKIE_SKETCH_DIR": sketch,
        "TANKIE_FLASH_DIR": out,
        "TANKIE_SERIAL_PORT": os.path.join(tmp, "no-serial"),   # never touch a real UART
        "BRIDGE_SOCK": os.path.join(tmp, "no-bridge.sock"),
        "OTA_URL": base + "/update",
        "OTA_USER": user,
        "OTA_PASS": password,
        "OTA_UPDATE_FILESYSTEM": "true",
        "OTA_UPLOAD_RATE": RATE,
        "OTA_RETRY_COUNT": "1",
        "OTA_REBOOT_TIMEOUT": "30",
    })
    env.update(extra or {})
    return env, log


def proc_cmdlines_containing(needle):
    """Every /proc/<pid>/cmdline that contains needle (bytes)."""
    hits = []
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as fh:
                if needle in fh.read():
                    hits.append(pid)
        except OSError:
            pass
    return hits


def run_script(env):
    """Run flash_ota.sh; scan /proc while it runs. Returns (rc, output, curl_seen)."""
    proc = subprocess.Popen(["bash", SCRIPT], env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT)
    seen_curl = 0
    leaked = []
    needle = PASSWORD.encode()
    while proc.poll() is None:
        seen_curl += len(proc_cmdlines_containing(b"curl"))   # samples of a running curl
        leaked += proc_cmdlines_containing(needle)
        time.sleep(0.02)
    out = proc.stdout.read().decode(errors="replace")
    if leaked:
        fail(f"the password showed up in /proc cmdline of pid(s) {sorted(set(leaked))}")
    return proc.returncode, out, seen_curl


def read_log(log):
    if not os.path.exists(log):
        return []
    with open(log, "rb") as fh:
        return fh.read().decode(errors="replace").splitlines()


def main():
    for tool in ("curl", "md5sum", "bash"):
        if shutil.which(tool) is None:
            print(f"[ota_digest_mock_test] SKIP: {tool} not found")
            return 0
    if not os.path.isdir("/proc/self"):
        print("[ota_digest_mock_test] SKIP: no /proc (the process-list check needs Linux)")
        return 0
    if not os.path.isfile(SCRIPT):
        fail(f"script not found: {SCRIPT}")

    # --- (1) the mock refuses Basic --------------------------------------
    mock, server, base = start_mock(PASSWORD)
    try:
        if not basic_is_refused(base):
            fail("the mock must refuse Basic credentials with a Digest challenge")
        print("[ota_digest_mock_test] OK  : mock refuses Basic, challenges with Digest")

        # --- (2) good login, both steps, escaped password ------------------
        tmp = tempfile.mkdtemp(prefix="ota-digest-")
        try:
            env, log = make_env(tmp, base, PASSWORD)
            t0 = time.monotonic()
            rc, out, curl_seen = run_script(env)
            elapsed = time.monotonic() - t0
            if rc != 0:
                fail(f"flash_ota.sh exited {rc}:\n{out}")
            if "OK: OTA flash complete" not in out:
                fail(f"no completion line in the output:\n{out}")
            if PASSWORD in out:
                fail("the password was printed")
            if [u["mode"] for u in mock.uploads] != ["fr", "fs"]:
                fail(f"expected uploads fr then fs, got {mock.uploads}")
            fs = mock.uploads[1]
            if fs["size"] != 48 * 1024:
                fail(f"fs upload arrived incomplete: {fs['size']} bytes")
            # --limit-rate must still apply: 48 KiB at 16 KiB/s takes about 3 s.
            want = fs["size"] / RATE_BPS
            if fs["read_secs"] < 0.6 * want:
                fail(f"fs upload was not rate-limited: {fs['read_secs']}s for {want:.1f}s expected")
            # Success leaves modem-sleep off (the reboot restores it); "true" is
            # only sent on the failure path.
            if mock.powersave != ["false"]:
                fail(f"modem-sleep calls: {mock.powersave}")
            authed_upl = [r for r in mock.requests if r["path"] == "/ota/upload" and r["authed"]]
            challenged = [r for r in mock.requests if r["path"] == "/ota/upload" and not r["authed"]]
            log_lines = read_log(log)
            if not log_lines:
                fail("the curl wrapper logged nothing")
            if any(PASSWORD in line for line in log_lines):
                fail("the password is in a curl argv")
            if any("mode=600" not in line for line in log_lines if line.startswith("CFG ")):
                fail("a curl config file was not mode 600")
            cfg_paths = {line.split()[1] for line in log_lines if line.startswith("CFG ")}
            if not cfg_paths or any(os.path.exists(p) for p in cfg_paths):
                fail("the curl config file must exist during curl and be removed on exit")
            print(f"[ota_digest_mock_test] OK  : fr+fs flashed with Digest "
                  f"(fs {fs['size']} B at {RATE}, read {fs['read_secs']}s; "
                  f"upload challenged {len(challenged)}x, authorized {len(authed_upl)}x; "
                  f"{elapsed:.1f}s total)")
            print(f"[ota_digest_mock_test] OK  : password not in curl argv ({len(log_lines)} calls), "
                  f"not in /proc cmdlines ({curl_seen} curl samples), not in the output")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

        # --- (3) wrong password -------------------------------------------
        tmp = tempfile.mkdtemp(prefix="ota-digest-")
        try:
            before = len(mock.requests)
            env, log = make_env(tmp, base, "wrong-" + PASSWORD)
            rc, out, _ = run_script(env)
            if rc == 0:
                fail("a wrong password must fail")
            if "HTTP 401" not in out or "login rejected" not in out:
                fail(f"no clear 401 message:\n{out}")
            if "wrong-" in out or PASSWORD in out:
                fail("the password was printed")
            if any(PASSWORD in line or "wrong-" in line for line in read_log(log)):
                fail("the wrong password is in a curl argv")
            if mock.uploads[2:] or len(mock.uploads) != 2:
                fail("a wrong password must not upload anything")
            print(f"[ota_digest_mock_test] OK  : wrong password fails with a clear 401 "
                  f"({len(mock.requests) - before} requests, no upload)")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

        # --- (4) input checks die before any request ------------------------
        for label, user, pw, needle in (
                ("newline in OTA_PASS", USER, "a\nb", "must not contain a newline"),
                ("carriage return in OTA_PASS", USER, "a\rb", "must not contain a newline"),
                ("':' in OTA_USER", "a:b", PASSWORD, "must not contain ':'")):
            tmp = tempfile.mkdtemp(prefix="ota-digest-")
            try:
                before = len(mock.requests)
                env, _ = make_env(tmp, base, pw, user=user)
                rc, out, _ = run_script(env)
                if rc == 0 or needle not in out:
                    fail(f"{label}: expected a refusal containing {needle!r}, got rc={rc}: {out}")
                if len(mock.requests) != before:
                    fail(f"{label}: a request was sent before the refusal")
            finally:
                shutil.rmtree(tmp, ignore_errors=True)
        print("[ota_digest_mock_test] OK  : newline/CR in the password and ':' in OTA_USER refused before any request")
    finally:
        server.shutdown()
        server.server_close()
    print("[ota_digest_mock_test] all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
