"""handlers.callbacks.download：文件发给用户后，把 caption 留档到测试频道。

运行（在项目根目录）:
	python -m pytest test/test_download_callback.py -q

说明：`DownloadService.deliver` 换成直接调用上传适配器的替身，handler 本身
走真实代码，这样「上传成功 → 发日志」的顺序改了就会红。
"""

from __future__ import annotations

import asyncio

import pytest
from telegram.constants import ParseMode

from handlers.callbacks import download as download_handler
from handlers.callbacks.download import download_log_text
from handlers.telegram import SentDocument
from handlers.telegram import log_channel
from services import (
	DownloadArtifact,
	DownloadOutcome,
	DownloadQuotaExceededError,
	DownloadService,
	get_author_pack_limiter,
	get_series_zip_limiter,
)


LINK = "https://linpx.ink/pixiv/novel/1"
CAPTION = "标题\n作者：作者A (#a456)"


def run(coro):
	return asyncio.run(coro)


class FakeUser:
	id = 8592084898
	first_name = "Alice"
	last_name = "Wang"


class FakeQuery:
	"""回调消息：没有 message，成功走完时不会触发结尾的编辑 / 延时删除。"""

	message = None

	def __init__(self) -> None:
		self.edits: list[str] = []

	async def edit_message_text(self, text, **kwargs) -> None:
		self.edits.append(text)


class FakeUpdate:
	def __init__(self) -> None:
		self.callback_query = FakeQuery()
		self.effective_user = FakeUser()


class FakeBot:
	def __init__(self, *, fail: bool = False) -> None:
		self.messages: list[dict] = []
		self.fail = fail

	async def send_message(self, **kwargs) -> None:
		if self.fail:
			raise RuntimeError("Telegram 挂了")
		self.messages.append(kwargs)


class FakeApplication:
	def __init__(self) -> None:
		self.tasks: list[asyncio.Task] = []

	def create_task(self, coro):
		task = asyncio.get_running_loop().create_task(coro)
		self.tasks.append(task)
		return task


class FakeChat:
	id = 100


class FakeContext:
	def __init__(self, *, fail: bool = False, application=None) -> None:
		self.bot = FakeBot(fail=fail)
		self.application = application


def patch_handler(monkeypatch, *, kind="novel", caption=CAPTION, fail_log=False):
	"""把 service 与上传换成替身；日志发送走真实代码（只看 fake bot 收到什么）。"""
	artifact = DownloadArtifact(
		kind=kind,
		item_id="1",
		file_type="txt",
		target_link=LINK,
		caption=caption,
		cache_key="novel:1:txt",
		filename="a.txt",
		score=5.0,
	)
	uploads: list[dict] = []

	async def fake_upload(update, context, **kwargs):
		uploads.append(kwargs)
		return SentDocument(file_id="FILE_ID", message_id=1)

	async def fake_deliver(self, action, link, *, upload, user_id=None):
		await upload(artifact)
		return DownloadOutcome(artifact=artifact)

	monkeypatch.setattr(download_handler, "upload_file", fake_upload)
	monkeypatch.setattr(
		DownloadService, "supports_action", classmethod(lambda cls, action: True))
	monkeypatch.setattr(DownloadService, "deliver", fake_deliver)
	monkeypatch.setattr(log_channel, "TEST_CHANNEL", "@test")
	return uploads, FakeContext(fail=fail_log)


def test_log_text_has_tag_applicant_and_caption() -> None:
	"""日志版式：标签 + 申请人（名字挂 tg 链接）同一行，下一行起是文件原有 caption。"""
	text = download_log_text("novel", FakeUser(), CAPTION)

	assert text == (
		"#下载单篇 "
		f'<a href="tg://user?id=8592084898">Alice Wang</a>（#u8592084898）\n'
		"标题\n作者：作者A (#a456)"
	)


