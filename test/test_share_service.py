"""ShareService：冷却、缓存、频道选择、上传与分享记录。

运行（在项目根目录）:
	python -m pytest test/test_share_service.py -q

说明：不依赖 pytest-asyncio，异步用例统一用 asyncio.run 驱动。
"""

from __future__ import annotations

import asyncio
import zipfile
from datetime import timedelta

import pytest

import services.share_service as share_service_module
import sources.tags as tags_module
from policy.author import AuthorPolicy
from services.share_service import ShareRequest, ShareService
from sources.tags import Vocabulary
from storage.download_quotas import DownloadQuotaStore
from storage.file_cache import FileCacheStore
from storage.members import MemberStore
from storage.share_records import ShareRecordStore
from utils.time import utc_now


def run(coro):
	return asyncio.run(coro)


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


def make_service(
		tmp_path,
		*,
		lists=None,
		channels=("channel",),
		group="",
		mode=None,
		support="频道",
		author_id="456",
		author_name="作者A",
		link="",
		# txt 的缓存一定有下载时算好的评分，分享链路按「必有值」处理
		score=5.0,
		caption="标题\n作者：A",
		tags=("Furry", "Gay"),
):
	cache = FileCacheStore(
		path=tmp_path / "files_cache.json", default_ttl_days=1)
	records = ShareRecordStore(
		path=tmp_path / "share_records.json", cooldown_days=1)
	quotas = DownloadQuotaStore(
		path=tmp_path / "download_quotas.json",
		daily_limit=2, share_bonus=1, max_limit=5)
	members = MemberStore(path=tmp_path / "members.json")
	service = ShareService(
		cache=cache,
		records=records,
		quotas=quotas,
		members=members,
		channels=channels,
		group=group,
		support_text=support,
		mode=mode,
		policy=AuthorPolicy(lists or FakeLists()),
	)
	cache.set(
		"novel:1:txt", "FILE_ID",
		file_name="a.txt", caption=caption,
		link=link,
		author_id=author_id, author_name=author_name,
		score=score,
		tags=tags,
	)
	return service, cache, records


def request(**kwargs) -> ShareRequest:
	data = {
		"kind": "novel",
		"item_id": "1",
		"file_type": "txt",
		"public": True,
		"user_id": 42,
		"user_name": "Alice",
	}
	data.update(kwargs)
	return ShareRequest(**data)


def uploader(*, message_id=903, seen=None):
	"""上传适配器：每个频道返回一个 message_id。"""

	async def upload(artifact, chat_id) -> int:
		if seen is not None:
			seen.append(artifact)
		return message_id

	return upload


def test_share_success(tmp_path) -> None:
	service, _cache, records = make_service(tmp_path)
	seen: list = []

	result = run(service.share(request(), upload=uploader(seen=seen)))

	assert result.status == "shared"
	assert result.channels == ("channel",)
	assert result.share_count == 1
	assert result.messages == (dict(chat_id="channel", message_id=903),)
	assert result.artifact is not None
	assert result.artifact.file_id == "FILE_ID"
	assert "来自 Alice 的分享" in result.artifact.caption
	assert "支持作者 频道" in result.artifact.caption
	assert len(seen) == 1

	# 记录落在作者名下，作者来自 file_id 缓存
	work = records.work("456", "novel", "1")
	assert work is not None
	assert work.share_count == 1
	assert records.by_author("456")[0].message_id == 903
	assert records.by_author("456")[0].user_name == "Alice"


def test_artifact_link_comes_from_cache(tmp_path) -> None:
	"""下载时写进缓存的 target_link 会带进分享产物，供「添加本文至书架」使用。"""
	service, _cache, _records = make_service(
		tmp_path, link="https://linpx.ink/pixiv/novel/1")
	seen: list = []

	result = run(service.share(request(), upload=uploader(seen=seen)))

	assert result.artifact is not None
	assert result.artifact.link == "https://linpx.ink/pixiv/novel/1"
	assert seen[0].link == "https://linpx.ink/pixiv/novel/1"


