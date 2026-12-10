#!/usr/bin/env python3
# Host test for raspberry_pi/serial_bridge/bridge.py StateStore - issue #143.
#
# Stubs the third-party deps (serial, yaml), then loads the REAL bridge.py and
# exercises the REAL StateStore class.
#
#   Bug: StateStore.update() rewrote the JSON state file on EVERY call. With
#   the 10 Hz reflex traffic and the ESP's 1 Hz state broadcast that is dozens
#   of SD-card writes per second, wearing the card out (issue #143).
#
#   Fix: the live state file moved to tmpfs (/run/tankie). update() only marks
#   the store dirty; maybe_flush() (piggybacked on the writer loop's keep-alive
#   tick) writes at most once per state_flush_ms window and only when the
#   payload (state minus updated_at) actually changed; flush() forces a write
#   at shutdown; post_mortem() copies the state to a durable path once.
#
# Scenarios covered:
#   S1. update() alone writes NOTHING to disk (the core of the fix).
#   S2. N rapid updates + one flush tick -> exactly one file write.
#   S3. more updates inside the same window -> no extra write (rate limited).
#   S4. updates after the window elapsed -> writes again.
#   S5. the final file content matches the last in-memory state.
#   S6. the file is always valid JSON mid-churn (atomic replace).
#   S7. updated_at bumps on a change, not on a flush.
#   S8. flush() forces the pending write at shutdown.
#   S9. post_mortem() copies the state to the durable path.
#   S10. an unchanged payload is not rewritten after the window elapsed.
#   S11. post_mortem(): no path -> False; an OSError on the way -> False.
#   S12. flush() on an unchanged payload writes nothing.
#
# Usage: python3 tests/bridge_state_store_harness.py
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import types

failures = []


def check(cond, label):
    print(("PASS " if cond else "FAIL ") + label)
    if not cond:
        failures.append(label)


# --- stubs (must be in place before bridge.py is imported) ------------------
serial_stub = types.ModuleType("serial")
serial_stub.Serial = object
sys.modules.setdefault("serial", serial_stub)

yaml_stub = types.ModuleType("yaml")
yaml_stub.safe_load = lambda *a, **k: {}
sys.modules.setdefault("yaml", yaml_stub)

# --- load the real module ---------------------------------------------------
root = os.path.join(os.path.dirname(__file__), "..")
path = os.path.join(root, "raspberry_pi", "serial_bridge", "bridge.py")
spec = importlib.util.spec_from_file_location("bridge", path)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

StateStore = mod.StateStore

sandbox = tempfile.mkdtemp(prefix="tankie_bridge_state_store_harness_")


def make_store(name, **kw):
    return StateStore(os.path.join(sandbox, name + ".json"), **kw)


def count_writes(store):
    """Wrap _write_locked so every real file write is counted."""
    writes = []
    orig = store._write_locked

    def wrapper():
        writes.append(1)
        return orig()

    store._write_locked = wrapper
    return writes


# S1. update() alone writes nothing to disk.
s = make_store("s1")
w = count_writes(s)
for i in range(100):
    s.update(last_seq=i)
check(len(w) == 0, "S1: 100 update() calls write nothing to disk")
check(not os.path.exists(s.path), "S1: state file does not exist before a flush")

# S2. N rapid updates + one flush tick -> exactly one write.
s = make_store("s2")
w = count_writes(s)
for i in range(1000):
    s.update(last_seq=i)
s.maybe_flush(now=1000.0)
check(len(w) == 1, "S2: 1000 updates + one tick -> exactly one file write")

# S3. more updates inside the same window -> no extra write.
for i in range(1000, 2000):
    s.update(last_seq=i)
s.maybe_flush(now=1000.1)  # 100 ms after the last flush, inside the window
check(len(w) == 1, "S3: updates inside the same flush window add no write")

# S4. updates after the window elapsed -> writes again.
s.maybe_flush(now=1000.3)  # 300 ms after the last flush
check(len(w) == 2, "S4: a changed payload after the window writes again")
# S5. the final file content matches the last in-memory state.
s = make_store("s5")
for i in range(50):
    s.update(last_seq=i, link_up=(i % 2 == 0))
