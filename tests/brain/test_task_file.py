"""The task file writer: unique temp files, cleanup, usual mode (issue #82, #198 review)."""

import json
import os
import stat
import threading

from brain import task_file
from brain.task_file import read_task_file, write_task_file


def test_concurrent_writers_never_garble_the_file(tmp_path):
    path = tmp_path / "task.json"
    errors = []

    def writer(i):
        for j in range(30):
            if not write_task_file(str(path), f"task-{i}-{j}"):
                errors.append((i, j))

    threads = [threading.Thread(target=writer, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    task = json.loads(path.read_text())["task"]
    assert task.startswith("task-")
    assert sorted(os.listdir(tmp_path)) == ["task.json"]  # no temp files left behind


def test_failed_replace_keeps_the_old_task_and_leaves_no_temp_file(tmp_path, monkeypatch):
    path = tmp_path / "task.json"
    assert write_task_file(str(path), "old")

    def boom(src, dst):
        raise OSError("disk gone")

    monkeypatch.setattr(task_file.os, "replace", boom)
    assert write_task_file(str(path), "new") is False
    monkeypatch.undo()
    assert read_task_file(str(path)) == "old"
    assert sorted(os.listdir(tmp_path)) == ["task.json"]


def test_task_file_keeps_the_usual_mode(tmp_path):
    path = tmp_path / "task.json"
    assert write_task_file(str(path), "go")
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o644
