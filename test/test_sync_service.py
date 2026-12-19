"""services.sync_service：/sync 调用的脚本执行、超时与跳过判定。

用 monkeypatch 替换 `run_script`，不真的跑 git / 同步脚本，Windows 上也能测。

运行（在项目根目录）:
	python -m pytest test/test_sync_service.py -q
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

from services import sync_service
from services.import_author_service import ImportAuthorResult
from services.sync_service import (
	SyncDataService,
	SYNC_SCRIPT,
	SyncResult,
	SyncTimeoutError,
)


HERE = Path(__file__)


def run(coro):
	return asyncio.run(coro)


def patch_runner(monkeypatch, runner) -> None:
	monkeypatch.setattr(sync_service, "run_script", runner)


def patch_importer(monkeypatch, importer) -> None:
	monkeypatch.setattr(sync_service, "import_authors", importer)


def test_sync_success(monkeypatch) -> None:
	async def fake_run(path, *, timeout):
		assert path == HERE
		return 0, "数据同步到私有仓库成功！"

	patch_runner(monkeypatch, fake_run)

	result = run(SyncDataService(HERE).sync())

	assert result == SyncResult(
		True, "数据同步到私有仓库成功！", returncode=0, skipped=False)


def test_sync_skipped_when_nothing_changed(monkeypatch) -> None:
	async def fake_run(path, *, timeout):
		return 0, "没有发现数据变动，跳过同步。"

	patch_runner(monkeypatch, fake_run)

	result = run(SyncDataService(HERE).sync())

	assert result.ok is True
	assert result.skipped is True


def test_sync_pulled_remote_is_not_skipped(monkeypatch) -> None:
	async def fake_run(path, *, timeout):
		return 0, "已拉取远端数据更新。"

	patch_runner(monkeypatch, fake_run)

	result = run(SyncDataService(HERE).sync())

	assert result.ok is True
	assert result.skipped is False


def test_sync_failure_keeps_output_and_code(monkeypatch) -> None:
	async def fake_run(path, *, timeout):
		return 128, "fatal: unable to access remote"

	patch_runner(monkeypatch, fake_run)

	result = run(SyncDataService(HERE).sync())

	assert result.ok is False
	assert result.returncode == 128
	assert "fatal" in result.output
	assert result.skipped is False


def test_sync_timeout_returns_partial_output(monkeypatch) -> None:
	async def fake_run(path, *, timeout):
		raise SyncTimeoutError(timeout, "等待其他同步任务超时")

	patch_runner(monkeypatch, fake_run)

	result = run(SyncDataService(HERE, timeout=5).sync())

	assert result.ok is False
	assert result.timed_out is True
	assert result.returncode == 0
	assert "等待其他同步任务超时" in result.output


def test_sync_script_missing_does_not_run(monkeypatch) -> None:
	calls: list = []

	async def fake_run(path, *, timeout):
		calls.append(path)
		return 0, ""

	patch_runner(monkeypatch, fake_run)

	result = run(SyncDataService(HERE / "no-such-sync.sh").sync())

	assert result.ok is False
	assert "同步脚本不存在" in result.output
	assert calls == []


def test_sync_oserror_is_reported(monkeypatch) -> None:
	async def fake_run(path, *, timeout):
		raise OSError("bash not found")

	patch_runner(monkeypatch, fake_run)

	result = run(SyncDataService(HERE).sync())

	assert result.ok is False
	assert "无法执行同步脚本" in result.output


def test_sync_runs_are_serialized(monkeypatch) -> None:
	"""连点 /sync：进程内锁保证同时只有一次脚本在跑。"""
	active = 0
	peak = 0

	async def fake_run(path, *, timeout):
		nonlocal active, peak
		active += 1
		peak = max(peak, active)
		await asyncio.sleep(0)
		active -= 1
		return 0, ""

	patch_runner(monkeypatch, fake_run)

	async def both() -> None:
		service = SyncDataService(HERE)
		await asyncio.gather(service.sync(), service.sync())

	run(both())

	assert peak == 1


def test_default_script_lives_in_script_dir() -> None:
	"""同步脚本只有一份跨平台 Python，放在 script/ 下。"""
	path = SYNC_SCRIPT

	assert path.name == "sync_data.py"
	assert path.parent.name == "script"
	assert SyncDataService().script == path


def test_sync_skips_linpx_by_default(monkeypatch) -> None:
	"""自动同步（不传 import_author）不抓推荐作者，也不会联网。"""
	calls: list[bool] = []

	async def fake_import():
		calls.append(True)
		return ImportAuthorResult(True)

	async def fake_run(path, *, timeout):
		return 0, "数据同步到私有仓库成功！"

	patch_importer(monkeypatch, fake_import)
	patch_runner(monkeypatch, fake_run)

	result = run(SyncDataService(HERE).sync())

	assert calls == []
	assert result.linpx is None


def test_sync_imports_linpx_before_running_script(monkeypatch) -> None:
	"""/sync：先合并推荐作者，再跑脚本提交。"""
	order: list[str] = []
	linpx = ImportAuthorResult(
		True, total=3, skipped=1, new_authors=(("1", "甲"), ("2", "乙")))

	async def fake_import():
		order.append("linpx")
		return linpx

	async def fake_run(path, *, timeout):
		order.append("script")
		return 0, "数据同步到私有仓库成功！"

	patch_importer(monkeypatch, fake_import)
	patch_runner(monkeypatch, fake_run)

	result = run(SyncDataService(HERE).sync(import_author=True))

	assert order == ["linpx", "script"]
	assert result.linpx is linpx
	assert result.ok is True


def test_sync_pushes_when_linpx_fails(monkeypatch) -> None:
	"""推荐作者抓不到时仍然提交本地已有数据，失败原因留在结果里。"""
	async def fake_import():
		return ImportAuthorResult(False, error="Linpx 暂时无法访问")

	async def fake_run(path, *, timeout):
		return 0, "数据同步到私有仓库成功！"

	patch_importer(monkeypatch, fake_import)
	patch_runner(monkeypatch, fake_run)

	result = run(SyncDataService(HERE).sync(import_author=True))

	assert result.ok is True
	assert result.linpx is not None
	assert result.linpx.ok is False


def test_sync_refresh_linpx_bypasses_fetch_cache(monkeypatch) -> None:
	"""定时任务（refresh_linpx=True）强制直连，不吃 24 小时请求缓存。"""
	calls: list[bool] = []

	async def fake_import(*, use_cache=True):
		calls.append(use_cache)
		return ImportAuthorResult(True, total=1, new_authors=(("1", "甲"),))

	async def fake_run(path, *, timeout):
		return 0, "数据同步到私有仓库成功！"

	patch_importer(monkeypatch, fake_import)
	patch_runner(monkeypatch, fake_run)

	result = run(SyncDataService(HERE).sync(
		import_author=True, refresh_linpx=True))

	assert calls == [False]
	assert result.ok is True
	assert result.linpx is not None
	assert result.linpx.added == 1


class FakeProcess:
	def __init__(self, *, output: bytes = b"", returncode: int = 0, hang: bool = False) -> None:
		self._output = output
		self.returncode = returncode
		self._hang = hang
		self.killed = False

	async def communicate(self):
		while self._hang and not self.killed:
			await asyncio.sleep(0.01)
		return self._output, None

	def kill(self) -> None:
		self.killed = True


def test_run_script_uses_current_python_and_collects_output(monkeypatch) -> None:
	captured: dict = {}

	async def fake_exec(*args, **kwargs):
		captured["args"] = args
		captured["kwargs"] = kwargs
		return FakeProcess(output="数据同步到私有仓库成功！\n".encode())

	monkeypatch.setattr(sync_service.asyncio, "create_subprocess_exec", fake_exec)

	code, output = run(sync_service.run_script(HERE, timeout=5))

	assert (code, output) == (0, "数据同步到私有仓库成功！")
	assert captured["args"] == (*sync_service.SYNC_COMMAND, str(HERE))
	assert captured["kwargs"]["cwd"] == str(HERE.parent)
	assert captured["kwargs"]["stderr"] == asyncio.subprocess.STDOUT


def test_sync_command_uses_current_python() -> None:
	"""脚本不再分平台：统一用当前解释器运行 script/sync_data.py。"""
	assert sync_service.SYNC_SCRIPT.name == "sync_data.py"
	assert sync_service.SYNC_SCRIPT.suffix == ".py"
	assert sync_service.SYNC_COMMAND == (sys.executable,)


def test_run_script_uses_new_session_outside_windows(monkeypatch) -> None:
	"""POSIX 上脚本必须独立成组，超时才能连同 git 子进程一起杀掉。"""
	monkeypatch.setattr(sync_service, "IS_WINDOWS", False)
	captured: dict = {}

	async def fake_exec(*args, **kwargs):
		captured.update(kwargs)
		return FakeProcess(output=b"ok")

	monkeypatch.setattr(sync_service.asyncio, "create_subprocess_exec", fake_exec)

	code, output = run(sync_service.run_script(HERE, timeout=5))

	assert (code, output) == (0, "ok")
	assert captured["start_new_session"] is True


def test_run_script_timeout_kills_process(monkeypatch) -> None:
	process = FakeProcess(hang=True)

	async def fake_exec(*args, **kwargs):
		return process

	monkeypatch.setattr(sync_service.asyncio, "create_subprocess_exec", fake_exec)

	with pytest.raises(SyncTimeoutError):
		run(sync_service.run_script(HERE, timeout=0.01))

	assert process.killed is True
