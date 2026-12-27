"""超时自动私密分享：待办存储、到期执行与用户操作取消。

下载后 `AUTO_PRIVATE_SHARE_MINUTES`（默认 30）内没有任何分享选择 → 到期自动按
「私密分享」发到频道：caption 署名匿名，而且**不加**「下载作者」次数。
用户点公开 / 私密 / 拒绝任一按钮，待办立刻取消。

运行（在项目根目录）:
	python -m pytest test/test_auto_share.py -q

说明：不依赖 pytest-asyncio，异步用例统一用 asyncio.run 驱动。
"""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta

import services.share_service as share_service_module
from handlers.callbacks import download as download_handler
from handlers.callbacks import share as share_handler
from handlers.telegram import SentDocument
from policy.author import AuthorPolicy
from services import (
	AutoShareService,
	DownloadArtifact,
	DownloadOutcome,
	DownloadService,
	ShareService,
)
from services.share_service import ShareResult
from storage.auto_share import AutoShareStore
from storage.download_quotas import DownloadQuotaStore
from storage.file_cache import FileCacheStore
from storage.members import MemberStore
from storage.share_records import ShareRecordStore
from utils.time import utc_now


NOVEL_LINK = "https://linpx.ink/pixiv/novel/1"


def run(coro):
	return asyncio.run(coro)


