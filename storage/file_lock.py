"""JSON 存储的跨进程互斥锁。

`JsonStore` 的「重载 → 改内存 → 整份重写」必须在**进程之间**也互斥，否则
Bot 进程与独立脚本（如 ``script/sync_linpx.py``）同时写同一个 JSON 时，
后写者会把前写者那一整批改动覆盖掉（lost update）。

实现要点：

- 线程内用 ``threading.RLock``（可重入，原有 ``with self._lock:`` 用法不变）；
- 进程间用 OS advisory lock：POSIX ``fcntl.flock`` / Windows ``msvcrt.locking``；
- 同一进程里按锁文件路径共享**同一个**实例：两个 Store 实例各开 fd 时，
  POSIX 的 flock 会让它们互相阻塞（跨 Store 嵌套调用就会自锁）；
- 等锁有上限（``LOCK_TIMEOUT_SECONDS``），等不到抛 ``TimeoutError``，
  不静默继续写；
- 锁文件是数据目录下的隐藏文件 ``.json_store.lock``：不匹配 ``*.json``，
  不会被 ``script/sync_data.py`` 的 ``git add ':(glob)*.json'`` 收走。
"""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path

# 等锁上限（LOCK_TIMEOUT_SECONDS）：JSON 临界区只有毫秒级，这个上限足够；
# 等不到通常是别的进程卡死，宁可抛错也不要静默继续写。
LOCK_TIMEOUT_SECONDS = 5.0
# 拿不到锁时的重试间隔（非阻塞轮询，便于支持超时与跨平台一致行为）
_RETRY_INTERVAL = 0.02
_IS_WINDOWS = os.name == "nt"

LOCK_FILE_NAME = ".json_store.lock"


def lock_path_for(data_path: str | Path) -> Path:
	"""业务 JSON 同目录下的隐藏锁文件（同一数据目录共用一把锁）。"""
	return Path(data_path).parent / LOCK_FILE_NAME


def _acquire_os_lock(fd: int, path: Path, deadline: float) -> None:
	"""拿进程间排他锁；到 deadline 仍拿不到抛 ``TimeoutError``。"""
	if _IS_WINDOWS:
		import msvcrt

		# msvcrt 的字节范围锁要求文件至少 1 字节
		if os.fstat(fd).st_size == 0:
			os.write(fd, b"\0")
		while True:
			try:
				os.lseek(fd, 0, os.SEEK_SET)
				msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
				return
			except OSError:
				if time.monotonic() >= deadline:
					raise TimeoutError(f"等待文件锁超时：{path}") from None
				time.sleep(_RETRY_INTERVAL)

	import fcntl

	while True:
		try:
			fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
			return
		except BlockingIOError:
			if time.monotonic() >= deadline:
				raise TimeoutError(f"等待文件锁超时：{path}") from None
			time.sleep(_RETRY_INTERVAL)


def _release_os_lock(fd: int) -> None:
	"""释放进程间锁（失败不抛：close fd 本身也会释放）。"""
	if _IS_WINDOWS:
		import msvcrt

		try:
			os.lseek(fd, 0, os.SEEK_SET)
			msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
		except OSError:
			pass
		return

	import fcntl

	try:
		fcntl.flock(fd, fcntl.LOCK_UN)
	except OSError:
		pass


def _open_lock_file(path: Path) -> int:
	try:
		path.parent.mkdir(parents=True, exist_ok=True)
	except OSError:
		pass
	return os.open(path, os.O_RDWR | os.O_CREAT, 0o666)


class FileLock:
	"""可重入的「线程 + 跨进程」互斥锁；直接 ``with lock:``。"""

	def __init__(self, path: Path) -> None:
		self.path = Path(path)
		self._rlock = threading.RLock()
		# 嵌套深度只在持有 _rlock 时读写
		self._depth = 0
		self._fd = -1

	def __enter__(self) -> FileLock:
		timeout = LOCK_TIMEOUT_SECONDS
		if not self._rlock.acquire(timeout=timeout):
			raise TimeoutError(f"等待文件锁超时：{self.path}")
		try:
			if self._depth == 0:
				fd = _open_lock_file(self.path)
				try:
					_acquire_os_lock(fd, self.path, time.monotonic() + timeout)
				except BaseException:
					os.close(fd)
					raise
				self._fd = fd
			self._depth += 1
		except BaseException:
			self._rlock.release()
			raise
		return self

	def __exit__(self, exc_type: object, exc: object, tb: object) -> bool:
		try:
			self._depth -= 1
			if self._depth == 0:
				fd, self._fd = self._fd, -1
				if fd >= 0:
					_release_os_lock(fd)
					try:
						os.close(fd)
					except OSError:
						pass
		finally:
			self._rlock.release()
		return False


_locks: dict[str, FileLock] = {}
_locks_guard = threading.Lock()


def for_path(data_path: str | Path) -> FileLock:
	"""按「数据文件 → 锁文件」取进程内共享的锁实例。"""
	lock_path = lock_path_for(data_path)
	key = os.path.normcase(os.path.abspath(str(lock_path)))
	with _locks_guard:
		lock = _locks.get(key)
		if lock is None:
			lock = FileLock(Path(key))
			_locks[key] = lock
		return lock
