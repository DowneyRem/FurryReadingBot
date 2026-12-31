"""services.pack_service / handlers.pack：/pack 参数、缓存与发送。

运行（在项目根目录）:
	python -m pytest test/test_pack.py -q
"""

from __future__ import annotations

import asyncio
import importlib
from datetime import date
from pathlib import Path

import pytest

import services.pack_service as pack_module
from policy.admin import AdminDecision
from services.webdav_export_service import ExportResult
from utils.json import JsonDict
from utils.time import utc_now

# handlers/__init__ 导出的 pack 是函数，会遮住同名子模块，这里显式取模块
pack_handler = importlib.import_module("handlers.pack")
pack_callback = importlib.import_module("handlers.callbacks.pack")


def run(coro):
	return asyncio.run(coro)


class FakeCache:
	def __init__(self) -> None:
		self.items: dict[str, dict] = {}

	def get_valid(self, key):
		return self.items.get(key)

	def set(
		self, key, file_id, *, file_name="", caption="",
		persistent=False, ttl_days=None,
	) -> None:
		self.items[key] = JsonDict(
			file_id=file_id,
			file_name=file_name,
			persistent=persistent,
			ttl_days=ttl_days,
		)

	def delete(self, key) -> bool:
		return self.items.pop(key, None) is not None


class FakeExport:
	def __init__(self, result: ExportResult) -> None:
		self._result = result
		self.calls: list[tuple] = []

	async def __call__(
		self, year, half, month=None, quarter=None, quiet=False,
	):
		self.calls.append((year, half, month, quarter))
		return self._result


@pytest.mark.parametrize("text, expected", [
	("26", pack_module.PackPeriod(2026)),
	("2026", pack_module.PackPeriod(2026)),
	("26H1", pack_module.PackPeriod(2026, half=1)),
	("2026H2", pack_module.PackPeriod(2026, half=2)),
	("26s1", pack_module.PackPeriod(2026, quarter=1)),
	("2026S4", pack_module.PackPeriod(2026, quarter=4)),
	("2601", pack_module.PackPeriod(2026, month=1)),
	("202601", pack_module.PackPeriod(2026, month=1)),
	("2012", pack_module.PackPeriod(2020, month=12)),
	("2050", pack_module.PackPeriod(2050)),
])
def test_parse_period_accepts_valid_forms(text, expected) -> None:
	assert pack_module.parse_period(text) == expected


@pytest.mark.parametrize("text", [
	"", "19", "51", "2613", "2026H0", "26H3", "26S0", "26S5",
	"2026S9", "abc", "2051", "20261",
])
def test_parse_period_rejects_invalid_forms(text) -> None:
	assert pack_module.parse_period(text) is None


def test_period_name_matches_cache_and_collection() -> None:
	assert pack_module.PackPeriod(2026).name == "2026"
	assert pack_module.PackPeriod(2026, half=1).name == "2026H1"
	assert pack_module.PackPeriod(2026, quarter=1).name == "2026S1"
	assert pack_module.PackPeriod(2026, quarter=1).title == "2026 第1季度"
	assert pack_module.PackPeriod(2026, month=1).name == "202601"


def test_pack_returns_cached_file_id_without_export() -> None:
	cache = FakeCache()
	cache.set("pack:2026", "F1", file_name="2026.zip")
	export = FakeExport(ExportResult(Path("x"), Path("x")))
	service = pack_module.PackService(export_func=export, cache=cache)

	result = run(service.pack(pack_module.PackPeriod(2026)))

	assert result.from_cache is True
	assert result.file_id == "F1"
	assert result.filename == "2026.zip"
	assert export.calls == []


def test_pack_empty_does_not_remember(tmp_path: Path) -> None:
	folder = tmp_path / "2026"
	export = FakeExport(ExportResult(folder, folder, 0, (), 0))
	cache = FakeCache()
	service = pack_module.PackService(export_func=export, cache=cache)

	result = run(service.pack(pack_module.PackPeriod(2026)))

	assert result.empty is True
	assert cache.items == {}
	assert export.calls == [(2026, None, None, None)]