def test_unknown_kind_falls_back_to_plain_download_tag() -> None:
	"""未登记的 kind 不能拼出「None」：退回 #下载，申请人照常带链接。"""
	text = download_log_text("weird", FakeUser(), CAPTION)

	assert text.startswith(
		'#下载 <a href="tg://user?id=8592084898">Alice Wang</a>（#u8592084898）\n')


@pytest.mark.parametrize(
	("kind", "tag"),
	[("novel", "#下载单篇"), ("series", "#下载系列"), ("author", "#下载作者")],
)
def test_download_kind_maps_to_tag(monkeypatch, kind, tag) -> None:
	_patch, context = patch_handler(monkeypatch, kind=kind)

	run(download_handler.download(FakeUpdate(), context, data=f"dn;{LINK}"))

	assert context.bot.messages[0]["text"].startswith(tag + " ")


def test_log_escapes_html_in_name_and_caption() -> None:
	"""HTML 解析下，昵称 / caption 里的 & < > 必须转义，否则整条日志发不出去。"""
	class RiskyUser:
		id = 1
		first_name = "A&B"
		last_name = "<script>"

	text = download_log_text("novel", RiskyUser(), "章节 <1> & 附录")

	assert "A&amp;B &lt;script&gt;" in text
	assert "章节 &lt;1&gt; &amp; 附录" in text


def test_caption_is_logged_to_test_channel(monkeypatch) -> None:
	uploads, context = patch_handler(monkeypatch)

	run(download_handler.download(FakeUpdate(), context, data=f"dn;{LINK}"))

	assert len(uploads) == 1
	logs = context.bot.messages
	assert len(logs) == 1
	assert logs[0]["chat_id"] == "@test"
	assert logs[0]["parse_mode"] == ParseMode.HTML
	assert logs[0]["disable_web_page_preview"] is True

	text = logs[0]["text"]
	assert text == (
		"#下载单篇 "
		'<a href="tg://user?id=8592084898">Alice Wang</a>（#u8592084898）\n'
		+ CAPTION
	)


def test_empty_caption_is_not_logged(monkeypatch) -> None:
	"""没有 caption 就没有可留档的内容，不该给测试频道发空消息。"""
	uploads, context = patch_handler(monkeypatch, caption="")

	run(download_handler.download(FakeUpdate(), context, data=f"dn;{LINK}"))

	assert len(uploads) == 1
	assert context.bot.messages == []


def test_log_failure_does_not_break_download(monkeypatch) -> None:
	"""日志是旁路：测试频道发送失败，用户照样拿到文件。"""
	uploads, context = patch_handler(monkeypatch, fail_log=True)

	run(download_handler.download(FakeUpdate(), context, data=f"dn;{LINK}"))

	assert len(uploads) == 1
	assert context.bot.messages == []


def test_download_passes_telegram_user_id_to_service(monkeypatch) -> None:
	"""下载作者按 TG 用户扣配额：handler 必须把点按钮的人传给 service。"""
	seen: list = []

	async def fake_deliver(self, action, link, *, upload, user_id=None):
		seen.append((action, user_id))
		return DownloadOutcome()

	monkeypatch.setattr(
		DownloadService, "supports_action", classmethod(lambda cls, action: True))
	monkeypatch.setattr(DownloadService, "deliver", fake_deliver)

	run(download_handler.download(
		FakeUpdate(), FakeContext(), data=f"dan;{LINK}"))

	assert seen == [("dan", FakeUser.id)]


def test_quota_exceeded_replies_limit_rules(monkeypatch) -> None:
	"""当日下载作者次数用完：提示基础次数 / 公开分享奖励 / 上限。"""
	replies: list[str] = []

	async def fake_reply(update, context, text, **kwargs):
		replies.append(text)

	async def fake_deliver(self, action, link, *, upload, user_id=None):
		raise DownloadQuotaExceededError(
			used=2, limit=2, base_limit=2, share_bonus=1, max_limit=5,
			member_max_limit=10)

	monkeypatch.setattr(download_handler, "reply", fake_reply)
	monkeypatch.setattr(
		DownloadService, "supports_action", classmethod(lambda cls, action: True))
	monkeypatch.setattr(DownloadService, "deliver", fake_deliver)

	run(download_handler.download(
		FakeUpdate(), FakeContext(), data=f"dan;{LINK}"))

	assert len(replies) == 1
	assert "今日下载作者次数已用完（2/2 次）" in replies[0]
	assert "每天可下载作者 2 次" in replies[0]
	assert "每公开分享一次可增加 1 次" in replies[0]
	assert "最多 5 次" in replies[0]
	assert "开通会员可提升至每天最多 10 次" in replies[0]