def test_series_artifact_link_comes_from_cache(tmp_path) -> None:
	service, cache, _records = make_service(tmp_path)
	# 带命中 Furry 的标签：走正式频道分支，断言不依赖环境里有没有配 TRANSIT_CHANNEL
	cache.set(
		FileCacheStore.make_key("series", "9", "txt"), "FILE_ID",
		author_id="456", author_name="作者A", score=5.0,
		tags=("Furry",),
		link="https://linpx.ink/pixiv/series/9")

	result = run(service.share(
		request(kind="series", item_id="9"), upload=uploader()))

	assert result.artifact is not None
	assert result.artifact.link == "https://linpx.ink/pixiv/series/9"


def test_share_writes_one_message_per_channel(tmp_path) -> None:
	service, _cache, records = make_service(
		tmp_path, channels=("reading", "novels"))

	result = run(service.share(request(), upload=uploader(message_id=1201)))

	assert result.status == "shared"
	assert result.channels == ("reading", "novels")
	# 一次用户分享，两条消息：share_count 只 +1
	assert result.share_count == 1
	assert len(result.messages) == 2

	work = records.work("456", "novel", "1")
	assert work.share_count == 1
	assert set(work.history.keys()) == {"reading", "novels"}


def test_share_private_caption_and_record(tmp_path) -> None:
	service, _cache, records = make_service(tmp_path)

	result = run(service.share(
		request(public=False), upload=uploader()))

	assert result.status == "shared"
	assert "来自 匿名用户 的分享" in result.artifact.caption
	work = records.work("456", "novel", "1")
	assert work.history["channel"][0].user_id == "42"


def test_channel_caption_shows_resolved_score(tmp_path) -> None:
	"""频道文案带下载时算好的推荐指数，且只出现一次。"""
	service, _cache, _records = make_service(tmp_path, mode="test", score=7.5)
	seen: list = []

	result = run(service.share(request(), upload=uploader(seen=seen)))

	assert result.status == "shared"
	assert "推荐指数：7.5" in seen[0].caption
	assert seen[0].caption.count("推荐指数") == 1


def test_channel_caption_prefers_request_score(tmp_path) -> None:
	"""请求里带评分时以请求为准：频道文案与分流用同一个值。"""
	service, _cache, _records = make_service(tmp_path, mode="test", score=3)
	seen: list = []

	run(service.share(request(score=8), upload=uploader(seen=seen)))

	assert "推荐指数：8" in seen[0].caption


def test_share_cooldown(tmp_path) -> None:
	service, _cache, _records = make_service(tmp_path)
	seen: list = []

	first = run(service.share(request(), upload=uploader(seen=seen)))
	second = run(service.share(request(), upload=uploader(seen=seen)))

	assert first.status == "shared"
	assert second.status == "cooldown"
	assert second.remaining_seconds > 0
	assert len(seen) == 1


def test_share_cache_missing(tmp_path) -> None:
	service, cache, records = make_service(tmp_path)
	cache.remove("novel:1:txt")
	seen: list = []

	result = run(service.share(request(), upload=uploader(seen=seen)))

	assert result.status == "cache_missing"
	assert seen == []
	assert records.by_author("456") == []


def test_share_no_channel(tmp_path) -> None:
	service, _cache, records = make_service(tmp_path, channels=())
	seen: list = []

	result = run(service.share(request(), upload=uploader(seen=seen)))

	assert result.status == "no_channel"
	assert seen == []
	assert records.by_author("456") == []

def test_share_requires_cached_author(tmp_path) -> None:
	"""分享只信缓存里的作者：拿不到作者就不发，不能绕过名单。"""
	service, _cache, records = make_service(
		tmp_path, author_id="", author_name="")
	seen: list = []

	result = run(service.share(request(), upload=uploader(seen=seen)))

	assert result.status == "forbidden"
	assert seen == []
	assert records.by_author("456") == []


def test_share_refused_after_author_blacklisted(tmp_path) -> None:
	"""下载后作者被拉黑：旧的分享按钮不能再发到频道。"""
	service, _cache, records = make_service(
		tmp_path, lists=FakeLists(black={"456"}))
	seen: list = []

	result = run(service.share(request(), upload=uploader(seen=seen)))

	assert result.status == "forbidden"
	assert result.author_status == "blacklisted"
	assert seen == []
	assert records.by_author("456") == []