def test_pack_passes_quarter_to_export(tmp_path: Path) -> None:
	folder = tmp_path / "2026S1"
	export = FakeExport(ExportResult(folder, folder, 0, (), 0))
	service = pack_module.PackService(export_func=export, cache=FakeCache())

	result = run(service.pack(pack_module.PackPeriod(2026, quarter=1)))

	assert result.empty is True
	assert export.calls == [(2026, None, None, 1)]


def test_pack_too_large_is_marked(tmp_path: Path, monkeypatch) -> None:
	monkeypatch.setattr(pack_module, "MAX_UPLOAD_BYTES", 1)
	archive = tmp_path / "2026.zip"
	archive.write_bytes(b"xx")
	export = FakeExport(ExportResult(archive, tmp_path / "2026", 1, (), 0))
	service = pack_module.PackService(export_func=export, cache=FakeCache())

	result = run(service.pack(pack_module.PackPeriod(2026)))

	assert result.too_large is True
	assert result.size == 2


def test_pack_success_and_remember_persistent(tmp_path: Path) -> None:
	archive = tmp_path / "2026H1.zip"
	archive.write_bytes(b"x")
	export = FakeExport(ExportResult(archive, tmp_path / "2026H1", 3, (), 0))
	cache = FakeCache()
	service = pack_module.PackService(
		export_func=export, cache=cache, today=lambda: date(2026, 12, 3))
	period = pack_module.PackPeriod(2026, half=1)

	result = run(service.pack(period))
	service.remember(period, "F1", filename="2026H1.zip")

	assert result.path == archive
	assert result.folder == tmp_path / "2026H1"
	assert result.filename == "2026H1.zip"
	item = cache.items["pack:2026H1"]
	assert item.file_id == "F1"
	assert item.file_name == "2026H1.zip"
	assert item.persistent is True


@pytest.mark.parametrize("period, finished", [
	(pack_module.PackPeriod(2026, month=11), True),
	(pack_module.PackPeriod(2026, month=12), False),
	(pack_module.PackPeriod(2026, half=1), True),
	(pack_module.PackPeriod(2026, half=2), False),
	(pack_module.PackPeriod(2026, quarter=1), True),
	(pack_module.PackPeriod(2026, quarter=3), True),
	(pack_module.PackPeriod(2026, quarter=4), False),
	(pack_module.PackPeriod(2026), False),
	(pack_module.PackPeriod(2025), True),
])
def test_period_finished_at_2026_12(period, finished) -> None:
	assert period.is_finished(date(2026, 12, 3)) is finished


def test_remember_current_month_uses_one_day_ttl() -> None:
	cache = FakeCache()
	service = pack_module.PackService(
		export_func=FakeExport(ExportResult(Path("x"), Path("x"))),
		cache=cache,
		today=lambda: date(2026, 12, 3),
	)
	period = pack_module.PackPeriod(2026, month=12)

	service.remember(period, "F2", filename="202612.zip")

	item = cache.items["pack:202612"]
	assert item.persistent is False
	assert item.ttl_days == 1


def test_cleanup_removes_zip_and_keeps_folder(tmp_path: Path) -> None:
	"""月份目录留下，同一年再打更小的时间段时不用重新下载。"""
	folder = tmp_path / "2026H1"
	folder.mkdir()
	(folder / "a.txt").write_text("x", encoding="utf-8")
	archive = tmp_path / "2026H1.zip"
	archive.write_bytes(b"x")
	service = pack_module.PackService(
		export_func=FakeExport(ExportResult(archive, folder)),
		cache=FakeCache(),
	)
	result = pack_module.PackResult(
		pack_module.PackPeriod(2026, half=1), path=archive, folder=folder)

	run(service.cleanup(result))

	assert not archive.exists()
	assert (folder / "a.txt").read_text(encoding="utf-8") == "x"