def test_quota_exceeded_replies_member_rules(monkeypatch) -> None:
	"""会员用完额度：文案按会员基础（含加成）与会员封顶说明。"""
	replies: list[str] = []

	async def fake_reply(update, context, text, **kwargs):
		replies.append(text)

	async def fake_deliver(self, action, link, *, upload, user_id=None):
		raise DownloadQuotaExceededError(
			used=6, limit=6, base_limit=1, share_bonus=1, max_limit=5,
			is_member=True, member_bonus=5, member_max_limit=10)

	monkeypatch.setattr(download_handler, "reply", fake_reply)
	monkeypatch.setattr(
		DownloadService, "supports_action", classmethod(lambda cls, action: True))
	monkeypatch.setattr(DownloadService, "deliver", fake_deliver)

	run(download_handler.download(
		FakeUpdate(), FakeContext(), data=f"dan;{LINK}"))

	assert len(replies) == 1
	assert "今日下载作者次数已用完（6/6 次）" in replies[0]
	assert "会员每天基础 6 次" in replies[0]
	assert "最多 10 次" in replies[0]
	assert "开通会员" not in replies[0]


def test_author_pack_cache_miss_returns_before_fetch(monkeypatch) -> None:
	"""未命中缓存的作者整包：按钮处理先返回，抓取在后台任务里做。"""
	get_author_pack_limiter().reset()
	started = asyncio.Event()
	release = asyncio.Event()
	seen: dict = {}

	async def fake_deliver(self, action, link, *, upload, user_id=None, quota_reserved=False):
		seen["quota_reserved"] = quota_reserved
		seen["user_id"] = user_id
		started.set()
		await release.wait()
		artifact = DownloadArtifact(
			kind="author", item_id="42", file_type="zip",
			target_link=LINK, caption=CAPTION, cache_key="author:42:zip",
			filename="a.zip",
		)
		await upload(artifact)
		return DownloadOutcome(artifact=artifact)

	async def fake_upload(update, context, **kwargs):
		return SentDocument(file_id="FILE_ID", message_id=1)

	monkeypatch.setattr(DownloadService, "deliver", fake_deliver)
	monkeypatch.setattr(DownloadService, "has_cached_author_pack", lambda self, link: False)
	monkeypatch.setattr(DownloadService, "reserve_author_quota", lambda self, user_id: None)
	monkeypatch.setattr(download_handler, "upload_file", fake_upload)
	monkeypatch.setattr(log_channel, "TEST_CHANNEL", "")

	application = FakeApplication()
	context = FakeContext(application=application)
	update = FakeUpdate()
	update.effective_chat = FakeChat()

	async def scenario() -> None:
		await download_handler.download(update, context, data=f"dan;{LINK}")
		assert started.is_set() is False
		assert update.callback_query.edits == [download_handler.STARTED]
		await started.wait()
		release.set()
		await asyncio.gather(*application.tasks)

	run(scenario())
	assert seen == {"quota_reserved": True, "user_id": FakeUser.id}
	assert get_author_pack_limiter().running == 0


def test_author_pack_cache_hit_stays_on_the_update(monkeypatch) -> None:
	"""缓存命中的作者整包仍在当前更新里发完，不占后台名额。"""
	get_author_pack_limiter().reset()
	seen: list[bool] = []

	async def fake_deliver(self, action, link, *, upload, user_id=None, quota_reserved=False):
		seen.append(quota_reserved)
		return DownloadOutcome()

	monkeypatch.setattr(DownloadService, "deliver", fake_deliver)
	monkeypatch.setattr(DownloadService, "has_cached_author_pack", lambda self, link: True)

	application = FakeApplication()
	run(download_handler.download(
		FakeUpdate(), FakeContext(application=application), data=f"dan;{LINK}"))

	assert seen == [False]
	assert application.tasks == []
	assert get_author_pack_limiter().running == 0