def test_test_mode_uses_test_channel(monkeypatch, tmp_path) -> None:
	monkeypatch.setattr(share_service_module, "TEST_CHANNEL", "@test")
	service, _cache, _records = make_service(tmp_path, channels=None, mode="test")

	assert service.targets(9).channels == ("@test",)
	assert service.targets(None).channels == ("@test",)


def test_default_mode_follows_config(tmp_path) -> None:
	"""不显式给 mode 时按 config.SHARE_MODE 走：环境变量改了行为要能说清。"""
	service, _cache, _records = make_service(tmp_path, channels=None)

	assert service.mode == share_service_module.SHARE_MODE


def test_prod_mode_splits_by_score(monkeypatch, tmp_path) -> None:
	monkeypatch.setattr(share_service_module, "FURRY_READING", "@reading")
	monkeypatch.setattr(share_service_module, "FURRY_NOVELS", "@novels")
	monkeypatch.setattr(share_service_module, "SHARE_SCORE_THRESHOLD", 7)
	service, _cache, records = make_service(tmp_path, channels=None, mode="prod")

	assert service.targets(9).channels == ("@reading", "@novels")
	assert service.targets(6).channels == ("@novels",)
	# 还没评分 → 按低分处理，只发兽人小说
	assert service.targets(None).channels == ("@novels",)

	result = run(service.share(request(score=9), upload=uploader(message_id=7)))

	assert result.status == "shared"
	assert result.score == 9
	assert result.channels == ("@reading", "@novels")
	assert len(result.messages) == 2
	assert set(records.work("456", "novel", "1").history.keys()) == {
		"@reading", "@novels"}


def test_prod_share_also_sends_to_group(monkeypatch, tmp_path) -> None:
	"""高分正式分享同时发群组：文件进群、记录进群，但回执只显示频道。"""
	monkeypatch.setattr(share_service_module, "FURRY_READING", "@reading")
	monkeypatch.setattr(share_service_module, "FURRY_NOVELS", "@novels")
	monkeypatch.setattr(share_service_module, "SHARE_SCORE_THRESHOLD", 7)
	service, _cache, records = make_service(
		tmp_path, channels=None, mode="prod", group="@group")

	assert service.targets(9).send == ("@reading", "@novels", "@group")
	# 低分只发兽人小说频道，不带群组
	assert service.targets(6).send == ("@novels",)

	result = run(service.share(request(score=9), upload=uploader(message_id=7)))

	assert result.status == "shared"
	assert result.channels == ("@reading", "@novels")
	assert result.failed_channels == ()
	assert result.group_failed is False
	assert len(result.messages) == 3
	assert set(records.work("456", "novel", "1").history) == {
		"@reading", "@novels", "@group"}


def test_prod_low_score_share_skips_group(monkeypatch, tmp_path) -> None:
	"""常规模式低分 / 未评分只发兽人小说频道：不加群组、也不记群组。"""
	monkeypatch.setattr(share_service_module, "FURRY_READING", "@reading")
	monkeypatch.setattr(share_service_module, "FURRY_NOVELS", "@novels")
	monkeypatch.setattr(share_service_module, "SHARE_SCORE_THRESHOLD", 7)
	service, _cache, records = make_service(
		tmp_path, channels=None, mode="prod", group="@group")

	result = run(service.share(request(score=6), upload=uploader(message_id=7)))

	assert result.status == "shared"
	assert result.channels == ("@novels",)
	assert result.group_failed is False
	assert [message["chat_id"] for message in result.messages] == ["@novels"]
	assert set(records.work("456", "novel", "1").history) == {"@novels"}


def test_test_mode_uses_test_group(monkeypatch, tmp_path) -> None:
	monkeypatch.setattr(share_service_module, "TEST_CHANNEL", "@test")
	service, _cache, _records = make_service(
		tmp_path, channels=None, mode="test", group="@test_group")

	assert service.targets(9).send == ("@test", "@test_group")