s.update(last_seq=49, link_up=True, last_command="drive")
s.flush()
with open(s.path) as f:
    data = json.load(f)
check(data["last_seq"] == 49, "S5: file last_seq matches the last update")
check(data["link_up"] is True, "S5: file link_up matches the last update")
check(data["last_command"] == "drive", "S5: file last_command matches the last update")

# S6. the file is always valid JSON mid-churn (atomic replace).
s = make_store("s6")
ok = True
for i in range(200):
    s.update(last_seq=i)
    if i % 5 == 0:
        s.maybe_flush(now=1000.0 + i * 0.03)
        try:
            with open(s.path) as f:
                d = json.load(f)
            if "last_seq" not in d:
                ok = False
        except (ValueError, OSError):
            ok = False
check(ok, "S6: the state file is valid JSON at every read mid-churn")

# S7. updated_at bumps on a change, not on a flush.
s = make_store("s7")
s.update(last_seq=1)
before = s.read()["updated_at"]
s.maybe_flush(now=1000.0)
s.flush()
after = s.read()["updated_at"]
check(before is not None and before == after,
      "S7: updated_at does not change on a flush (only on a change)")

# S8. flush() forces the pending write at shutdown.
s = make_store("s8")
s.update(last_seq=99)
check(not os.path.exists(s.path), "S8: no file before the shutdown flush")
s.flush()
with open(s.path) as f:
    data = json.load(f)
check(data["last_seq"] == 99, "S8: flush() writes the pending state at shutdown")

# S9. post_mortem() copies the state to the durable path.
pm_path = os.path.join(sandbox, "post_mortem.json")
s = make_store("s9", post_mortem_path=pm_path)
s.update(last_seq=7, link_up=True)
s.flush()
made = s.post_mortem()
check(made is True, "S9: post_mortem() reports success")
with open(pm_path) as f:
    data = json.load(f)
check(data["last_seq"] == 7 and data["link_up"] is True,
      "S9: post-mortem copy holds the current state")

# S10. an unchanged payload is not rewritten, even after the window elapsed.
s = make_store("s10")
w = count_writes(s)
s.update(last_seq=1)
s.maybe_flush(now=1000.0)
check(len(w) == 1, "S10: the first change writes once")
s.update(last_seq=1)  # same value again: dirty, but the payload is unchanged
s.maybe_flush(now=1000.3)
check(len(w) == 1, "S10: an unchanged payload is not rewritten after the window")
check(s._dirty is False, "S10: the unchanged update cleared the dirty flag")
s.update(last_seq=2)
s.maybe_flush(now=1000.6)
check(len(w) == 2, "S10: a later real change writes again")

# S11. post_mortem(): no path -> False; an OSError on the way -> False.
s = make_store("s11")
s.update(last_seq=3)
check(s.post_mortem() is False, "S11: post_mortem() without a path returns False")
afile = os.path.join(sandbox, "afile")
with open(afile, "w"):
    pass
s_bad = make_store("s11b", post_mortem_path=os.path.join(afile, "pm.json"))
s_bad.update(last_seq=4)
check(s_bad.post_mortem() is False,
      "S11: post_mortem() swallows an OSError, returns False")

# S12. flush() on an unchanged payload writes nothing.
s = make_store("s12")
w = count_writes(s)
s.update(last_seq=5)
check(s.flush() is True, "S12: flush() writes a changed payload")
s.update(last_seq=5)  # same value again
check(s.flush() is False, "S12: flush() on an unchanged payload writes nothing")
check(len(w) == 1, "S12: still exactly one file write")

# --- summary -----------------------------------------------------------------
shutil.rmtree(sandbox, ignore_errors=True)
if failures:
    print("\n%d failure(s): %s" % (len(failures), ", ".join(failures)))
    sys.exit(1)
print("\nall StateStore checks passed (issue #143)")
