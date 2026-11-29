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
from services.share_service import ShareResult, ShareService
from services.webdav_service import WebDAVResult
from storage.file_cache import FileCacheStore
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


def patch_handler(monkeypatch, tmp_path, *, link=""):
	"""把 service / 上传 / 回复都换成可观测的替身。"""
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
		remote_path: str = ""):
	cache = FileCacheStore(
		path=tmp_path / "files_cache.json", default_ttl_days=1)
	cache.set(
		"novel:1:txt", "FILE_ID",
		file_name="a.txt", caption="标题", link=NOVEL_LINK,
		author_id="456", author_name="作者A", score=5.0, tags=("Furry",),
		remote_path=remote_path)
	records = ShareRecordStore(
		path=tmp_path / "share_records.json", cooldown_days=1)
	records.record(
		author_id="456", author_name="作者A", kind="novel", item_id="1",
		messages=[("@transit", 900)], title="标题")

	monkeypatch.setattr(share_handler, "get_file_cache", lambda: cache)
	monkeypatch.setattr(share_handler, "get_share_records", lambda: records)
	# 测试不依赖本地 .env 的 SHARE_MODE：固定 prod，才会用 FURRY_READING_NEW_GROUP
	monkeypatch.setattr(share_service_module, "SHARE_MODE", "prod")
	monkeypatch.setattr(share_service_module, "FURRY_NOVELS", "@novels")
	monkeypatch.setattr(
		share_service_module, "FURRY_READING_NEW_GROUP", group)
	monkeypatch.setattr(share_handler, "AuthorPolicy", FakeAuthorPolicy)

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


def test_transit_approve_sends_to_furry_novels_and_group(monkeypatch, tmp_path) -> None:
	"""cfy：放行按兽人小说分享处理 —— 频道 + 群组，都挂开源阅读键盘。"""
	caption = f"{share_service_module.TRANSIT_NOTICE}\n\n标题\n\n来自 Alice 的分享"
	_cache, records, uploads, closed = patch_transit(
		monkeypatch, tmp_path, admin=True)

	run(share_handler.share_transit_approve(
		FakeTransitUpdate(caption), object(), data=f"cfy;{NOVEL_LINK}"))

	assert [item["chat_id"] for item in uploads] == ["@novels", "@group"]
	for item in uploads:
		# 正式频道 / 群组都不带「待核验」提示
		assert item["caption"] == "标题\n\n来自 Alice 的分享"
		assert any(
			NOVEL_LINK in url for url in keyboard_urls(item["reply_markup"]))
	assert closed and closed[0].startswith("✅ #兽人小说已放行")
	# 记录里只剩正式频道 / 群组，下架时才不会追一条已删的中转消息
	rows = records.by_author("456")
	assert [(row.chat_id, row.message_id) for row in rows] == [
		("@novels", 11), ("@group", 11)]


def test_transit_approve_without_group(monkeypatch, tmp_path) -> None:
	"""群组没配：只发兽人小说频道，行为与之前一致。"""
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
	"""群组发送失败不影响频道放行与记录，回执补一句失败提示。"""
	caption = f"{share_service_module.TRANSIT_NOTICE}\n\n标题"
	_cache, records, uploads, closed = patch_transit(
		monkeypatch, tmp_path, admin=True, fail_on=("@group",))

	run(share_handler.share_transit_approve(
		FakeTransitUpdate(caption), object(), data=f"cfy;{NOVEL_LINK}"))

	assert [item["chat_id"] for item in uploads] == ["@novels"]
	assert closed and closed[0].startswith("✅ #兽人小说已放行")
	assert "部分目标发送失败" in closed[0]
	rows = records.by_author("456")
	assert [(row.chat_id, row.message_id) for row in rows] == [("@novels", 11)]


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


# ----- WebDAV 两段式：确认后 MOVE，拒绝后删除 -----


class FakeWebDAV:
	enabled = True

	def __init__(self, *, promote_ok: bool = True) -> None:
		self.promote_ok = promote_ok
		self.promoted: list[str] = []
		self.discarded: list[str] = []
		self.uploaded: list[str] = []

	async def promote(self, remote_path: str) -> WebDAVResult:
		self.promoted.append(remote_path)
		if self.promote_ok:
			return WebDAVResult(True, "兽人小说/小说/2026/11/a.txt")
		return WebDAVResult(False, "兽人小说/小说/2026/11/a.txt", "404")

	async def discard(self, remote_path: str) -> WebDAVResult:
		self.discarded.append(remote_path)
		return WebDAVResult(True, remote_path)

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


def make_cache(tmp_path, *, remote_path: str = "") -> FileCacheStore:
	cache = FileCacheStore(
		path=tmp_path / "files_cache.json", default_ttl_days=1)
	cache.set(
		"novel:1:txt", "FILE_ID", file_name="a.txt", caption="标题",
		link=NOVEL_LINK, author_id="456", remote_path=remote_path)
	return cache


def test_promote_archive_moves_pending_and_clears_cache(monkeypatch, tmp_path) -> None:
	cache = make_cache(tmp_path, remote_path="兽人小说/待确认/2026/11/a.txt")
	monkeypatch.setattr(share_handler, "get_file_cache", lambda: cache)
	fake = FakeWebDAV()
	monkeypatch.setattr(share_handler, "WebDAVService", lambda: fake)

	run(share_handler.promote_archive(
		FakeUpdate(), object(),
		remote_path="兽人小说/待确认/2026/11/a.txt",
		file_id="FILE_ID", filename="a.txt", item_id="1",
		cache_key="novel:1:txt"))

	assert fake.promoted == ["兽人小说/待确认/2026/11/a.txt"]
	assert cache.get_valid("novel:1:txt").remote_path == ""