def test_group_same_as_channel_is_sent_once(monkeypatch, tmp_path) -> None:
	monkeypatch.setattr(share_service_module, "TEST_CHANNEL", "@same")
	service, _cache, _records = make_service(
		tmp_path, channels=None, mode="test", group="@same")

	assert service.targets(9).send == ("@same",)


def test_group_failure_keeps_receipt_channels_only(tmp_path) -> None:
	"""群组失败不暴露群 id：回执只列频道，群组失败单独标记。"""
	# test 模式固定附带 TEST_GROUP，才会走到群组发送
	service, _cache, records = make_service(
		tmp_path, channels=("channel",), group="@group", mode="test")

	async def upload(artifact, chat_id):
		if chat_id == "@group":
			raise RuntimeError("群组不可达")
		return 7

	result = run(service.share(request(), upload=upload))

	assert result.status == "shared"
	assert result.channels == ("channel",)
	assert result.failed_channels == ()
	assert result.group_failed is True
	assert set(records.work("456", "novel", "1").history) == {"channel"}


def test_transit_does_not_send_to_group(monkeypatch, tmp_path) -> None:
	"""未核验作品只进中转频道，不进群。"""
	monkeypatch.setattr(share_service_module, "TRANSIT_CHANNEL", "@transit")
	service, _cache, _records = make_service(
		tmp_path, channels=("channel",), group="@group",
		tags=("Original", "R18"))
	chat_ids: list[str] = []

	async def upload(artifact, chat_id):
		chat_ids.append(chat_id)
		return 7

	result = run(service.share(request(), upload=upload))

	assert result.transit is True
	assert chat_ids == ["@transit"]
	assert result.channels == ("@transit",)


def test_share_falls_back_to_cached_score(monkeypatch, tmp_path) -> None:
	"""下载时把评分写进了缓存；分享 handler 不传 score 也能按它分流。"""
	monkeypatch.setattr(share_service_module, "FURRY_READING", "@reading")
	monkeypatch.setattr(share_service_module, "FURRY_NOVELS", "@novels")
	monkeypatch.setattr(share_service_module, "SHARE_SCORE_THRESHOLD", 7)
	service, _cache, records = make_service(
		tmp_path, channels=None, mode="prod", score=7.5)

	result = run(service.share(request(), upload=uploader(message_id=7)))

	assert result.status == "shared"
	assert result.score == 7.5
	assert result.channels == ("@reading", "@novels")
	assert len(result.messages) == 2
	assert set(records.work("456", "novel", "1").history.keys()) == {
		"@reading", "@novels"}


def test_request_score_overrides_cached_score(monkeypatch, tmp_path) -> None:
	"""调用方显式给的分数优先于缓存里的旧评分。"""
	monkeypatch.setattr(share_service_module, "FURRY_READING", "@reading")
	monkeypatch.setattr(share_service_module, "FURRY_NOVELS", "@novels")
	monkeypatch.setattr(share_service_module, "SHARE_SCORE_THRESHOLD", 7)
	service, _cache, _records = make_service(
		tmp_path, channels=None, mode="prod", score=9)

	result = run(service.share(request(score=6), upload=uploader(message_id=7)))

	assert result.status == "shared"
	assert result.score == 6
	assert result.channels == ("@novels",)
	assert len(result.messages) == 1


def test_share_inflight(tmp_path) -> None:
	service, _cache, _records = make_service(tmp_path)
	started = asyncio.Event()
	gate = asyncio.Event()
	uploads = []

	async def blocking_upload(artifact, chat_id):
		uploads.append(artifact)
		started.set()
		await gate.wait()
		return 1

	async def other_upload(artifact, chat_id):
		uploads.append(artifact)
		return 2

	async def scenario():
		task = asyncio.create_task(service.share(request(), upload=blocking_upload))
		await started.wait()
		second = await service.share(request(), upload=other_upload)
		gate.set()
		first = await task
		return first, second

	first, second = run(scenario())

	assert first.status == "shared"
	assert second.status == "inflight"
	assert len(uploads) == 1


