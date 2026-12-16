"""script.sync_linpx：定时任务的输出与退出码。

不真的打 Linpx、不跑 git：替换脚本模块里的 `SyncDataService` 与 `close_http`。

运行（在项目根目录）:
	python -m pytest test/test_sync_linpx_script.py -q
"""

from __future__ import annotations

import script.sync_linpx as mod
from services.import_author_service import ImportAuthorResult
from services.sync_service import SyncResult


class FakeService:
	"""记录 sync() 参数，返回预设结果。"""

	def __init__(self, result: SyncResult) -> None:
		self._result = result
		self.calls: list[dict] = []
		self.closed = False

	async def sync(self, **kwargs) -> SyncResult:
		self.calls.append(kwargs)
		return self._result


def patch(monkeypatch, result: SyncResult) -> FakeService:
	"""替换同步服务与 close_http；返回 FakeService 供断言调用参数。"""
	service = FakeService(result)
	monkeypatch.setattr(mod, "SyncDataService", lambda: service)

	async def fake_close() -> None:
		service.closed = True

	monkeypatch.setattr(mod, "close_http", fake_close)
	return service


def test_main_fetches_latest_linpx_and_reports(monkeypatch, capsys) -> None:
	linpx = ImportAuthorResult(
		True, total=3, skipped=1,
		new_authors=(("1", "甲"), ("2", "乙")))
	service = patch(
		monkeypatch, SyncResult(True, "数据同步到私有仓库成功！", linpx=linpx))

	code = mod.main([])

	assert code == mod.OK
	assert service.calls == [{"import_author": True, "refresh_linpx": True}]
	assert service.closed is True
	out = capsys.readouterr().out
	assert "共 3 个" in out
	assert "新增 2 个" in out
	assert "已同步到私有仓库" in out


def test_main_reports_linpx_failure_but_data_is_pushed(monkeypatch, capsys) -> None:
	linpx = ImportAuthorResult(False, error="Linpx 暂时无法访问")
	patch(monkeypatch, SyncResult(
		True, "数据同步到私有仓库成功！", linpx=linpx))

	code = mod.main([])

	assert code == mod.LINPX_FAILED
	out = capsys.readouterr().out
	assert "抓取失败" in out
	assert "Linpx 暂时无法访问" in out
	assert "已同步到私有仓库" in out


def test_main_reports_no_linpx_additions(monkeypatch, capsys) -> None:
	linpx = ImportAuthorResult(True, total=5, skipped=5)
	patch(monkeypatch, SyncResult(True, "没有发现数据变动，跳过同步。", skipped=True, linpx=linpx))

	code = mod.main([])

	assert code == mod.OK
	out = capsys.readouterr().out
	assert "没有新增" in out
	assert "没有数据变动" in out


def test_main_propagates_sync_exit_code(monkeypatch, capsys) -> None:
	patch(monkeypatch, SyncResult(
		False, "fatal: unable to access remote", returncode=128))

	code = mod.main([])

	assert code == 128
	out = capsys.readouterr().out
	assert "退出码 128" in out
	assert "fatal: unable to access remote" in out


def test_main_timeout_is_failure(monkeypatch, capsys) -> None:
	patch(monkeypatch, SyncResult(
		False, "等待其他同步任务超时", timed_out=True))

	code = mod.main([])

	assert code == mod.FAILED
	assert "超时" in capsys.readouterr().out


def test_main_rejects_arguments_without_running_sync(monkeypatch, capsys) -> None:
	service = patch(monkeypatch, SyncResult(True, "ok"))

	code = mod.main(["linpx"])

	assert code == mod.FAILED
	assert service.calls == []
	assert "不接受参数" in capsys.readouterr().err


def test_sync_scripts_live_in_script_dir() -> None:
	"""数据同步脚本是跨平台 Python 一份；旧的 sh / ps1 已移除。"""
	assert (mod.ROOT / "script" / "sync_linpx.py").is_file()
	assert (mod.ROOT / "script" / "sync_data.py").is_file()
	assert not (mod.ROOT / "script" / "sync_data.sh").exists()
	assert not (mod.ROOT / "script" / "sync_linpx.sh").exists()