def test_author_pack_busy_does_not_reserve_quota(monkeypatch) -> None:
	"""已有打包在进行时直接拒绝，不扣配额，也不再启动任务。"""
	limiter = get_author_pack_limiter()
	limiter.reset()
	assert limiter.try_acquire() is True
	reserved: list = []
	replies: list[str] = []

	async def fake_reply(update, context, text, **kwargs):
		replies.append(text)

	monkeypatch.setattr(download_handler, "reply", fake_reply)
	monkeypatch.setattr(DownloadService, "has_cached_author_pack", lambda self, link: False)
	monkeypatch.setattr(
		DownloadService, "reserve_author_quota",
		lambda self, user_id: reserved.append(user_id))

	application = FakeApplication()
	run(download_handler.download(
		FakeUpdate(), FakeContext(application=application), data=f"dan;{LINK}"))

	assert reserved == []
	assert application.tasks == []
	assert replies == [download_handler.BUSY]
	limiter.reset()


def test_author_pack_failure_edits_the_notice(monkeypatch) -> None:
	"""后台打包失败时，把「已开始」改成失败说明，并放开名额。"""
	get_author_pack_limiter().reset()

	async def fake_deliver(self, action, link, *, upload, user_id=None, quota_reserved=False):
		raise OSError("disk full")

	monkeypatch.setattr(DownloadService, "deliver", fake_deliver)
	monkeypatch.setattr(DownloadService, "has_cached_author_pack", lambda self, link: False)
	monkeypatch.setattr(DownloadService, "reserve_author_quota", lambda self, user_id: None)

	application = FakeApplication()
	update = FakeUpdate()

	async def scenario() -> None:
		await download_handler.download(
			update, FakeContext(application=application), data=f"dan;{LINK}")
		await asyncio.gather(*application.tasks)

	run(scenario())
	assert update.callback_query.edits[-1] == "生成文件失败（磁盘或权限问题），请稍后重试。"
	assert get_author_pack_limiter().running == 0


def test_series_zip_cache_miss_returns_before_fetch(monkeypatch) -> None:
	"""未命中缓存的系列 zip：按钮处理先返回，抓取在后台做，不扣作者配额。"""
	get_series_zip_limiter().reset()
	get_author_pack_limiter().reset()
	started = asyncio.Event()
	release = asyncio.Event()
	seen: dict = {}
	reserved: list = []

	async def fake_deliver(self, action, link, *, upload, user_id=None, quota_reserved=False):
		seen["action"] = action
		seen["quota_reserved"] = quota_reserved
		started.set()
		await release.wait()
		artifact = DownloadArtifact(
			kind="series", item_id="9", file_type="zip",
			target_link=LINK, caption=CAPTION, cache_key="series:9:zip",
			filename="s.zip",
		)
		await upload(artifact)
		return DownloadOutcome(artifact=artifact)

	async def fake_upload(update, context, **kwargs):
		return SentDocument(file_id="FILE_ID", message_id=1)

	monkeypatch.setattr(DownloadService, "deliver", fake_deliver)
	monkeypatch.setattr(DownloadService, "has_cached_series_zip", lambda self, link: False)
	monkeypatch.setattr(
		DownloadService, "reserve_author_quota",
		lambda self, user_id: reserved.append(user_id))
	monkeypatch.setattr(download_handler, "upload_file", fake_upload)
	monkeypatch.setattr(log_channel, "TEST_CHANNEL", "")

	application = FakeApplication()
	update = FakeUpdate()
	update.effective_chat = FakeChat()

	async def scenario() -> None:
		await download_handler.download(
			update, FakeContext(application=application), data=f"dsz;{LINK}")
		assert started.is_set() is False
		assert update.callback_query.edits == [download_handler.STARTED]
		await started.wait()
		release.set()
		await asyncio.gather(*application.tasks)

	run(scenario())
	assert seen == {"action": "dsz", "quota_reserved": False}
	assert reserved == []
	assert get_series_zip_limiter().running == 0
	assert get_author_pack_limiter().running == 0


