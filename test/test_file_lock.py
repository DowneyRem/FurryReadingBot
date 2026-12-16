"""跨进程文件锁：可重入、进程内共享、跨进程互斥/超时、并发写不丢更新。

运行：.venv\\Scripts\\python.exe -m pytest test/test_file_lock.py -q
"""

from __future__ import annotations

import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from storage import file_lock
from storage.file_lock import for_path, lock_path_for
from storage.json_store import JsonStore

ROOT = Path(__file__).resolve().parent.parent

# 子进程：拿到锁后写 marker，再持有一段时间
HOLD_LOCK = """\
import sys, time
sys.path.insert(0, sys.argv[1])
from storage.file_lock import for_path

lock = for_path(sys.argv[2])
marker = sys.argv[3]
with lock:
	with open(marker, "w", encoding="utf-8") as handle:
		handle.write("locked")
	time.sleep(float(sys.argv[4]))
"""

# 子进程：慢慢做「重载 → 改内存 → 整份重写」，放大竞争窗口
WRITER = """\
import sys, time
sys.path.insert(0, sys.argv[1])
from storage.json_store import JsonStore
from utils.json import JsonDict


class SlowStore(JsonStore):
	def put(self, key):
		with self._lock:
			self._maybe_reload()
			time.sleep(0.05)
			self._items[key] = JsonDict(v=1)
			self._persist()


store = SlowStore(sys.argv[2])
for i in range(5):
	store.put(f"{sys.argv[3]}-{i}")
"""


def _spawn(code: str, *args: str) -> subprocess.Popen:
	return subprocess.Popen(
		[sys.executable, "-c", code, *args], cwd=str(ROOT))


def _kill(process: subprocess.Popen) -> None:
	if process.poll() is None:
		process.kill()
		process.wait(timeout=10)


def test_lock_file_is_hidden_and_not_a_json(tmp_path) -> None:
	lock_path = lock_path_for(tmp_path / "authors.json")
	assert lock_path == tmp_path / file_lock.LOCK_FILE_NAME
	# sync_data.py 用 `git add ':(glob)*.json'` 收数据，锁文件不能以 .json 结尾
	assert not lock_path.name.endswith(".json")


def test_for_path_shares_one_lock_per_data_dir(tmp_path) -> None:
	assert for_path(tmp_path / "a.json") is for_path(tmp_path / "a.json")
	assert for_path(tmp_path / "a.json") is for_path(tmp_path / "b.json")


def test_lock_is_reentrant_and_released(tmp_path) -> None:
	lock = for_path(tmp_path / "a.json")
	reached: list[str] = []

	def worker() -> None:
		with lock:
			reached.append("worker")

	thread = threading.Thread(target=worker)
	with lock:
		with lock:
			thread.start()
			thread.join(timeout=0.3)
			# 嵌套还在锁内时，同进程的其他线程必须等
			assert reached == []
	assert thread.join(timeout=5) is None
	assert reached == ["worker"]


def test_lock_blocks_other_process_until_timeout(tmp_path, monkeypatch) -> None:
	store_path = tmp_path / "data.json"
	marker = tmp_path / "marker.txt"
	child = _spawn(HOLD_LOCK, str(ROOT), str(store_path), str(marker), "1.5")
	try:
		deadline = time.monotonic() + 10
		while not marker.exists():
			assert time.monotonic() < deadline, "子进程没有拿到锁"
			time.sleep(0.02)

		monkeypatch.setattr(file_lock, "LOCK_TIMEOUT_SECONDS", 0.3)
		with pytest.raises(TimeoutError):
			with for_path(store_path):
				pass

		assert child.wait(timeout=10) == 0
	finally:
		_kill(child)

	# 子进程释放后立刻能拿到
	with for_path(store_path):
		pass


def test_two_processes_do_not_lose_updates(tmp_path) -> None:
	path = tmp_path / "shared.json"
	first = _spawn(WRITER, str(ROOT), str(path), "a")
	second = _spawn(WRITER, str(ROOT), str(path), "b")
	try:
		assert first.wait(timeout=60) == 0
		assert second.wait(timeout=60) == 0
	finally:
		_kill(first)
		_kill(second)

	store = JsonStore(path)
	expected = {f"a-{i}" for i in range(5)} | {f"b-{i}" for i in range(5)}
	assert set(store._items) == expected