def test_share_upload_failure_clears_inflight(tmp_path) -> None:
	service, _cache, records = make_service(tmp_path)

	async def failing_upload(artifact, chat_id):
		raise RuntimeError("boom")

	failed = run(service.share(request(), upload=failing_upload))
	assert failed.status == "failed"
	assert records.by_author("456") == []

	seen: list = []
	result = run(service.share(request(), upload=uploader(seen=seen)))

	assert result.status == "shared"
	assert len(seen) == 1
	assert records.work("456", "novel", "1").share_count == 1


def test_partial_failure_records_delivered_channels(tmp_path) -> None:
	"""一个频道失败：已发出的频道要记录并进入冷却，重试不能把它再发一遍。"""
	service, _cache, records = make_service(
		tmp_path, channels=("reading", "novels"))
	sent_to: list[str] = []

	async def flaky_upload(artifact, chat_id):
		if chat_id == "novels":
			raise RuntimeError("bot is not admin")
		sent_to.append(chat_id)
		return 77

	first = run(service.share(request(), upload=flaky_upload))
	retry = run(service.share(request(), upload=flaky_upload))

	assert first.status == "shared"
	assert first.channels == ("reading",)
	assert first.failed_channels == ("novels",)
	assert retry.status == "cooldown"
	assert sent_to == ["reading"]
	assert [m.message_id for m in records.by_author("456")] == [77]


def test_furry_tag_routes_to_official_channel(monkeypatch, tmp_path) -> None:
	"""标签命中 Furry：按评分走正式频道，caption 不带核验提示。"""
	monkeypatch.setattr(share_service_module, "TRANSIT_CHANNEL", "@transit")
	service, _cache, _records = make_service(
		tmp_path, tags=("Furry", "Bear"), score=7)
	seen: list = []

	result = run(service.share(request(), upload=uploader(seen=seen)))

	assert result.status == "shared"
	assert result.transit is False
	assert result.channels == ("channel",)
	assert share_service_module.TRANSIT_NOTICE not in seen[0].caption


def test_non_furry_tag_goes_to_transit(monkeypatch, tmp_path) -> None:
	"""标签没命中 Furry：不发言频道，转中转频道等人工核验。"""
	monkeypatch.setattr(share_service_module, "TRANSIT_CHANNEL", "@transit")
	service, _cache, records = make_service(
		tmp_path, channels=("channel",), tags=("Original", "R18"))
	seen: list = []

	result = run(service.share(request(), upload=uploader(seen=seen)))

	assert result.status == "shared"
	assert result.transit is True
	assert result.channels == ("@transit",)
	assert share_service_module.TRANSIT_NOTICE in seen[0].caption
	assert "来自 Alice 的分享" in seen[0].caption
	# 中转也要记录 message_id：下架时能一并清掉
	assert records.by_author("456")[0].message_id == 903


def test_species_only_tags_go_to_transit(monkeypatch, tmp_path) -> None:
	"""Human / NonHuman / DemiHuman 同属 species 组，但不是兽人，不能误判。"""
	monkeypatch.setattr(share_service_module, "TRANSIT_CHANNEL", "@transit")
	service, _cache, _records = make_service(
		tmp_path,
		channels=("channel",),
		tags=("Human", "NonHuman", "DemiHuman"),
	)
	seen: list = []

	result = run(service.share(request(), upload=uploader(seen=seen)))

	assert result.status == "shared"
	assert result.transit is True
	assert result.channels == ("@transit",)
	assert share_service_module.TRANSIT_NOTICE in seen[0].caption


def _dragon_vocab() -> Vocabulary:
	return Vocabulary(
		{
			"meta": {"schema": 2, "match": "casefold"},
			"Furry": {"group": "species", "order": 10, "aliases": ["兽人"]},
			"Dragon": {
				"group": "species",
				"order": 40,
				"parents": ["Furry"],
				"aliases": ["龙"],
			},
			"Wolf": {
				"group": "species",
				"order": 30,
				"parents": ["Furry"],
				"aliases": ["狼"],
			},
		}
	)


