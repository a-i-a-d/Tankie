"""The UI must import the brain's task-file helpers without the brain's heavy deps.

The Pi UI runs in its own venv (ui/requirements.txt only). These tests run the
imports in a subprocess where the brain's heavy modules and the packages only
the brain venv has are blocked, as they are on the Pi.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

_PI_DIR = Path(__file__).resolve().parents[2] / "raspberry_pi"

_BLOCKED = ["httpx", "openai", "numpy", "cv2", "brain.config", "brain.brain",
            "brain.deliberate", "brain.reflex", "brain.localai_client"]

_PRELUDE = """
import sys
class _Blocker:
    def find_spec(self, name, path=None, target=None):
        for blocked in {blocked!r}:
            if name == blocked or name.startswith(blocked + "."):
                raise ImportError("blocked for the test: " + name)
        return None
sys.meta_path.insert(0, _Blocker())
"""


def _run(body: str, blocked):
    script = _PRELUDE.format(blocked=blocked) + body
    env = dict(os.environ, PYTHONPATH=str(_PI_DIR))
    return subprocess.run([sys.executable, "-c", script], cwd=str(_PI_DIR), env=env,
                          capture_output=True, text=True, timeout=120)


def test_ui_and_brain_task_file_import_without_the_brain_heavy_deps(tmp_path):
    body = f"""
import ui.app, ui.control
from brain.task_file import read_task_file, write_task_file
assert ui.control.write_task_file is write_task_file
p = {str(tmp_path / 'task.json')!r}
assert write_task_file(p, "  drive home  ") is True
assert read_task_file(p) == "drive home"
print("IMPORTS_OK")
"""
    proc = _run(body, _BLOCKED)
    assert proc.returncode == 0, proc.stderr
    assert "IMPORTS_OK" in proc.stdout


def test_ui_starts_and_task_entry_reports_an_error_when_the_brain_is_absent(tmp_path):
    body = f"""
import asyncio, json
import ui.app
import ui.control as control
assert control.write_task_file is None and control.read_task_file is None
async def send(cmd):
    return {{"control": {{"drive": "human", "camera": "human"}}}}
hub = control.ControlHub(send=send, task_file={str(tmp_path / 'task.json')!r},
                         on_driver_disconnect="stay_human")
client = hub.connect()
replies = asyncio.run(hub.handle(client, json.dumps({{"type": "task", "task": "go"}})))
print("REPLY " + json.dumps(replies[0]))
"""
    proc = _run(body, ["brain"])
    assert proc.returncode == 0, proc.stderr
    line = next(l for l in proc.stdout.splitlines() if l.startswith("REPLY "))
    reply = json.loads(line[len("REPLY "):])
    assert reply["type"] == "error" and reply["code"] == "unavailable"
    assert not (tmp_path / "task.json").exists()