def test_cleanup_keeps_folder_when_failed(tmp_path: Path) -> None:
	"""有失败文件时只删 zip，目录与 .part 留给下次续传。"""
	folder = tmp_path / "202611"
	folder.mkdir()
	partial = folder / "a.txt.part"
	partial.write_bytes(b"half")
	archive = tmp_path / "202611.zip"
	archive.write_bytes(b"x")
	service = pack_module.PackService(
		export_func=FakeExport(ExportResult(archive, folder)),
		cache=FakeCache(),
	)
	result = pack_module.PackResult(
		pack_module.PackPeriod(2026, month=11),
		path=archive, folder=folder, failed=("a.txt: boom",))

	run(service.cleanup(result))

	assert not archive.exists()
	assert folder.exists()
	assert partial.read_bytes() == b"half"


def test_pack_wraps_config_error() -> None:
	async def broken(year, half, month=None, quarter=None, quiet=False):
		raise RuntimeError("未配置 WEBDAV_BASEURL")

	service = pack_module.PackService(
		export_func=broken, cache=FakeCache())

	with pytest.raises(
		pack_module.PackConfigError, match="WEBDAV_BASEURL"):
		run(service.pack(pack_module.PackPeriod(2026)))


def test_pack_wraps_other_errors() -> None:
	async def broken(year, half, month=None, quarter=None, quiet=False):
		raise OSError("disk full")

	service = pack_module.PackService(
		export_func=broken, cache=FakeCache())

	with pytest.raises(pack_module.PackError, match="disk full"):
		run(service.pack(pack_module.PackPeriod(2026)))


def test_pack_rejects_concurrent_run() -> None:
	async def scenario() -> None:
		started = asyncio.Event()
		release = asyncio.Event()

		async def slow_export(year, half, month=None, quarter=None, quiet=False):
			started.set()
			await release.wait()
			return ExportResult(Path("x"), Path("x"))

		service = pack_module.PackService(
			export_func=slow_export, cache=FakeCache())
		task = asyncio.create_task(
			service.pack(pack_module.PackPeriod(2026)))
		await started.wait()
		with pytest.raises(pack_module.PackBusyError):
			await service.pack(pack_module.PackPeriod(2026))
		release.set()
		await task

	asyncio.run(scenario())


def test_cached_pack_does_not_take_the_running_slot() -> None:
	"""命中缓存不占名额，也不把别人正在打的包挤掉。"""
	cache = FakeCache()
	cache.set("pack:2026", "F1", file_name="2026.zip")

	async def export(year, half, month=None, quarter=None, quiet=False):
		raise AssertionError("命中缓存不应导出")

	service = pack_module.PackService(export_func=export, cache=cache)
	assert service.try_acquire() is True
	try:
		result = run(service.pack(pack_module.PackPeriod(2026)))
		assert result.from_cache is True
		assert result.file_id == "F1"
		assert service.try_acquire() is False
	finally:
		service.release()


def test_locked_pack_keeps_slot_until_caller_releases(tmp_path: Path) -> None:
	"""调用方先占名额时，pack 结束不释放，上传还能算在同一次打包里。"""
	archive = tmp_path / "2026.zip"
	archive.write_bytes(b"zip")

	async def export(year, half, month=None, quarter=None, quiet=False):
		return ExportResult(archive, tmp_path, downloaded=1)

	service = pack_module.PackService(export_func=export, cache=FakeCache())
	assert service.try_acquire() is True
	try:
		result = run(service.pack(
			pack_module.PackPeriod(2026), locked=True))
		assert result.path == archive
		assert service.try_acquire() is False
	finally:
		service.release()
	assert service.try_acquire() is True
	service.release()


class FakeAdminPolicy:
	def __init__(self, allowed: bool) -> None:
		self.allowed = allowed

	async def check(self, user_id):
		return AdminDecision(str(user_id), self.allowed)


class FakeUser:
	id = 42


class FakeNotice:
	def __init__(self) -> None:
		self.edits: list[tuple[str, dict]] = []

	async def edit_text(self, text: str, **kwargs) -> None:
		self.edits.append((text, kwargs))