def test_promote_archive_falls_back_to_get_file(monkeypatch, tmp_path) -> None:
	"""临时区已过期（MOVE 404）时，用 file_id 取回一次仍要进长期区。"""
	cache = make_cache(tmp_path, remote_path="兽人小说/待确认/2026/11/a.txt")
	monkeypatch.setattr(share_handler, "get_file_cache", lambda: cache)
	monkeypatch.setattr(share_handler, "FALLBACK_DIR", tmp_path / "webdav")
	fake = FakeWebDAV(promote_ok=False)
	monkeypatch.setattr(share_handler, "WebDAVService", lambda: fake)

	run(share_handler.promote_archive(
		FakeUpdate(), FakeContext(),
		remote_path="兽人小说/待确认/2026/11/a.txt",
		file_id="FILE_ID", filename="a.txt", item_id="1",
		cache_key="novel:1:txt"))

	assert fake.promoted == ["兽人小说/待确认/2026/11/a.txt"]
	assert len(fake.uploaded) == 1
	assert fake.uploaded[0].endswith("a.txt")
	assert not Path(fake.uploaded[0]).exists()  # 兜底临时文件已删


def test_discard_archive_deletes_pending_and_clears_cache(monkeypatch, tmp_path) -> None:
	cache = make_cache(tmp_path, remote_path="兽人小说/待确认/2026/11/a.txt")
	monkeypatch.setattr(share_handler, "get_file_cache", lambda: cache)
	fake = FakeWebDAV()
	monkeypatch.setattr(share_handler, "WebDAVService", lambda: fake)

	run(share_handler.discard_archive(
		object(),
		remote_path="兽人小说/待确认/2026/11/a.txt",
		cache_key="novel:1:txt"))

	assert fake.discarded == ["兽人小说/待确认/2026/11/a.txt"]
	assert cache.get_valid("novel:1:txt").remote_path == ""


def test_share_reject_schedules_discard(monkeypatch, tmp_path) -> None:
	calls: list[dict] = []
	monkeypatch.setattr(
		share_handler, "schedule_discard_cached",
		lambda context, **kwargs: calls.append(kwargs))

	run(share_handler.share_reject(
		FakeUpdate(), object(), data="snn;novel;1;txt"))

	assert calls == [{
		"kind": "novel",
		"item_id": "1",
		"file_type": "txt",
	}]


def test_share_cooldown_promotes_cached_archive(monkeypatch) -> None:
	"""撞冷却说明此前已确认分享过：按已确认处理，确保长期区有副本。"""
	class FakeShareService:
		async def share(self, request, *, upload):
			return ShareResult(
				"cooldown", remaining_seconds=3600, channels=("channel",))

	monkeypatch.setattr(
		share_handler, "ShareService", lambda: FakeShareService())
	calls: list[dict] = []
	monkeypatch.setattr(
		share_handler, "schedule_promote_cached",
		lambda update, context, **kwargs: calls.append(kwargs))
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
	assert "刚刚已经分享过" in replies[0]


def test_share_forbidden_discards_cached_archive(monkeypatch) -> None:
	"""作者被禁止时不是「确认分享」：临时区副本立即删除。"""
	class FakeShareService:
		async def share(self, request, *, upload):
			return ShareResult(
				"forbidden", author_status="blacklisted", author_name="作者")

	monkeypatch.setattr(
		share_handler, "ShareService", lambda: FakeShareService())
	calls: list[dict] = []
	monkeypatch.setattr(
		share_handler, "schedule_discard_cached",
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


def test_transit_approve_promotes_pending_archive(monkeypatch, tmp_path) -> None:
	"""cfy 放行 = 确认分享：把临时区文件转长期区。"""
	caption = f"{share_service_module.TRANSIT_NOTICE}\n\n标题"
	_cache, _records, _uploads, closed = patch_transit(
		monkeypatch, tmp_path, admin=True,
		remote_path="兽人小说/待确认/2026/11/a.txt")
	calls: list[dict] = []
	monkeypatch.setattr(
		share_handler, "schedule_promote",
		lambda update, context, **kwargs: calls.append(kwargs))

	run(share_handler.share_transit_approve(
		FakeTransitUpdate(caption), object(), data=f"cfy;{NOVEL_LINK}"))

	assert calls[0]["remote_path"] == "兽人小说/待确认/2026/11/a.txt"
	assert calls[0]["cache_key"] == "novel:1:txt"
	assert closed and closed[0].startswith("✅ #兽人小说已放行")


def test_transit_reject_discards_pending_archive(monkeypatch, tmp_path) -> None:
	"""cfn 不通过 = 未确认：删掉临时区副本。"""
	_cache, _records, _uploads, _closed = patch_transit(
		monkeypatch, tmp_path, admin=True,
		remote_path="兽人小说/待确认/2026/11/a.txt")
	calls: list[dict] = []
	monkeypatch.setattr(
		share_handler, "schedule_discard_cached",
		lambda context, **kwargs: calls.append(kwargs))

	run(share_handler.share_transit_reject(
		FakeTransitUpdate(), object(), data=f"cfn;{NOVEL_LINK}"))

	assert calls == [{
		"kind": "novel",
		"item_id": "1",
		"file_type": "txt",
	}]