def iso_ago(minutes: float) -> str:
	"""`minutes` 分钟之前的时间戳（存储格式）。"""
	return (utc_now() - timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%S%z")


class FakeList:
	def get_name(self, author_id) -> str:
		return ""


class FakeLists:
	"""名单替身：默认 456 在兽人作者名单。"""

	def __init__(self, *, black=(), furry=("456",)) -> None:
		self.black, self.furry = set(black), set(furry)
		self.blacklist = self.furrylist = FakeList()

	def is_blacklisted(self, author_id) -> bool:
		return str(author_id) in self.black

	def is_furryauthor(self, author_id) -> bool:
		return str(author_id) in self.furry


def make_services(
		tmp_path,
		*,
		lists=None,
		tags=("Furry", "Gay"),
		timeout=1800.0,
):
	"""分享链路用到的真实服务（全部落 tmp_path，不碰 data/）。"""
	cache = FileCacheStore(
		path=tmp_path / "files_cache.json", default_ttl_days=1)
	cache.set(
		"novel:1:txt", "FILE_ID",
		file_name="a.txt", caption="标题\n作者：作者A",
		link=NOVEL_LINK, author_id="456", author_name="作者A",
		score=5.0, tags=tags)
	records = ShareRecordStore(
		path=tmp_path / "share_records.json", cooldown_days=1)
	quotas = DownloadQuotaStore(
		path=tmp_path / "download_quotas.json",
		daily_limit=1, share_bonus=1, max_limit=5)
	share = ShareService(
		cache=cache,
		records=records,
		quotas=quotas,
		members=MemberStore(path=tmp_path / "members.json"),
		channels=("channel",),
		group="",
		support_text="频道",
		mode="test",
		policy=AuthorPolicy(lists or FakeLists()),
	)
	store = AutoShareStore(
		path=tmp_path / "auto_shares.json", timeout_seconds=timeout)
	return share, quotas, records, store


def uploader(*, seen=None, message_id: int = 903):
	"""上传适配器：记录每次发送的产物，返回 message_id。"""

	async def upload(artifact, chat_id) -> int:
		if seen is not None:
			seen.append(artifact)
		return message_id

	return upload


# ----- 存储：登记 / 取消 / 取走 / 清理 -----


def test_schedule_writes_pending_with_timeout(tmp_path) -> None:
	path = tmp_path / "auto_shares.json"
	store = AutoShareStore(path=path, timeout_seconds=1800)

	row = store.schedule("novel", "1", "txt", user_id=42, user_name="Alice")

	assert row.cache_key == "novel:1:txt"
	assert 1790 <= row.delay_seconds <= 1800
	# 落盘：换个实例读得到（进程重启后还能恢复）
	rows = AutoShareStore(path=path, timeout_seconds=1800).pending()
	assert [(r.cache_key, r.user_id, r.user_name) for r in rows] == [
		("novel:1:txt", "42", "Alice")]


def test_cancel_removes_pending(tmp_path) -> None:
	store = AutoShareStore(path=tmp_path / "auto_shares.json", timeout_seconds=1800)
	store.schedule("novel", "1", "txt")

	assert store.cancel("novel", "1", "txt") is True
	assert store.pending() == []
	assert store.cancel("novel", "1", "txt") is False


def test_claim_returns_nothing_before_deadline(tmp_path) -> None:
	store = AutoShareStore(path=tmp_path / "auto_shares.json", timeout_seconds=1800)
	store.schedule("novel", "1", "txt")

	assert store.claim("novel:1:txt") is None
	assert [r.cache_key for r in store.pending()] == ["novel:1:txt"]


def test_claim_takes_due_entry_once(tmp_path) -> None:
	"""timeout=0 = 立即到点：取走即删，第二次拿不到（并发也只发一遍）。"""
	store = AutoShareStore(path=tmp_path / "auto_shares.json", timeout_seconds=0)
	store.schedule("novel", "1", "txt", user_id=42)

	first = store.claim("novel:1:txt")

	assert first is not None and first.kind == "novel"
	assert store.claim("novel:1:txt") is None
	assert store.pending() == []


def test_reschedule_refreshes_window(tmp_path) -> None:
	"""到期前用户又下载了一次：窗口刷新，旧任务到点取不到东西。"""
	store = AutoShareStore(path=tmp_path / "auto_shares.json", timeout_seconds=0)
	store.schedule("novel", "1", "txt")
	store.schedule("novel", "1", "txt", timeout_seconds=1800)

	assert store.claim("novel:1:txt") is None
	assert [r.cache_key for r in store.pending()] == ["novel:1:txt"]


def test_zip_and_author_are_not_scheduled(tmp_path) -> None:
	store = AutoShareStore(path=tmp_path / "auto_shares.json", timeout_seconds=1800)

	assert store.schedule("series", "1", "zip") == {}
	assert store.schedule("author", "1", "zip") == {}
	assert store.pending() == []


def test_stale_entry_is_pruned(tmp_path) -> None:
	"""到期后过了很久还没执行（进程停了几天）：读盘直接丢弃，不补发旧作品。"""
	path = tmp_path / "auto_shares.json"
	store = AutoShareStore(path=path, timeout_seconds=1800)
	store.schedule("novel", "1", "txt")
	raw = json.loads(path.read_text(encoding="utf-8"))
	raw["auto_shares"]["novel:1:txt"]["deadline"] = iso_ago(60 * 24 * 2)
	path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")

	assert AutoShareStore(path=path, timeout_seconds=1800).pending() == []


# ----- 用例：私密分享、不加下载作者次数 -----


def test_run_shares_privately_without_download_bonus(tmp_path) -> None:
	"""超时自动分享 = 私密分享：匿名署名、不增加「下载作者」次数。"""
	share, quotas, records, store = make_services(tmp_path)
	service = AutoShareService(store=store, share=share)
	store.schedule(
		"novel", "1", "txt", user_id=42, user_name="Alice", timeout_seconds=0)
	seen: list = []

	outcome = run(service.run("novel:1:txt", upload=uploader(seen=seen)))

	assert outcome.task is not None and outcome.result is not None
	assert outcome.result.status == "shared"
	assert outcome.result.messages == (
		dict(chat_id="channel", message_id=903),)
	assert "来自 匿名用户 的分享" in seen[0].caption
	assert "Alice" not in seen[0].caption
	# 私密分享：不加「下载作者」次数（配额保持基础额度）
	snapshot = quotas.status(42)
	assert snapshot.bonus == 0
	assert snapshot.limit == 1
	# 分享记录照写（冷却 / 下架都按它走）
	rows = records.by_author("456")
	assert [(row.chat_id, row.user_id) for row in rows] == [("channel", "42")]


def test_run_skips_when_user_already_chose(tmp_path) -> None:
	"""用户点了任一分享按钮（待办已取消）：到点什么都不发。"""
	share, _quotas, _records, store = make_services(tmp_path)
	service = AutoShareService(store=store, share=share)
	store.schedule("novel", "1", "txt", timeout_seconds=0)
	service.cancel("novel", "1", "txt")
	seen: list = []

	outcome = run(service.run("novel:1:txt", upload=uploader(seen=seen)))

	assert outcome.task is None and outcome.result is None
	assert seen == []


def test_run_skips_before_deadline(tmp_path) -> None:
	share, _quotas, _records, store = make_services(tmp_path)
	service = AutoShareService(store=store, share=share)
	store.schedule("novel", "1", "txt", timeout_seconds=1800)
	seen: list = []

	outcome = run(service.run("novel:1:txt", upload=uploader(seen=seen)))

	assert outcome.result is None
	assert seen == []
	assert [r.cache_key for r in store.pending()] == ["novel:1:txt"]


# ----- handler：登记任务、到期发送、归档与通知、重启恢复 -----


class FakeMessage:
	"""发出去的消息替身：用来断言它被交给延时删除。"""

	def __init__(self, payload: dict) -> None:
		self.payload = payload


class FakeBot:
	def __init__(self) -> None:
		self.messages: list[dict] = []
		self.sent: list[FakeMessage] = []
		self.fail = False

	async def send_message(self, **kwargs) -> FakeMessage:
		if self.fail:
			raise RuntimeError("Telegram 挂了")
		self.messages.append(kwargs)
		message = FakeMessage(kwargs)
		self.sent.append(message)
		return message


class FakeApplication:
	"""只记录要跑的后台任务（用例不执行它们）。"""

	def __init__(self) -> None:
		self.coros: list = []

	def create_task(self, coro) -> None:
		self.coros.append(coro)
		coro.close()


class FakeContext:
	def __init__(self) -> None:
		self.bot = FakeBot()
		self.application = FakeApplication()


class FakeUser:
	id = 42
	first_name = "Alice"
	last_name = None


class FakeQuery:
	message = None

	def __init__(self) -> None:
		self.from_user = FakeUser()

	async def edit_message_reply_markup(self, **kwargs) -> None:
		"""取消按钮 / 清空旧键盘。"""

	async def edit_message_text(self, text, **kwargs) -> None:
		"""正在获取文件的提示。"""


class FakeUpdate:
	def __init__(self) -> None:
		self.callback_query = FakeQuery()
		self.effective_user = FakeUser()


def patch_handler(
		monkeypatch, tmp_path, *, lists=None,
		tags=("Furry", "Gay"), timeout=1800.0):
	"""把 handler 里的服务、上传、回复都换成可观测替身。"""
	share_svc, quotas, records, store = make_services(
		tmp_path, lists=lists, tags=tags, timeout=timeout)
	monkeypatch.setattr(share_handler, "ShareService", lambda: share_svc)
	monkeypatch.setattr(
		share_handler, "AutoShareService",
		lambda share=None: AutoShareService(
			store=store, share=share or share_svc))
	monkeypatch.setattr(share_service_module, "TRANSIT_CHANNEL", "@transit")

	uploads: list[dict] = []

	async def fake_upload(update, context, **kwargs):
		uploads.append(kwargs)
		return SentDocument(file_id="FILE_ID", message_id=11)

	monkeypatch.setattr(share_handler, "upload_file", fake_upload)
	archives: list[dict] = []
	monkeypatch.setattr(
		share_handler, "schedule_archive_then_delete",
		lambda update, context, **kwargs: archives.append(kwargs))
	deletes: list[dict] = []
	monkeypatch.setattr(
		share_handler, "schedule_delete_cached",
		lambda context, **kwargs: deletes.append(kwargs))
	return share_svc, quotas, records, store, uploads, archives, deletes


def test_schedule_auto_share_registers_and_spawns_task(monkeypatch, tmp_path) -> None:
	*_rest, store, _u, _a, _d = patch_handler(monkeypatch, tmp_path)
	context = FakeContext()

	task = share_handler.schedule_auto_share(
		context,
		kind="novel", item_id="1", file_type="txt",
		user_id=42, user_name="Alice")

	assert task is not None and task.cache_key == "novel:1:txt"
	assert 1700 <= task.delay_seconds <= 1800
	assert [(r.cache_key, r.user_name) for r in store.pending()] == [
		("novel:1:txt", "Alice")]
	assert len(context.application.coros) == 1


def test_schedule_auto_share_skips_non_txt_and_missing_application(
		monkeypatch, tmp_path) -> None:
	*_rest, store, _u, _a, _d = patch_handler(monkeypatch, tmp_path)

	assert share_handler.schedule_auto_share(
		FakeContext(), kind="series", item_id="1", file_type="zip") is None
	# 没有 Application（没有能执行任务的循环）时不登记
	assert share_handler.schedule_auto_share(
		object(), kind="novel", item_id="1", file_type="txt") is None
	assert store.pending() == []


def test_auto_private_share_uploads_archives_and_notifies(
		monkeypatch, tmp_path) -> None:
	_share, quotas, _records, store, uploads, archives, _deletes = patch_handler(
		monkeypatch, tmp_path)
	deleted: list[tuple] = []
	monkeypatch.setattr(
		share_handler, "delete_later",
		lambda context, message, delay: deleted.append((message, delay)))
	store.schedule(
		"novel", "1", "txt", user_id=42, user_name="Alice", timeout_seconds=0)
	context = FakeContext()

	result = run(share_handler.auto_private_share(
		context, cache_key="novel:1:txt"))

	assert result is not None and result.status == "shared"
	assert [item["chat_id"] for item in uploads] == ["channel"]
	assert "来自 匿名用户 的分享" in uploads[0]["caption"]
	# 正式频道：与手动分享一致，先归档长期区再删本地
	assert [item["cache_key"] for item in archives] == ["novel:1:txt"]
	# 私密分享不加「下载作者」次数
	assert quotas.status(42).bonus == 0
	# 私聊告知下载者：超时自动私密分享
	notice = context.bot.messages[0]
	assert notice["chat_id"] == 42
	assert "自动私密分享至 channel" in notice["text"]
	# 提示发送后 5 分钟（300 秒）自动删除：延迟删除的就是发出去的那条
	assert deleted == [(context.bot.sent[0], 300)]


def test_auto_notice_failure_is_logged_only(monkeypatch, tmp_path) -> None:
	"""提示发不出去（拉黑 / 没启动过 Bot）：只记日志，不调度删除，分享结果照旧。"""
	_share, _quotas, _records, store, uploads, _archives, _deletes = patch_handler(
		monkeypatch, tmp_path)
	store.schedule("novel", "1", "txt", user_id=42, timeout_seconds=0)
	context = FakeContext()
	context.bot.fail = True
	deleted: list[tuple] = []
	monkeypatch.setattr(
		share_handler, "delete_later",
		lambda context, message, delay: deleted.append((message, delay)))

	result = run(share_handler.auto_private_share(
		context, cache_key="novel:1:txt"))

	assert result is not None and result.status == "shared"
	assert [item["chat_id"] for item in uploads] == ["channel"]
	assert deleted == []
	assert context.bot.messages == []


def test_auto_private_share_transit_keeps_local(monkeypatch, tmp_path) -> None:
	"""标签没命中 Furry：自动分享也走中转（不归档、不删本地），等管理员核验。"""
	_share, _quotas, _records, store, uploads, archives, deletes = patch_handler(
		monkeypatch, tmp_path, tags=("Original",))
	store.schedule("novel", "1", "txt", user_id=42, timeout_seconds=0)
	context = FakeContext()

	result = run(share_handler.auto_private_share(
		context, cache_key="novel:1:txt"))

	assert result is not None and result.transit is True
	assert [item["chat_id"] for item in uploads] == ["@transit"]
	assert archives == [] and deletes == []
	notice = context.bot.messages[0]["text"]
	assert "自动转入中转频道 @transit" in notice


def test_auto_private_share_forbidden_deletes_local(monkeypatch, tmp_path) -> None:
	"""到期时作者已被拉黑：不发频道，删本地（与手动分享一致）。"""
	_share, _quotas, _records, store, uploads, archives, deletes = patch_handler(
		monkeypatch, tmp_path, lists=FakeLists(black=("456",)))
	store.schedule("novel", "1", "txt", user_id=42, timeout_seconds=0)
	context = FakeContext()

	result = run(share_handler.auto_private_share(
		context, cache_key="novel:1:txt"))

	assert result is not None and result.status == "forbidden"
	assert uploads == [] and archives == []
	assert deletes == [{
		"kind": "novel", "item_id": "1", "file_type": "txt"}]
	assert context.bot.messages == []


def test_auto_private_share_does_nothing_after_user_choice(
		monkeypatch, tmp_path) -> None:
	*_rest, store, uploads, archives, _deletes = patch_handler(
		monkeypatch, tmp_path)
	store.schedule("novel", "1", "txt", timeout_seconds=0)
	share_handler.AutoShareService().cancel("novel", "1", "txt")

	assert run(share_handler.auto_private_share(
		FakeContext(), cache_key="novel:1:txt")) is None
	assert uploads == [] and archives == []


def test_share_and_reject_cancel_pending(monkeypatch, tmp_path) -> None:
	"""用户点了公开分享 / 拒绝分享：待办立刻取消，到点不会再发一遍。"""
	*_rest, store, uploads, _archives, _deletes = patch_handler(
		monkeypatch, tmp_path)

	async def fake_reply(update, context, text, **kwargs) -> None:
		"""回执不在这里断言，只看待办有没有被撤掉。"""

	monkeypatch.setattr(share_handler, "reply", fake_reply)

	store.schedule("novel", "1", "txt", timeout_seconds=1800)
	run(share_handler.share_public(
		FakeUpdate(), object(), data="snp;novel;1;txt"))
	assert store.pending() == []
	assert len(uploads) == 1

	store.schedule("novel", "1", "txt", timeout_seconds=1800)
	run(share_handler.share_reject(
		FakeUpdate(), object(), data="snn;novel;1;txt"))
	assert store.pending() == []


def test_reject_button_cancels_auto_share_after_router_clears_markup(
		monkeypatch, tmp_path) -> None:
	"""路由先清掉分享按钮；拒绝分享仍要取消自动私密分享，不能因重复清按钮报错。"""
	from telegram.error import BadRequest

	from handlers.callbacks.router import button_callback

	*_rest, store, _uploads, _archives, _deletes = patch_handler(
		monkeypatch, tmp_path)
	store.schedule("novel", "1", "txt", timeout_seconds=1800)

	class MarkupQuery(FakeQuery):
		def __init__(self) -> None:
			super().__init__()
			self.data = "snn;novel;1;txt"
			self.cleared = False

		async def answer(self, *args, **kwargs) -> None:
			return None

		async def edit_message_reply_markup(self, **kwargs) -> None:
			if self.cleared:
				raise BadRequest("Message is not modified")
			self.cleared = True

	update = FakeUpdate()
	update.callback_query = MarkupQuery()
	replies: list[str] = []

	async def fake_reply(update, context, text, **kwargs) -> None:
		replies.append(text)

	monkeypatch.setattr(
		"handlers.callbacks.router.reply", fake_reply)

	run(button_callback(update, FakeContext()))

	assert update.callback_query.cleared is True
	assert store.pending() == []
	assert replies == []


def test_download_callback_schedules_auto_share(monkeypatch, tmp_path) -> None:
	"""下载成功（txt）就登记自动私密分享，带上下载者 ID 与名字。"""
	*_rest, store, _uploads, _archives, _deletes = patch_handler(
		monkeypatch, tmp_path)
	artifact = DownloadArtifact(
		kind="novel",
		item_id="1",
		file_type="txt",
		target_link=NOVEL_LINK,
		caption="标题",
		cache_key="novel:1:txt",
		filename="a.txt",
	)

	async def fake_deliver(self, action, link, *, upload, user_id=None):
		return DownloadOutcome(artifact=artifact)

	async def fake_log(*args, **kwargs) -> None:
		"""测试频道留档是旁路，这里不关心。"""

	monkeypatch.setattr(download_handler, "log_to_test_channel", fake_log)
	monkeypatch.setattr(
		DownloadService, "supports_action", classmethod(lambda cls, action: True))
	monkeypatch.setattr(DownloadService, "deliver", fake_deliver)
	context = FakeContext()

	run(download_handler.download(FakeUpdate(), context, data=f"dn;{NOVEL_LINK}"))

	assert [(r.cache_key, r.user_id, r.user_name) for r in store.pending()] == [
		("novel:1:txt", "42", "Alice")]
	assert len(context.application.coros) == 1


def test_resume_auto_shares_respawns_pending(monkeypatch, tmp_path) -> None:
	"""进程重启后启动时把待办重新挂上（到点的 delay 为 0，立即执行）。"""
	*_rest, store, _uploads, _archives, _deletes = patch_handler(
		monkeypatch, tmp_path)
	store.schedule("novel", "1", "txt", timeout_seconds=0)
	store.schedule("series", "2", "txt", timeout_seconds=1800)
	application = FakeApplication()

	count = share_handler.resume_auto_shares(application)

	assert count == 2
	assert len(application.coros) == 2


def test_auto_shared_text_mentions_timeout_and_result() -> None:
	"""提示只说「超时 + 已自动私密分享到哪」：不再附带「不加下载作者次数」说明。"""
	text = share_handler.auto_shared_text(
		ShareResult("shared", channels=("channel",), group_failed=True))

	assert "没有选择分享方式" in text
	assert "自动私密分享至 channel" in text
	assert "群组发送失败" in text
	assert "下载作者" not in text


if __name__ == "__main__":
	print("请使用 pytest 运行：python -m pytest test/test_auto_share.py -q")