class FakeMessage:
	def __init__(self) -> None:
		self.replies: list[tuple[str, dict]] = []
		self.edits: list[tuple[str, dict]] = []
		self.notice = FakeNotice()

	async def reply_text(self, text: str, **kwargs):
		self.replies.append((text, kwargs))
		return self.notice

	async def edit_text(self, text: str, **kwargs) -> None:
		self.edits.append((text, kwargs))


class FakeApplication:
	def __init__(self) -> None:
		self.tasks: list[asyncio.Task] = []

	def create_task(self, coro):
		task = asyncio.ensure_future(coro)
		self.tasks.append(task)
		return task


class FakeContext:
	def __init__(self, *args: str) -> None:
		self.args = list(args)
		self.bot = object()
		self.application = FakeApplication()


class FakeUpdate:
	def __init__(self) -> None:
		self.effective_user = FakeUser()
		self.effective_message = FakeMessage()
		self.callback_query = None


class FakeQuery:
	def __init__(self) -> None:
		self.answers: list[tuple] = []
		self.message = FakeMessage()

	async def answer(self, *args, **kwargs) -> None:
		self.answers.append((args, kwargs))


class FakeSent:
	def __init__(self, file_id: str = "F1") -> None:
		self.file_id = file_id
		self.message_id = 1


class FakeUpload:
	def __init__(self, error: Exception | None = None) -> None:
		self.error = error
		self.calls: list[dict] = []

	async def __call__(self, update, context, **kwargs):
		self.calls.append(kwargs)
		if self.error is not None:
			raise self.error
		return FakeSent()


class FakeService:
	def __init__(self, result) -> None:
		self._result = result
		self.remembered: list[tuple] = []
		self.cleaned: list = []
		self.forgotten: list = []
		self.acquired = False
		self.released = False

	def cached_file(self, period) -> str:
		if self._result.from_cache:
			return self._result.file_id
		return ""

	def try_acquire(self) -> bool:
		self.acquired = True
		return True

	def release(self) -> None:
		self.released = True

	async def pack(self, period, *, force: bool = False, locked: bool = False):
		return self._result

	def remember(self, period, file_id, *, filename: str = "") -> None:
		self.remembered.append((period, file_id, filename))

	def forget(self, period) -> None:
		self.forgotten.append(period)

	async def cleanup(self, result) -> None:
		self.cleaned.append(result)


def patch_admin(monkeypatch, allowed: bool = True) -> None:
	monkeypatch.setattr(
		pack_handler, "transit_admin_policy",
		lambda bot: FakeAdminPolicy(allowed))


def test_pack_command_denies_non_admin(monkeypatch) -> None:
	patch_admin(monkeypatch, allowed=False)
	update = FakeUpdate()
	context = FakeContext()

	run(pack_handler.pack(update, context))

	assert "仅中转频道管理员" in update.effective_message.replies[0][0]
	assert context.application.tasks == []


def test_pack_command_without_args_sends_buttons(monkeypatch) -> None:
	patch_admin(monkeypatch)
	update = FakeUpdate()
	context = FakeContext()

	run(pack_handler.pack(update, context))

	_, kwargs = update.effective_message.replies[0]
	rows = kwargs["reply_markup"].inline_keyboard
	year = utc_now().year
	assert [[b.text for b in row] for row in rows] == [
		[str(year), f"{year}H1", f"{year}H2"],
		[f"{year}S1", f"{year}S2", f"{year}S3", f"{year}S4"],
	]
	assert [[b.callback_data for b in row] for row in rows] == [
		[f"pk;{year}", f"pk;{year}H1", f"pk;{year}H2"],
		[f"pk;{year}S1", f"pk;{year}S2", f"pk;{year}S3", f"pk;{year}S4"],
	]


def test_pack_command_rejects_bad_period(monkeypatch) -> None:
	patch_admin(monkeypatch)
	update = FakeUpdate()
	context = FakeContext("abc")

	run(pack_handler.pack(update, context))

	assert "用法" in update.effective_message.replies[0][0]
	assert context.application.tasks == []


