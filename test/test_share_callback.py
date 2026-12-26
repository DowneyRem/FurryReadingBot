"""handlers.callbacks.share：分享到频道时挂的「开源阅读」键盘。

聚焦一个真实缺口：`import_to_legado_keyboard(link)` 需要作品链接，
而分享链路只拿到 `kind;item_id`，链接必须由服务层随产物带过来。

运行（在项目根目录）:
	python -m pytest test/test_share_callback.py -q

说明：不依赖 pytest-asyncio，异步用例统一用 asyncio.run 驱动。
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import services.share_service as share_service_module
from handlers.callbacks import share as share_handler
from handlers.telegram import SentDocument
from policy.author import AuthorPolicy
from services import AutoShareService, ShareResult, ShareService
from services.webdav_service import WebDAVResult
from storage.auto_share import AutoShareStore
from storage.download_quotas import DownloadQuotaStore
from storage.file_cache import FileCacheStore
from storage.members import MemberStore
from storage.share_records import ShareRecordStore


NOVEL_LINK = "https://linpx.ink/pixiv/novel/1"


def run(coro):
	return asyncio.run(coro)


class FakeUser:
	id = 42
	first_name = "Alice"
	last_name = None


class FakeQuery:
	from_user = FakeUser()

	async def edit_message_reply_markup(self, **kwargs) -> None:
		"""分享 / 拒绝都会先清掉按钮；测试里不需要副作用。"""


class FakeUpdate:
	callback_query = FakeQuery()


class FurryLists:
	"""名单替身：所有作者都在兽人作者名单。"""

	class furrylist:
		@staticmethod
		def get_name(author_id) -> str:
			return ""

	def is_blacklisted(self, author_id) -> bool:
		return False

	def is_furryauthor(self, author_id) -> bool:
		return True


def patch_auto_shares(monkeypatch, tmp_path) -> AutoShareStore:
	"""自动私密分享待办换成 tmp_path 上的存储：用例不碰真实 data/。"""
	store = AutoShareStore(
		path=tmp_path / "auto_shares.json", timeout_seconds=1800)
	monkeypatch.setattr(
		share_handler, "AutoShareService",
		lambda: AutoShareService(store=store))
	return store


def patch_handler(monkeypatch, tmp_path, *, link=""):
	"""把 service / 上传 / 回复都换成可观测的替身。"""
	patch_auto_shares(monkeypatch, tmp_path)
	cache = FileCacheStore(
		path=tmp_path / "files_cache.json", default_ttl_days=1)
	if link:
		cache.set(
			"novel:1:txt", "FILE_ID",
			file_name="a.txt", caption="标题", link=link, author_id="456",
			score=5.0, tags=("Furry", "Gay"))
	service = ShareService(
		cache=cache,
		records=ShareRecordStore(
			path=tmp_path / "share_records.json", cooldown_days=1),
		quotas=DownloadQuotaStore(
			path=tmp_path / "download_quotas.json"),
		members=MemberStore(path=tmp_path / "members.json"),
		channels=("channel",),
		group="",
		support_text="频道",
		policy=AuthorPolicy(FurryLists()),
	)
	monkeypatch.setattr(share_handler, "ShareService", lambda: service)

	uploads: list[dict] = []

	async def fake_upload(update, context, **kwargs):
		uploads.append(kwargs)
		return SentDocument(file_id="FILE_ID", message_id=11)

	monkeypatch.setattr(share_handler, "upload_file", fake_upload)

	replies: list[str] = []

	async def fake_reply(update, context, text, **kwargs):
		replies.append(text)

	monkeypatch.setattr(share_handler, "reply", fake_reply)
	return uploads, replies


def keyboard_urls(markup) -> list[str]:
	return [
		button.url
		for row in markup.inline_keyboard
		for button in row
		if button.url
	]


def callback_data(markup) -> list[str]:
	return [
		button.callback_data
		for row in markup.inline_keyboard
		for button in row
		if button.callback_data
	]


def test_share_public_attaches_legado_keyboard(monkeypatch, tmp_path) -> None:
	uploads, replies = patch_handler(monkeypatch, tmp_path, link=NOVEL_LINK)

	run(share_handler.share_public(
		FakeUpdate(), object(), data="snp;novel;1;txt"))

	assert len(uploads) == 1
	assert uploads[0]["chat_id"] == "channel"

	urls = keyboard_urls(uploads[0]["reply_markup"])
	assert any(
		"legado://import/addToBookshelf" in url and NOVEL_LINK in url
		for url in urls
	), urls
	assert "已经公开分享至 channel" in replies[0]


def test_share_private_attaches_legado_keyboard(monkeypatch, tmp_path) -> None:
	uploads, replies = patch_handler(monkeypatch, tmp_path, link=NOVEL_LINK)

	run(share_handler.share_private(
		FakeUpdate(), object(), data="sna;novel;1;txt"))

	urls = keyboard_urls(uploads[0]["reply_markup"])
	assert any(NOVEL_LINK in url for url in urls)
	assert "已经匿名分享至 channel" in replies[0]


def test_share_missing_cache_does_not_upload(monkeypatch, tmp_path) -> None:
	uploads, replies = patch_handler(monkeypatch, tmp_path)

	run(share_handler.share_public(
		FakeUpdate(), object(), data="snp;novel;2;txt"))

	assert uploads == []
	assert replies == ["缓存已失效，请重新下载后再分享"]


def test_share_non_furry_replies_transit(monkeypatch, tmp_path) -> None:
	"""标签没命中 Furry：发到中转频道，挂 cfy / cfn 核验键盘。"""
	monkeypatch.setattr(share_service_module, "TRANSIT_CHANNEL", "@transit")
	uploads, replies = patch_handler(monkeypatch, tmp_path, link=NOVEL_LINK)
	# 覆盖缓存里的标签：同一部作品但没有兽人标签
	share_handler.ShareService().cache.set(
		"novel:1:txt", "FILE_ID",
		file_name="a.txt", caption="标题", link=NOVEL_LINK,
		author_id="456", score=5.0, tags=("Original",))

	run(share_handler.share_public(
		FakeUpdate(), object(), data="snp;novel;1;txt"))

	assert uploads[0]["chat_id"] == "@transit"
	assert "现已转入中转频道 @transit" in replies[0]
	assert "待核验" in uploads[0]["caption"]
	assert callback_data(uploads[0]["reply_markup"]) == [
		f"cfy;{NOVEL_LINK}", f"cfn;{NOVEL_LINK}"]


# ----- 中转卡片：cfy 放行 / cfn 不通过 -----


class FakeTransitMessage:
	def __init__(self, caption: str = "") -> None:
		self.caption = caption
		self.chat_id = "@transit"
		self.message_id = 900


class FakeTransitQuery:
	def __init__(self, caption: str = "") -> None:
		self.from_user = FakeUser()
		self.message = FakeTransitMessage(caption)


class FakeTransitUpdate:
	def __init__(self, caption: str = "") -> None:
		self.callback_query = FakeTransitQuery(caption)
		self.effective_user = FakeUser()


class FakeAuthorPolicy:
	"""作者一律可分享，避免测试依赖真实名单。"""

	class Decision:
		can_download = True

	def check(self, author_id, author_name: str = ""):
		return self.Decision()


def patch_transit(
		monkeypatch, tmp_path, *,
		admin: bool = True, group: str = "@group", fail_on=(),
		mode: str = "prod", score: float = 5.0):
	cache = FileCacheStore(
		path=tmp_path / "files_cache.json", default_ttl_days=1)
	cache.set(
		"novel:1:txt", "FILE_ID",
		file_name="a.txt", caption="标题", link=NOVEL_LINK,
		author_id="456", author_name="作者A", score=score, tags=("Furry",))
	records = ShareRecordStore(
		path=tmp_path / "share_records.json", cooldown_days=1)
	records.record(
		author_id="456", author_name="作者A", kind="novel", item_id="1",
		messages=[("@transit", 900)], title="标题")

	service = ShareService(
		cache=cache,
		records=records,
		members=MemberStore(path=tmp_path / "members.json"),
		policy=FakeAuthorPolicy(),
	)
	monkeypatch.setattr(share_handler, "ShareService", lambda: service)
	# 固定模式 / 频道 / 评分阈值，不依赖本地 .env
	monkeypatch.setattr(share_service_module, "SHARE_MODE", mode)
	monkeypatch.setattr(share_service_module, "FURRY_READING", "@reading")
	monkeypatch.setattr(share_service_module, "FURRY_NOVELS", "@novels")
	monkeypatch.setattr(share_service_module, "TEST_CHANNEL", "@test")
	monkeypatch.setattr(share_service_module, "SHARE_SCORE_THRESHOLD", 7)
	monkeypatch.setattr(
		share_service_module,
		"FURRY_READING_NEW_GROUP" if mode == "prod" else "TEST_GROUP",
		group)

	async def fake_admin(update, context, action: str) -> bool:
		return admin

	monkeypatch.setattr(share_handler, "ensure_transit_admin", fake_admin)

	uploads: list[dict] = []

	async def fake_upload(update, context, **kwargs):
		if kwargs.get("chat_id") in fail_on:
			raise RuntimeError("发送失败")
		uploads.append(kwargs)
		return SentDocument(file_id="FILE_ID", message_id=11)

	monkeypatch.setattr(share_handler, "upload_file", fake_upload)

	closed: list[str] = []

	async def fake_close(update, context, text, *, reply_markup=None):
		closed.append(text)

	monkeypatch.setattr(share_handler, "close_transit_message", fake_close)
	return cache, records, uploads, closed


def test_shared_text_hides_group_and_reports_failure() -> None:
	"""回执只列频道；群组失败也只提示一句，不暴露群 id（一条消息说完）。"""
	result = ShareResult("shared", channels=("@novels",), group_failed=True)

	text = share_handler.shared_text(result, public=True)

	assert "已经公开分享至 @novels" in text
	assert "群组发送失败" in text
	assert "@group" not in text
	assert text.count("\n") == 1


def test_transit_approve_prod_low_score_sends_furry_novels(monkeypatch, tmp_path) -> None:
	"""cfy：prod 低分放行与普通分享同规则 —— 只发兽人小说频道（不带群组）。"""
	caption = f"{share_service_module.TRANSIT_NOTICE}\n\n标题\n\n来自 Alice 的分享"
	_cache, records, uploads, closed = patch_transit(
		monkeypatch, tmp_path, admin=True)

	run(share_handler.share_transit_approve(
		FakeTransitUpdate(caption), object(), data=f"cfy;{NOVEL_LINK}"))

	assert [item["chat_id"] for item in uploads] == ["@novels"]
	for item in uploads:
		# 正式频道都不带「待核验」提示
		assert item["caption"] == "标题\n\n来自 Alice 的分享"
		assert any(
			NOVEL_LINK in url for url in keyboard_urls(item["reply_markup"]))
	assert closed and closed[0].startswith("✅ #兽人小说已放行")
	# 记录里只剩正式频道，下架时才不会追一条已删的中转消息
	rows = records.by_author("456")
	assert [(row.chat_id, row.message_id) for row in rows] == [
		("@novels", 11)]


def test_transit_approve_prod_high_score_sends_reading_novels_and_group(
		monkeypatch, tmp_path) -> None:
	"""cfy：prod 高分放行与普通分享同规则 —— 兽人阅读 + 兽人小说 + 群组。"""
	caption = f"{share_service_module.TRANSIT_NOTICE}\n\n标题"
	_cache, records, uploads, closed = patch_transit(
		monkeypatch, tmp_path, admin=True, score=9.0)

	run(share_handler.share_transit_approve(
		FakeTransitUpdate(caption), object(), data=f"cfy;{NOVEL_LINK}"))

	assert [item["chat_id"] for item in uploads] == [
		"@reading", "@novels", "@group"]
	assert closed and closed[0].startswith("✅ #兽人小说已放行")
	# 放行只补消息，不重复累加分享次数（用户点击分享时已计过 1 次）
	assert records.work("456", "novel", "1").share_count == 1
	rows = records.by_author("456")
	assert [(row.chat_id, row.message_id) for row in rows] == [
		("@reading", 11), ("@novels", 11), ("@group", 11)]


def test_transit_approve_test_mode_uses_test_channel_and_group(
		monkeypatch, tmp_path) -> None:
	"""cfy：test 模式放行与普通分享同规则 —— 测试频道 + TEST_GROUP。"""
	caption = f"{share_service_module.TRANSIT_NOTICE}\n\n标题"
	_cache, records, uploads, closed = patch_transit(
		monkeypatch, tmp_path, admin=True, mode="test")

	run(share_handler.share_transit_approve(
		FakeTransitUpdate(caption), object(), data=f"cfy;{NOVEL_LINK}"))

	assert [item["chat_id"] for item in uploads] == ["@test", "@group"]
	assert closed and closed[0].startswith("✅ #兽人小说已放行")
	rows = records.by_author("456")
	assert [(row.chat_id, row.message_id) for row in rows] == [
		("@test", 11), ("@group", 11)]


def test_transit_approve_without_group(monkeypatch, tmp_path) -> None:
	"""prod 低分且群组没配：只发兽人小说频道，行为与之前一致。"""
	caption = f"{share_service_module.TRANSIT_NOTICE}\n\n标题"
	_cache, records, uploads, closed = patch_transit(
		monkeypatch, tmp_path, admin=True, group="")

	run(share_handler.share_transit_approve(
		FakeTransitUpdate(caption), object(), data=f"cfy;{NOVEL_LINK}"))

	assert [item["chat_id"] for item in uploads] == ["@novels"]
	assert closed and closed[0].startswith("✅ #兽人小说已放行")
	rows = records.by_author("456")
	assert [(row.chat_id, row.message_id) for row in rows] == [("@novels", 11)]


def test_transit_approve_survives_group_failure(monkeypatch, tmp_path) -> None:
	"""test 模式下放行附带 TEST_GROUP：群组发送失败不影响频道放行与记录，回执补一句失败提示。"""
	caption = f"{share_service_module.TRANSIT_NOTICE}\n\n标题"
	_cache, records, uploads, closed = patch_transit(
		monkeypatch, tmp_path, admin=True, fail_on=("@group",), mode="test")

	run(share_handler.share_transit_approve(
		FakeTransitUpdate(caption), object(), data=f"cfy;{NOVEL_LINK}"))

	assert [item["chat_id"] for item in uploads] == ["@test"]
	assert closed and closed[0].startswith("✅ #兽人小说已放行")
	assert "部分目标发送失败" in closed[0]
	rows = records.by_author("456")
	assert [(row.chat_id, row.message_id) for row in rows] == [("@test", 11)]


def test_transit_reject_closes_card(monkeypatch, tmp_path) -> None:
	"""cfn：不发正式频道，删掉卡片并留下未通过回执。"""
	_cache, records, uploads, closed = patch_transit(
		monkeypatch, tmp_path, admin=True)

	run(share_handler.share_transit_reject(
		FakeTransitUpdate(), object(), data=f"cfn;{NOVEL_LINK}"))

	assert uploads == []
	assert closed and closed[0].startswith("❌ #兽人小说未通过")
	assert records.by_author("456") == []


def test_transit_actions_require_admin(monkeypatch, tmp_path) -> None:
	"""非管理员点 cfy / cfn：既不转发也不动卡片。"""
	_cache, _records, uploads, closed = patch_transit(
		monkeypatch, tmp_path, admin=False)

	run(share_handler.share_transit_approve(
		FakeTransitUpdate(), object(), data=f"cfy;{NOVEL_LINK}"))
	run(share_handler.share_transit_reject(
		FakeTransitUpdate(), object(), data=f"cfn;{NOVEL_LINK}"))

	assert uploads == []
	assert closed == []


# ----- WebDAV：确认后上传长期区，拒绝只删本地 -----


class FakeWebDAV:
	enabled = True

	def __init__(self) -> None:
		self.uploaded: list[str] = []

	async def upload(self, path) -> WebDAVResult:
		self.uploaded.append(str(path))
		return WebDAVResult(True, "兽人小说/小说/2026/11/a.txt")


class FakeTgFile:
	async def download_to_drive(self, custom_path) -> None:
		Path(custom_path).write_text("正文", encoding="utf-8")


class FakeBot:
	async def get_file(self, file_id: str) -> FakeTgFile:
		return FakeTgFile()


class FakeContext:
	bot = FakeBot()


def make_cache(tmp_path, *, local_path: str = "") -> FileCacheStore:
	cache = FileCacheStore(
		path=tmp_path / "files_cache.json", default_ttl_days=1)
	cache.set(
		"novel:1:txt", "FILE_ID", file_name="a.txt", caption="标题",
		link=NOVEL_LINK, author_id="456", local_path=local_path)
	return cache


def test_archive_official_uploads_local(monkeypatch, tmp_path) -> None:
	local = tmp_path / "a.txt"
	local.write_text("正文", encoding="utf-8")
	fake = FakeWebDAV()
	monkeypatch.setattr(share_handler, "WebDAVService", lambda: fake)

	run(share_handler.archive_official(
		FakeUpdate(), FakeContext(),
		file_id="FILE_ID", filename="a.txt", item_id="1",
		local_path=str(local)))

	assert fake.uploaded == [str(local)]


def test_archive_official_falls_back_to_get_file(monkeypatch, tmp_path) -> None:
	monkeypatch.setattr(share_handler, "FALLBACK_DIR", tmp_path / "webdav")
	fake = FakeWebDAV()
	monkeypatch.setattr(share_handler, "WebDAVService", lambda: fake)

	run(share_handler.archive_official(
		FakeUpdate(), FakeContext(),
		file_id="FILE_ID", filename="a.txt", item_id="1",
		local_path=""))

	assert len(fake.uploaded) == 1
	assert not Path(fake.uploaded[0]).exists()


def test_share_reject_schedules_delete_local(monkeypatch, tmp_path) -> None:
	patch_auto_shares(monkeypatch, tmp_path)
	calls: list[dict] = []
	monkeypatch.setattr(
		share_handler, "schedule_delete_cached",
		lambda context, **kwargs: calls.append(kwargs))

	run(share_handler.share_reject(
		FakeUpdate(), object(), data="snn;novel;1;txt"))

	assert calls == [{
		"kind": "novel",
		"item_id": "1",
		"file_type": "txt",
	}]


def test_share_cooldown_does_not_archive(monkeypatch, tmp_path) -> None:
	"""撞冷却只提示，不再补归档。"""
	patch_auto_shares(monkeypatch, tmp_path)

	class FakeShareService:
		async def share(self, request, *, upload):
			return ShareResult(
				"cooldown", remaining_seconds=3600, channels=("channel",))

	monkeypatch.setattr(
		share_handler, "ShareService", lambda: FakeShareService())
	replies: list[str] = []

	async def fake_reply(update, context, text, **kwargs) -> None:
		replies.append(text)

	monkeypatch.setattr(share_handler, "reply", fake_reply)

	run(share_handler.share_public(
		FakeUpdate(), object(), data="snp;novel;1;txt"))

	assert "刚刚已经分享过" in replies[0]


def test_share_forbidden_deletes_local(monkeypatch, tmp_path) -> None:
	"""作者被禁止：删本地，不上传网盘。"""
	patch_auto_shares(monkeypatch, tmp_path)

	class FakeShareService:
		async def share(self, request, *, upload):
			return ShareResult(
				"forbidden", author_status="blacklisted", author_name="作者")

	monkeypatch.setattr(
		share_handler, "ShareService", lambda: FakeShareService())
	calls: list[dict] = []
	monkeypatch.setattr(
		share_handler, "schedule_delete_cached",
		lambda context, **kwargs: calls.append(kwargs))
	replies: list[str] = []

	async def fake_reply(update, context, text, **kwargs) -> None:
		replies.append(text)

	monkeypatch.setattr(share_handler, "reply", fake_reply)

	run(share_handler.share_public(
		FakeUpdate(), object(), data="snp;novel;1;txt"))

	assert calls == [{
		"kind": "novel",
		"item_id": "1",
		"file_type": "txt",
	}]
	assert "已禁止" in replies[0]


def test_transit_approve_schedules_archive_then_delete(monkeypatch, tmp_path) -> None:
	"""cfy 放行 = 确认分享：上传长期区后再删本地。"""
	caption = f"{share_service_module.TRANSIT_NOTICE}\n\n标题"
	_cache, _records, _uploads, closed = patch_transit(
		monkeypatch, tmp_path, admin=True)
	calls: list[dict] = []
	monkeypatch.setattr(
		share_handler, "schedule_archive_then_delete",
		lambda update, context, **kwargs: calls.append(kwargs))

	run(share_handler.share_transit_approve(
		FakeTransitUpdate(caption), object(), data=f"cfy;{NOVEL_LINK}"))

	assert calls[0]["cache_key"] == "novel:1:txt"
	assert calls[0]["item_id"] == "1"
	assert closed and closed[0].startswith("✅ #兽人小说已放行")


def test_transit_reject_deletes_local(monkeypatch, tmp_path) -> None:
	"""cfn 不通过：删本地，不上传网盘；已有缓存时直接传路径，不再重复查缓存。"""
	_cache, _records, _uploads, _closed = patch_transit(
		monkeypatch, tmp_path, admin=True)
	calls: list[dict] = []
	monkeypatch.setattr(
		share_handler, "schedule_delete_local",
		lambda context, **kwargs: calls.append(kwargs))

	run(share_handler.share_transit_reject(
		FakeTransitUpdate(), object(), data=f"cfn;{NOVEL_LINK}"))

	assert calls == [{
		"cache_key": "novel:1:txt",
		"local_path": "",
	}]