def test_repeated_race_substrings_route_to_official_channel(
	monkeypatch, tmp_path,
) -> None:
	"""火龙 / 灭尽龙 / 雷狼龙 不等于 #龙，但种族别名出现多次，按兽人小说发正式频道。"""
	monkeypatch.setattr(tags_module, "get_vocabulary", _dragon_vocab)
	monkeypatch.setattr(share_service_module, "TRANSIT_CHANNEL", "@transit")
	service, _cache, _records = make_service(
		tmp_path, tags=("雷狼龙", "火龙", "灭尽龙"), score=7)
	seen: list = []

	result = run(service.share(request(), upload=uploader(seen=seen)))

	assert result.status == "shared"
	assert result.transit is False
	assert result.channels == ("channel",)
	assert share_service_module.TRANSIT_NOTICE not in seen[0].caption


def test_single_race_substring_stays_in_transit(monkeypatch, tmp_path) -> None:
	"""只含一次种族别名：仍无法判断，转中转频道。"""
	monkeypatch.setattr(tags_module, "get_vocabulary", _dragon_vocab)
	monkeypatch.setattr(share_service_module, "TRANSIT_CHANNEL", "@transit")
	service, _cache, _records = make_service(
		tmp_path, channels=("channel",), tags=("火龙", "原创"))
	seen: list = []

	result = run(service.share(request(), upload=uploader(seen=seen)))

	assert result.status == "shared"
	assert result.transit is True
	assert result.channels == ("@transit",)
	assert share_service_module.TRANSIT_NOTICE in seen[0].caption


def _body_vocab() -> Vocabulary:
	return Vocabulary(
		{
			"meta": {"schema": 2, "match": "casefold"},
			"Furry": {"group": "species", "order": 10, "aliases": ["兽人"]},
			"Dragon": {
				"group": "species",
				"order": 40,
				"parents": ["Furry"],
				"aliases": ["龙"],
			},
			"Wolf": {
				"group": "species",
				"order": 30,
				"parents": ["Furry"],
				"aliases": ["狼"],
			},
		}
	)


def _share_local(tmp_path, text: str, *, name: str = "a.txt"):
	path = tmp_path / name
	path.write_text(text, encoding="utf-8")
	service, cache, _records = make_service(
		tmp_path, channels=("channel",), tags=("Original", "R18"))
	cache.set(
		"novel:1:txt", "FILE_ID",
		author_id="456", author_name="作者A", score=5.0,
		tags=("Original", "R18"),
		local_path=str(path),
	)
	return service


def test_body_identity_terms_route_to_official_channel(monkeypatch, tmp_path) -> None:
	"""标签判断不了，但正文里「兽人」次数够：发正式频道。"""
	monkeypatch.setattr(tags_module, "get_vocabulary", _body_vocab)
	monkeypatch.setattr(share_service_module, "TRANSIT_CHANNEL", "@transit")
	service = _share_local(tmp_path, "正文" + "兽人" * 5)
	seen: list = []

	result = run(service.share(request(), upload=uploader(seen=seen)))

	assert result.status == "shared"
	assert result.transit is False
	assert result.channels == ("channel",)
	assert share_service_module.TRANSIT_NOTICE not in seen[0].caption


def test_generic_animal_words_stay_in_transit(monkeypatch, tmp_path) -> None:
	"""龙重复很多次仍是普通动物词，不进正式频道。"""
	monkeypatch.setattr(tags_module, "get_vocabulary", _body_vocab)
	monkeypatch.setattr(share_service_module, "TRANSIT_CHANNEL", "@transit")
	service = _share_local(tmp_path, "龙" * 40)
	seen: list = []

	result = run(service.share(request(), upload=uploader(seen=seen)))

	assert result.transit is True
	assert result.channels == ("@transit",)
	assert share_service_module.TRANSIT_NOTICE in seen[0].caption


def test_body_scan_without_local_file_stays_in_transit(monkeypatch, tmp_path) -> None:
	"""本地文件已经没了：扫不了正文，继续人工审核。"""
	monkeypatch.setattr(tags_module, "get_vocabulary", _body_vocab)
	monkeypatch.setattr(share_service_module, "TRANSIT_CHANNEL", "@transit")
	service, cache, _records = make_service(
		tmp_path, channels=("channel",), tags=("Original",))
	cache.set(
		"novel:1:txt", "FILE_ID",
		author_id="456", author_name="作者A", score=5.0,
		tags=("Original",),
		local_path=str(tmp_path / "missing.txt"),
	)

	result = run(service.share(request(), upload=uploader()))

	assert result.transit is True
	assert result.channels == ("@transit",)