def test_series_zip_cache_hit_stays_on_the_update(monkeypatch) -> None:
	"""缓存命中的系列 zip 仍在当前更新里发完，不占后台名额。"""
	get_series_zip_limiter().reset()
	seen: list[str] = []

	async def fake_deliver(self, action, link, *, upload, user_id=None, quota_reserved=False):
		seen.append(action)
		return DownloadOutcome()

	monkeypatch.setattr(DownloadService, "deliver", fake_deliver)
	monkeypatch.setattr(DownloadService, "has_cached_series_zip", lambda self, link: True)

	application = FakeApplication()
	run(download_handler.download(
		FakeUpdate(), FakeContext(application=application), data=f"dsz;{LINK}"))

	assert seen == ["dsz"]
	assert application.tasks == []
	assert get_series_zip_limiter().running == 0


def test_series_zip_busy_does_not_start_another(monkeypatch) -> None:
	"""已有系列 zip 在打包时直接拒绝，不占作者整包名额，也不扣配额。"""
	series = get_series_zip_limiter()
	author = get_author_pack_limiter()
	series.reset()
	author.reset()
	assert series.try_acquire() is True
	reserved: list = []
	replies: list[str] = []

	async def fake_reply(update, context, text, **kwargs):
		replies.append(text)

	monkeypatch.setattr(download_handler, "reply", fake_reply)
	monkeypatch.setattr(DownloadService, "has_cached_series_zip", lambda self, link: False)
	monkeypatch.setattr(
		DownloadService, "reserve_author_quota",
		lambda self, user_id: reserved.append(user_id))

	application = FakeApplication()
	run(download_handler.download(
		FakeUpdate(), FakeContext(application=application), data=f"dsz;{LINK}"))

	assert reserved == []
	assert application.tasks == []
	assert replies == [download_handler.SERIES_BUSY]
	assert author.running == 0
	series.reset()


def test_series_zip_failure_edits_the_notice(monkeypatch) -> None:
	"""后台系列 zip 失败时，把「已开始」改成失败说明，并放开名额。"""
	get_series_zip_limiter().reset()

	async def fake_deliver(self, action, link, *, upload, user_id=None, quota_reserved=False):
		raise OSError("disk full")

	monkeypatch.setattr(DownloadService, "deliver", fake_deliver)
	monkeypatch.setattr(DownloadService, "has_cached_series_zip", lambda self, link: False)

	application = FakeApplication()
	update = FakeUpdate()

	async def scenario() -> None:
		await download_handler.download(
			update, FakeContext(application=application), data=f"dsz;{LINK}")
		await asyncio.gather(*application.tasks)

	run(scenario())
	assert update.callback_query.edits[-1] == "生成文件失败（磁盘或权限问题），请稍后重试。"
	assert get_series_zip_limiter().running == 0


def test_series_txt_stays_on_the_update(monkeypatch) -> None:
	"""系列 txt 仍然占着当前更新，不进后台名额。"""
	get_series_zip_limiter().reset()
	seen: list[str] = []

	async def fake_deliver(self, action, link, *, upload, user_id=None, quota_reserved=False):
		seen.append(action)
		return DownloadOutcome()

	monkeypatch.setattr(DownloadService, "deliver", fake_deliver)

	application = FakeApplication()
	run(download_handler.download(
		FakeUpdate(), FakeContext(application=application), data=f"dst;{LINK}"))

	assert seen == ["dst"]
	assert application.tasks == []
	assert get_series_zip_limiter().running == 0


if __name__ == "__main__":
	print("请使用 pytest 运行：python -m pytest test/test_download_callback.py -q")