def test_pack_command_uploads_and_remembers(monkeypatch, tmp_path) -> None:
	patch_admin(monkeypatch)
	archive = tmp_path / "2026H1.zip"
	archive.write_bytes(b"x")
	period = pack_module.PackPeriod(2026, half=1)
	service = FakeService(pack_module.PackResult(
		period, path=archive, filename="2026H1.zip"))
	upload = FakeUpload()
	monkeypatch.setattr(pack_handler, "get_pack_service", lambda: service)
	monkeypatch.setattr(pack_handler, "upload_file", upload)
	update = FakeUpdate()
	context = FakeContext("26H1")

	async def scenario() -> None:
		await pack_handler.pack(update, context)
		await asyncio.gather(*context.application.tasks)

	asyncio.run(scenario())

	assert upload.calls[0]["path"] == archive
	assert service.remembered == [(period, "F1", "2026H1.zip")]
	assert service.cleaned == [service._result]
	assert "已发送" in update.effective_message.notice.edits[-1][0]


def test_pack_command_uses_cached_file_id(monkeypatch) -> None:
	patch_admin(monkeypatch)
	period = pack_module.PackPeriod(2026, half=1)
	service = FakeService(pack_module.PackResult(
		period, file_id="F9", filename="2026H1.zip", from_cache=True))
	upload = FakeUpload()
	monkeypatch.setattr(pack_handler, "get_pack_service", lambda: service)
	monkeypatch.setattr(pack_handler, "upload_file", upload)
	update = FakeUpdate()
	context = FakeContext("26H1")

	async def scenario() -> None:
		await pack_handler.pack(update, context)

	asyncio.run(scenario())

	assert context.application.tasks == []
	assert service.acquired is False
	assert upload.calls[0]["file_id"] == "F9"
	assert service.remembered == []
	assert service.forgotten == []


def test_pack_command_skips_cache_when_failed(monkeypatch, tmp_path) -> None:
	"""有失败文件时上传部分包，但不写缓存，下次重新打包补齐。"""
	patch_admin(monkeypatch)
	archive = tmp_path / "202611.zip"
	archive.write_bytes(b"x")
	period = pack_module.PackPeriod(2026, month=11)
	service = FakeService(pack_module.PackResult(
		period, path=archive, filename="202611.zip", failed=("x",)))
	upload = FakeUpload()
	monkeypatch.setattr(pack_handler, "get_pack_service", lambda: service)
	monkeypatch.setattr(pack_handler, "upload_file", upload)
	update = FakeUpdate()
	context = FakeContext("2611")

	async def scenario() -> None:
		await pack_handler.pack(update, context)
		await asyncio.gather(*context.application.tasks)

	asyncio.run(scenario())

	assert service.remembered == []
	assert service.cleaned == [service._result]
	assert "下次会重新打包补齐" in update.effective_message.notice.edits[-1][0]


def test_pack_command_clears_cache_when_cached_send_fails(monkeypatch) -> None:
	"""缓存 file_id 失效时清缓存，下次重新打包。"""
	patch_admin(monkeypatch)
	period = pack_module.PackPeriod(2026, month=11)
	service = FakeService(pack_module.PackResult(
		period, file_id="F9", filename="202611.zip", from_cache=True))
	upload = FakeUpload(error=RuntimeError("file_id invalid"))
	monkeypatch.setattr(pack_handler, "get_pack_service", lambda: service)
	monkeypatch.setattr(pack_handler, "upload_file", upload)
	update = FakeUpdate()
	context = FakeContext("2611")

	async def scenario() -> None:
		await pack_handler.pack(update, context)
		await asyncio.gather(*context.application.tasks)

	asyncio.run(scenario())

	assert service.forgotten == [period]
	assert "已清除缓存" in update.effective_message.notice.edits[-1][0]