def test_zip_is_not_scanned(monkeypatch, tmp_path) -> None:
	"""zip 不参与分享，正文词频不统计压缩包里的 txt。"""
	monkeypatch.setattr(tags_module, "get_vocabulary", _body_vocab)
	monkeypatch.setattr(share_service_module, "TRANSIT_CHANNEL", "@transit")
	packed = tmp_path / "novel.zip"
	with zipfile.ZipFile(packed, "w") as archive:
		archive.writestr("1.txt", "兽人" * 8)
	service, cache, _records = make_service(
		tmp_path, channels=("channel",), tags=("Original",))
	cache.set(
		"novel:1:txt", "FILE_ID",
		author_id="456", author_name="作者A", score=5.0,
		tags=("Original",),
		local_path=str(packed),
	)

	result = run(service.share(request(), upload=uploader()))

	assert result.status == "shared"
	assert result.transit is True
	assert result.channels == ("@transit",)


def test_furry_subtag_still_routes_to_official_channel(monkeypatch, tmp_path) -> None:
	"""兽人子类规范输出一定带 #Furry：只缓存 Bear 也按兽人处理。"""
	vocab = Vocabulary(
		{
			"meta": {"schema": 2, "match": "casefold"},
			"Furry": {"group": "species", "order": 10},
			"Bear": {"group": "species", "order": 20, "parents": ["Furry"]},
		}
	)
	monkeypatch.setattr(tags_module, "get_vocabulary", lambda: vocab)
	monkeypatch.setattr(share_service_module, "TRANSIT_CHANNEL", "@transit")
	service, _cache, _records = make_service(
		tmp_path, tags=("Bear",), score=7)
	seen: list = []

	result = run(service.share(request(), upload=uploader(seen=seen)))

	assert result.status == "shared"
	assert result.transit is False
	assert result.channels == ("channel",)
	assert share_service_module.TRANSIT_NOTICE not in seen[0].caption


def test_transit_missing_returns_no_channel(monkeypatch, tmp_path) -> None:
	monkeypatch.setattr(share_service_module, "TRANSIT_CHANNEL", "")
	service, _cache, _records = make_service(tmp_path, tags=("Original",))
	seen: list = []

	result = run(service.share(request(), upload=uploader(seen=seen)))

	assert result.status == "no_channel"
	assert result.transit is True
	assert seen == []


def test_share_without_cached_tags_goes_to_transit(monkeypatch, tmp_path) -> None:
	"""缓存里没有 tags：按「未确认」发中转频道。"""
	monkeypatch.setattr(share_service_module, "TRANSIT_CHANNEL", "@transit")
	service, _cache, _records = make_service(tmp_path, tags=None)
	seen: list = []

	result = run(service.share(request(), upload=uploader(seen=seen)))

	assert result.status == "shared"
	assert result.transit is True
	assert result.channels == ("@transit",)
	assert len(seen) == 1


def test_public_share_grants_author_download_bonus(tmp_path) -> None:
	"""公开分享成功：该 TG 用户当天下载作者额度 +1（每天基础 2 次、上限 5 次）。"""
	service, _cache, _records = make_service(tmp_path)

	result = run(service.share(
		request(public=True), upload=uploader()))

	assert result.status == "shared"
	status = service.quotas.status(42)
	assert status.used == 0
	assert status.bonus == 1
	assert status.limit == 3
	assert status.remaining == 3


def test_private_share_does_not_grant_bonus(tmp_path) -> None:
	"""私密分享不增加下载作者次数。"""
	service, _cache, _records = make_service(tmp_path)

	result = run(service.share(
		request(public=False), upload=uploader()))

	assert result.status == "shared"
	status = service.quotas.status(42)
	assert status.bonus == 0
	assert status.limit == 2


def test_failed_share_does_not_grant_bonus(tmp_path) -> None:
	service, _cache, _records = make_service(tmp_path)

	async def failing_upload(artifact, chat_id):
		raise RuntimeError("boom")

	result = run(service.share(
		request(public=True), upload=failing_upload))

	assert result.status == "failed"
	assert service.quotas.status(42).bonus == 0


def test_public_share_bonus_caps_at_max_limit(tmp_path) -> None:
	"""公开分享奖励最多把当天上限从 2 提到 5；继续分享不再增加。"""
	service, cache, _records = make_service(tmp_path)
	for index in range(2, 6):
		cache.set(
			FileCacheStore.make_key("novel", str(index), "txt"), "FILE_ID",
			file_name="a.txt", caption="标题", author_id="456",
			author_name="作者A", score=5.0, tags=("Furry",))
		result = run(service.share(
			request(item_id=str(index), public=True), upload=uploader()))
		assert result.status == "shared"

	status = service.quotas.status(42)
	assert status.bonus == 3
	assert status.limit == 5


def test_member_public_share_bonus_uses_member_limit(tmp_path) -> None:
	"""会员公开分享：上限按会员规则算（本测试配额 2 + 会员加成 5 + 分享 1 = 8）。"""
	service, _cache, _records = make_service(tmp_path)
	service.members.set_expires_at(
		42, utc_now() + timedelta(days=30), plan_months=3)

	result = run(service.share(
		request(public=True), upload=uploader()))

	assert result.status == "shared"
	status = service.quotas.status(42, is_member=True)
	assert status.bonus == 1
	assert status.limit == 8
	# 同一份当天记录按非会员看：2 + 分享 1 = 3
	assert service.quotas.status(42).limit == 3


def test_approve_transit_updates_file_id_and_records(tmp_path) -> None:
	"""approve_transit：补写 file_id、写正式记录、摘掉中转记录。"""
	service, cache, records = make_service(tmp_path, channels=("@novels",))
	local = tmp_path / "novel.txt"
	local.write_text("正文", encoding="utf-8")
	cache.set(
		"novel:1:txt", "",
		file_name="a.txt", caption="标题", link="https://www.pixiv.net/novel/show.php?id=1",
		author_id="456", author_name="作者A", score=5.0, tags=("Original",),
		local_path=str(local),
	)
	records.record(
		author_id="456", author_name="作者A", kind="novel", item_id="1",
		messages=[("@transit", 900)], title="标题",
	)

	async def fake_upload(artifact, chat_id: str) -> tuple[int, str]:
		return 1001, "NEW_FILE_ID"

	result = run(service.approve_transit(
		"https://www.pixiv.net/novel/show.php?id=1",
		raw_caption=f"{share_service_module.TRANSIT_NOTICE}\n\n标题",
		transit_chat_id="@transit",
		transit_message_id=900,
		upload=fake_upload,
	))

	assert result.status == "approved"
	assert result.artifact is not None
	assert result.artifact.file_id == "NEW_FILE_ID"
	assert result.artifact.caption == "标题"
	assert cache.get_valid("novel:1:txt").file_id == "NEW_FILE_ID"
	assert [(r.chat_id, r.message_id) for r in records.by_author("456")] == [("@novels", 1001)]


def test_reject_transit_and_discard_local(tmp_path) -> None:
	"""reject_transit + discard_local：摘掉中转记录并清理本地文件与缓存路径。"""
	service, cache, records = make_service(tmp_path)
	local = tmp_path / "novel.txt"
	local.write_text("正文", encoding="utf-8")
	cache.set(
		"novel:1:txt", "FILE_ID",
		file_name="a.txt", caption="标题", link="https://www.pixiv.net/novel/show.php?id=1",
		author_id="456", author_name="作者A", score=5.0, tags=("Original",),
		local_path=str(local),
	)
	records.record(
		author_id="456", author_name="作者A", kind="novel", item_id="1",
		messages=[("@transit", 900)], title="标题",
	)

	rejected = service.reject_transit(
		"https://www.pixiv.net/novel/show.php?id=1",
		transit_chat_id="@transit",
		transit_message_id=900,
	)
	assert rejected.cache_key == "novel:1:txt"
	assert rejected.local_path == str(local)
	assert records.by_author("456") == []

	run(service.discard_local(rejected.cache_key, rejected.local_path))
	assert not local.exists()
	assert cache.get_valid("novel:1:txt").local_path == ""