def test_pack_command_empty_resends_buttons(monkeypatch) -> None:
	patch_admin(monkeypatch)
	period = pack_module.PackPeriod(2026, half=1)
	service = FakeService(pack_module.PackResult(period, empty=True))
	monkeypatch.setattr(pack_handler, "get_pack_service", lambda: service)
	update = FakeUpdate()
	context = FakeContext("26H1")

	async def scenario() -> None:
		await pack_handler.pack(update, context)
		await asyncio.gather(*context.application.tasks)

	asyncio.run(scenario())

	text, kwargs = update.effective_message.notice.edits[-1]
	assert "没有可打包" in text
	assert kwargs["reply_markup"] is not None
	assert service.cleaned == [service._result]


def test_pack_command_reports_too_large(monkeypatch) -> None:
	patch_admin(monkeypatch)
	period = pack_module.PackPeriod(2026)
	service = FakeService(pack_module.PackResult(
		period, too_large=True, size=60 * 1024 * 1024))
	upload = FakeUpload()
	monkeypatch.setattr(pack_handler, "get_pack_service", lambda: service)
	monkeypatch.setattr(pack_handler, "upload_file", upload)
	update = FakeUpdate()
	context = FakeContext("26")

	async def scenario() -> None:
		await pack_handler.pack(update, context)
		await asyncio.gather(*context.application.tasks)

	asyncio.run(scenario())

	assert "50 MB" in update.effective_message.notice.edits[-1][0]
	assert upload.calls == []
	assert service.cleaned == []


class BusyService:
	def cached_file(self, period) -> str:
		return ""

	def try_acquire(self) -> bool:
		return False

	def release(self) -> None:
		raise AssertionError("未占名额不应归还")


def test_pack_command_reports_busy(monkeypatch) -> None:
	"""名额已被占住时直接回复，不先说正在打包，也不再排一个后台任务。"""
	patch_admin(monkeypatch)
	monkeypatch.setattr(
		pack_handler, "get_pack_service", lambda: BusyService())
	update = FakeUpdate()
	context = FakeContext("26")

	async def scenario() -> None:
		await pack_handler.pack(update, context)

	asyncio.run(scenario())

	assert context.application.tasks == []
	text = update.effective_message.replies[-1][0]
	assert "已有打包任务" in text
	assert "正在打包" not in text


def test_pack_miss_returns_before_export_and_holds_slot(monkeypatch, tmp_path) -> None:
	"""未命中缓存：当前更新立刻返回，名额一直占到上传结束。"""
	patch_admin(monkeypatch)
	archive = tmp_path / "2026.zip"
	archive.write_bytes(b"x")
	period = pack_module.PackPeriod(2026)
	started = asyncio.Event()
	proceed = asyncio.Event()

	class SlowService:
		def __init__(self) -> None:
			self.held = False
			self.held_at_upload = None

		def cached_file(self, period) -> str:
			return ""

		def try_acquire(self) -> bool:
			if self.held:
				return False
			self.held = True
			return True

		def release(self) -> None:
			self.held = False

		async def pack(self, period, *, force: bool = False, locked: bool = False):
			assert locked is True
			assert self.held is True
			started.set()
			await proceed.wait()
			return pack_module.PackResult(
				period, path=archive, filename="2026.zip")

		def remember(self, period, file_id, *, filename: str = "") -> None:
			return None

		async def cleanup(self, result) -> None:
			return None

	service = SlowService()
	upload = FakeUpload()

	async def tracked_upload(update, context, **kwargs):
		service.held_at_upload = service.held
		return await upload(update, context, **kwargs)

	monkeypatch.setattr(pack_handler, "get_pack_service", lambda: service)
	monkeypatch.setattr(pack_handler, "upload_file", tracked_upload)
	update = FakeUpdate()
	context = FakeContext("26")
	other = FakeUpdate()
	other_context = FakeContext("26")

	async def scenario() -> None:
		await pack_handler.pack(update, context)
		assert context.application.tasks
		assert upload.calls == []
		await started.wait()
		assert service.held is True
		await pack_handler.pack(other, other_context)
		proceed.set()
		await asyncio.gather(*context.application.tasks)

	asyncio.run(scenario())

	assert "正在打包" in update.effective_message.replies[-1][0]
	assert "已有打包任务" in other.effective_message.replies[-1][0]
	assert other_context.application.tasks == []
	assert service.held_at_upload is True
	assert service.held is False
	assert upload.calls[0]["path"] == archive


def test_pack_releases_slot_when_scheduling_fails(monkeypatch) -> None:
	patch_admin(monkeypatch)

	class Slot:
		def __init__(self) -> None:
			self.held = False

		def cached_file(self, period) -> str:
			return ""

		def try_acquire(self) -> bool:
			self.held = True
			return True

		def release(self) -> None:
			self.held = False

	service = Slot()
	monkeypatch.setattr(pack_handler, "get_pack_service", lambda: service)
	update = FakeUpdate()
	context = FakeContext("26")

	def fail(coro):
		coro.close()
		raise RuntimeError("无法排入后台")

	context.application.create_task = fail

	with pytest.raises(RuntimeError, match="无法排入后台"):
		run(pack_handler.pack(update, context))

	assert service.held is False


def test_start_pack_busy_edits_without_packing_notice(monkeypatch) -> None:
	monkeypatch.setattr(
		pack_handler, "get_pack_service", lambda: BusyService())
	update = FakeUpdate()
	update.callback_query = FakeQuery()
	context = FakeContext()

	run(pack_handler.start_pack(
		update, context, pack_module.PackPeriod(2026),
		message=update.callback_query.message))

	text, kwargs = update.callback_query.message.edits[-1]
	assert "已有打包任务" in text
	assert "正在打包" not in text
	assert kwargs["reply_markup"] is not None
	assert context.application.tasks == []


def test_pack_command_reports_unexpected_error(monkeypatch) -> None:
	"""非 PackError 的未预期异常：日志 + 主动上报 + 用户回执。"""
	patch_admin(monkeypatch)
	reported: list = []

	class BrokenService:
		def __init__(self) -> None:
			self.released = False

		def cached_file(self, period) -> str:
			return ""

		def try_acquire(self) -> bool:
			return True

		def release(self) -> None:
			self.released = True

		async def pack(self, period, *, force: bool = False, locked: bool = False):
			raise RuntimeError("boom")

	service = BrokenService()
	monkeypatch.setattr(pack_handler, "get_pack_service", lambda: service)
	monkeypatch.setattr(
		pack_handler, "report_unhandled_error",
		lambda update, context, error: reported.append(error))
	update = FakeUpdate()
	context = FakeContext("26")

	async def scenario() -> None:
		await pack_handler.pack(update, context)
		await asyncio.gather(*context.application.tasks)

	asyncio.run(scenario())

	assert len(reported) == 1
	assert service.released is True
	assert "打包失败" in update.effective_message.notice.edits[-1][0]


def test_pack_callback_requires_admin(monkeypatch) -> None:
	monkeypatch.setattr(
		pack_callback, "transit_admin_policy",
		lambda bot: FakeAdminPolicy(False))
	update = FakeUpdate()
	update.callback_query = FakeQuery()
	context = FakeContext()

	run(pack_callback.pack_period(update, context, data="pk;2026"))

	args, _ = update.callback_query.answers[-1]
	assert "仅中转频道管理员" in args[0]


def test_pack_callback_starts_pack(monkeypatch) -> None:
	monkeypatch.setattr(
		pack_callback, "transit_admin_policy",
		lambda bot: FakeAdminPolicy(True))
	calls: list[tuple] = []

	async def fake_start(update, context, period, *, message=None):
		calls.append((period, message))

	monkeypatch.setattr(pack_callback, "start_pack", fake_start)
	update = FakeUpdate()
	update.callback_query = FakeQuery()
	context = FakeContext()

	run(pack_callback.pack_period(update, context, data="pk;2026H1"))

	assert calls[0][0] == pack_module.PackPeriod(2026, half=1)
