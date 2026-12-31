"""DownloadService：链接检查、作者权限、缓存/抓取/保存/上传编排。

运行（在项目根目录）:
	python -m pytest test/test_download_service.py -q

说明：不依赖 pytest-asyncio，异步用例统一用 asyncio.run 驱动。
"""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest

from services import (
	DownloadArtifact,
	DownloadForbiddenError,
	DownloadQuotaExceededError,
	DownloadService,
	FormatChoice,
	DownloadInvalidLinkError,
	DownloadUnsupportedActionError,
	DownloadUnsupportedLinkError,
	get_author_pack_limiter,
	get_series_zip_limiter,
)
from storage.download_quotas import DownloadQuotaStore
from storage.file_cache import FileCacheStore
from storage.members import MemberStore
from sources.base import Author, Novel, Series
from utils.time import utc_now


NOVEL_LINK = "https://linpx.ink/pixiv/novel/18012577"
SERIES_LINK = "https://linpx.ink/pixiv/series/16181401"
AUTHOR_LINK = "https://linpx.ink/pixiv/user/42"


def run(coro):
	return asyncio.run(coro)


class FakeItem:
	def __init__(
		self,
		*,
		title: str = "标题",
		author_id: str = "42",
		author_name: str = "作者",
		author_url: str = AUTHOR_LINK,
		series_id: str = "",
		url: str = NOVEL_LINK,
	) -> None:
		self.title = title
		self.author_id = author_id
		self.author_name = author_name
		self.author_url = author_url
		self.series_id = series_id
		self.url = url

	def __str__(self) -> str:
		return f"{self.title}\n作者：{self.author_name}"


def make_novel(**kwargs) -> Novel:
	"""真实 Novel：评分只认来源模型，测试替身不参与。"""
	fields = dict(
		novel_id="18012577",
		novel_url=NOVEL_LINK,
		novel_title="标题",
		series_id=None,
		series_url=None,
		series_title=None,
		author_id="42",
		author_url=AUTHOR_LINK,
		author_name="作者",
		caption="",
		content="正文",
		tags=[],
		like_count=0,
		read_count=0,
		comment_count=0,
		create_date="",
	)
	fields.update(kwargs)
	return Novel(**fields)


def make_series(**kwargs) -> Series:
	fields = dict(
		novel_id="",
		novel_url=SERIES_LINK,
		novel_title="系列",
		series_id="16181401",
		series_url=SERIES_LINK,
		series_title="系列",
		author_id="42",
		author_url=AUTHOR_LINK,
		author_name="作者",
		like_count=0,
		read_count=0,
	)
	fields.update(kwargs)
	return Series(**fields)


def make_author(**kwargs) -> Author:
	fields = dict(
		novel_id="",
		novel_url="",
		novel_title="",
		series_id=None,
		series_url=None,
		series_title=None,
		author_id="42",
		author_url=AUTHOR_LINK,
		author_name="作者",
	)
	fields.update(kwargs)
	return Author(**fields)


class FakeSource:
	def __init__(self, kind: str = "novel") -> None:
		self.kind = kind

	def is_novel_link(self, link: str) -> bool:
		return self.kind == "novel"

	def is_series_link(self, link: str) -> bool:
		return self.kind == "series"

	def is_author_link(self, link: str) -> bool:
		return self.kind == "author"

	def can_handle(self, link: str) -> bool:
		return True


class FakeList:
	def __init__(self, names: dict[str, str] | None = None) -> None:
		self.names = names or {}

	def get_name(self, author_id: str) -> str:
		return self.names.get(str(author_id), "")


class FakeListManager:
	def __init__(self, *, black=(), furry=()) -> None:
		self.black = {str(x) for x in black}
		self.furry = {str(x) for x in furry}
		self.blacklist = FakeList({x: f"黑名单{x}" for x in self.black})
		self.furrylist = FakeList({x: f"兽人{x}" for x in self.furry})

	def is_blacklisted(self, author_id: str) -> bool:
		return str(author_id) in self.black

	def is_furryauthor(self, author_id: str) -> bool:
		return str(author_id) in self.furry


def make_service(
	tmp_path,
	*,
	kind: str = "novel",
	item: FakeItem | None = None,
	save_ext: str = "txt",
	list_manager=None,
	resolve=None,
	save_calls: list | None = None,
	fetch_calls: list | None = None,
	source: bool = True,
	quotas: DownloadQuotaStore | None = None,
	members: MemberStore | None = None,
):
	cache = FileCacheStore(
		path=tmp_path / "files_cache.json", default_ttl_days=1)
	if quotas is None:
		quotas = DownloadQuotaStore(
			path=tmp_path / "download_quotas.json",
			daily_limit=2, share_bonus=1, max_limit=5)
	if members is None:
		members = MemberStore(path=tmp_path / "members.json")
	if item is None:
		item = FakeItem(series_id="7" if kind == "novel" else "")
		if kind == "series":
			item.url = SERIES_LINK
		elif kind == "author":
			item.url = AUTHOR_LINK

	async def fake_fetch(link: str) -> FakeItem:
		if fetch_calls is not None:
			fetch_calls.append(link)
		return item

	async def fake_save(link: str, ext: str):
		if save_calls is not None:
			save_calls.append((link, ext))
		suffix = save_ext if ext in ("", "auto") else ext
		path = tmp_path / f"out.{suffix}"
		path.write_text("data", encoding="utf-8")
		return path

	async def fake_resolve(link: str, target_kind: str) -> str:
		if resolve is not None:
			return resolve(link, target_kind)
		return link

	service = DownloadService(
		cache=cache,
		fetch_fn=fake_fetch,
		save_fn=fake_save,
		resolve_link_fn=fake_resolve,
		resolve_source_fn=(lambda link: FakeSource(kind)) if source else (lambda link: None),
		list_manager=list_manager or FakeListManager(furry={"42"}),
		quotas=quotas,
		members=members,
	)
	return service, cache


def test_inspect_text_and_kind(tmp_path) -> None:
	service, _ = make_service(tmp_path, kind="novel")
	offer = run(service.inspect_text(f"请下载 {NOVEL_LINK} 谢谢"))

	assert offer.kind == "novel"
	assert offer.link == NOVEL_LINK
	assert offer.author_id == "42"
	assert offer.author_name == "作者"
	assert offer.has_series is True
	assert "标题" in offer.description


def test_inspect_text_requires_single_url(tmp_path) -> None:
	service, _ = make_service(tmp_path)
	with pytest.raises(DownloadInvalidLinkError):
		run(service.inspect_text("没有链接"))
	with pytest.raises(DownloadInvalidLinkError):
		run(service.inspect_text(f"{NOVEL_LINK} {SERIES_LINK}"))


def test_inspect_series_and_author_kinds(tmp_path) -> None:
	series_service, _ = make_service(tmp_path, kind="series")
	assert run(series_service.inspect_link(SERIES_LINK)).kind == "series"

	author_service, _ = make_service(tmp_path, kind="author")
	assert run(author_service.inspect_link(AUTHOR_LINK)).kind == "author"


def test_chapter_download_resolves_series_to_first_novel(tmp_path) -> None:
	"""dn 带系列链接时由 sources.resolve_link 落到首章，键盘不需要传 ID。"""
	fetched: list[str] = []

	def resolve(link: str, kind: str) -> str:
		return NOVEL_LINK if kind == "novel" and link == SERIES_LINK else link

	service, _ = make_service(tmp_path, resolve=resolve, fetch_calls=fetched)
	artifact = run(service.prepare("dn", SERIES_LINK))

	assert fetched == [NOVEL_LINK]
	assert artifact.target_link == NOVEL_LINK
	assert artifact.item_id == "18012577"


def test_unsupported_source_raises(tmp_path) -> None:
	service, _ = make_service(tmp_path, source=False)
	with pytest.raises(DownloadUnsupportedLinkError):
		run(service.inspect_link(NOVEL_LINK))


def test_check_access_blacklisted(tmp_path) -> None:
	service, _ = make_service(
		tmp_path, list_manager=FakeListManager(black={"42"}))
	offer = run(service.inspect_text(NOVEL_LINK))
	access = service.check_access(offer)

	assert access.status == "blacklisted"
	assert access.author_id == "42"
	assert access.author_name == "作者"


def test_member_author_link_skips_furry_list(tmp_path) -> None:
	"""会员发作者链接时不要求兽人作者名单；非会员和单篇链接仍然要求。"""
	service, _ = make_service(
		tmp_path, kind="author", list_manager=FakeListManager())
	service.members.set_expires_at(
		123, utc_now() + timedelta(days=30), plan_months=1)
	offer = run(service.inspect_link(AUTHOR_LINK))

	assert service.check_access(offer, user_id=123).status == "allowed"
	assert service.check_access(offer).status == "needs_apply"
	assert service.check_access(offer, user_id=999).status == "needs_apply"

	novel, _ = make_service(
		tmp_path, kind="novel", list_manager=FakeListManager(),
		members=service.members)
	novel_offer = run(novel.inspect_link(NOVEL_LINK))
	assert novel.check_access(novel_offer, user_id=123).status == "needs_apply"


def test_member_author_link_still_rejects_blacklist(tmp_path) -> None:
	service, _ = make_service(
		tmp_path, kind="author", list_manager=FakeListManager(black={"42"}))
	service.members.set_expires_at(
		123, utc_now() + timedelta(days=30), plan_months=1)
	offer = run(service.inspect_link(AUTHOR_LINK))

	assert service.check_access(offer, user_id=123).status == "blacklisted"


def test_check_access_furry_and_needs_apply(tmp_path) -> None:
	service, _ = make_service(
		tmp_path, list_manager=FakeListManager(furry={"42"}))
	offer = run(service.inspect_text(NOVEL_LINK))
	assert service.check_access(offer).status == "allowed"

	other, _ = make_service(tmp_path, list_manager=FakeListManager())
	assert other.check_access(offer).status == "needs_apply"


def test_prepare_uses_cache_without_fetch(tmp_path) -> None:
	service, cache = make_service(tmp_path)
	cache.set(
		"novel:18012577:txt", "FILE_ID",
		file_name="cached.txt", caption="缓存说明", author_id="42", score=8)
	fetch_calls: list[str] = []
	save_calls: list[tuple[str, str]] = []
	service, _ = make_service(
		tmp_path, fetch_calls=fetch_calls, save_calls=save_calls)

	artifact = run(service.prepare("dn", NOVEL_LINK))

	assert isinstance(artifact, DownloadArtifact)
	assert artifact.file_id == "FILE_ID"
	assert artifact.filename == "cached.txt"
	assert artifact.caption == "缓存说明"
	assert artifact.path is None
	assert artifact.from_cache is True
	assert artifact.cache_key == "novel:18012577:txt"
	assert artifact.score == 8
	assert fetch_calls == []
	assert save_calls == []


def test_prepare_cache_miss_returns_cleanup_file(tmp_path) -> None:
	service, _ = make_service(tmp_path)
	artifact = run(service.prepare("dn", NOVEL_LINK))

	assert isinstance(artifact, DownloadArtifact)
	assert artifact.file_id is None
	assert artifact.path is not None and artifact.path.exists()
	assert artifact.filename == artifact.path.name
	assert artifact.file_type == "txt"
	assert artifact.cache_key == "novel:18012577:txt"
	assert artifact.cleanup is True
	assert artifact.caption.startswith("标题")


def test_prepare_series_auto_both_formats_needs_choice(tmp_path) -> None:
	service, cache = make_service(tmp_path, kind="series")
	cache.set("series:16181401:txt", "TXT_ID")
	cache.set("series:16181401:zip", "ZIP_ID")

	result = run(service.prepare("ds", SERIES_LINK))

	assert isinstance(result, FormatChoice)
	assert result.link == SERIES_LINK


def test_prepare_series_auto_single_format_reuses_cache(tmp_path) -> None:
	service, cache = make_service(tmp_path, kind="series")
	cache.set(
		"series:16181401:zip", "ZIP_ID",
		file_name="s.zip", author_id="42", author_name="作者")

	result = run(service.prepare("ds", SERIES_LINK))

	assert isinstance(result, DownloadArtifact)
	assert result.file_type == "zip"
	assert result.file_id == "ZIP_ID"
	assert result.from_cache is True


def test_prepare_auto_infers_file_type(tmp_path) -> None:
	service, _ = make_service(tmp_path, kind="series", save_ext="zip")

	artifact = run(service.prepare("ds", SERIES_LINK))

	assert isinstance(artifact, DownloadArtifact)
	assert artifact.file_type == "zip"
	assert artifact.cache_key == "series:16181401:zip"
	assert artifact.path is not None and artifact.path.suffix == ".zip"


def test_prepare_resolves_novel_to_series(tmp_path) -> None:
	def resolve(link: str, kind: str) -> str:
		return SERIES_LINK if kind == "series" else link

	service, _ = make_service(tmp_path, resolve=resolve)
	artifact = run(service.prepare("dst", NOVEL_LINK))

	assert isinstance(artifact, DownloadArtifact)
	assert artifact.target_link == SERIES_LINK
	assert artifact.item_id == "16181401"
	assert artifact.cache_key == "series:16181401:txt"


def test_prepare_invalid_target_id(tmp_path) -> None:
	service, _ = make_service(
		tmp_path, resolve=lambda link, kind: "https://linpx.ink/no-id")
	with pytest.raises(DownloadInvalidLinkError):
		run(service.prepare("dn", NOVEL_LINK))


def test_prepare_empty_link(tmp_path) -> None:
	service, _ = make_service(tmp_path)
	with pytest.raises(DownloadInvalidLinkError):
		run(service.prepare("dn", ""))


def test_unsupported_action_raises(tmp_path) -> None:
	service, _ = make_service(tmp_path)
	assert service.supports_action("dn") is True
	assert service.supports_action("xx") is False
	with pytest.raises(DownloadUnsupportedActionError):
		run(service.prepare("xx", NOVEL_LINK))


def patch_cleanup(monkeypatch, service) -> list:
	"""把延迟删除换成只记录调用：用例只验证「有没有调度」，不等真实 TTL。"""
	scheduled: list = []

	def fake_schedule(path, cache_key, delay_seconds) -> None:
		scheduled.append((path, cache_key, delay_seconds))

	monkeypatch.setattr(service, "_schedule_discard", fake_schedule)
	return scheduled


def test_deliver_uploads_then_caches_and_schedules_cleanup(
		monkeypatch, tmp_path) -> None:
	"""上传成功后写缓存；本地文件留到分享 / TTL，删除只做延迟调度。"""
	service, cache = make_service(tmp_path)
	seen: list[DownloadArtifact] = []
	scheduled = patch_cleanup(monkeypatch, service)

	async def upload(artifact: DownloadArtifact) -> str:
		seen.append(artifact)
		return "NEW_FILE_ID"

	async def scenario():
		outcome = await service.deliver("dn", NOVEL_LINK, upload=upload)
		return outcome, cache.get_valid("novel:18012577:txt")

	outcome, cached = run(scenario())

	assert outcome.artifact is not None
	assert outcome.format_choice_link is None
	assert len(seen) == 1
	assert seen[0].path is not None
	assert seen[0].path.exists()  # 延迟删除：上传后本地仍供分享兜底
	assert [path for path, _key, _delay in scheduled] == [seen[0].path]
	assert seen[0].cache_key == "novel:18012577:txt"
	assert cached.file_id == "NEW_FILE_ID"
	assert cached.author_id == "42"
	assert cached.local_path == str(seen[0].path)


def test_deliver_caches_score_from_work_stats(tmp_path) -> None:
	"""下载时算好评分写进缓存，分享分流不再重复请求源站。"""
	service, cache = make_service(
		tmp_path, item=make_novel(read_count=4000, like_count=180))

	async def upload(artifact: DownloadArtifact) -> str:
		return "NEW_FILE_ID"

	outcome = run(service.deliver("dn", NOVEL_LINK, upload=upload))

	assert outcome.artifact is not None
	assert outcome.artifact.score == 7.0
	cached = cache.get_valid("novel:18012577:txt")
	assert cached.score == 7.0


def test_author_download_has_no_score(tmp_path) -> None:
	"""作者整包没有阅读 / 收藏统计，评分留空，分享时按未评分分流。"""
	service, cache = make_service(
		tmp_path, kind="author", item=make_author())

	async def upload(artifact: DownloadArtifact) -> str:
		return "ZIP_FILE_ID"

	outcome = run(service.deliver("dan", AUTHOR_LINK, upload=upload))

	assert outcome.artifact is not None
	assert outcome.artifact.score is None
	cached = cache.get_valid("author:42:zip")
	assert cached.score is None


def test_zip_download_has_no_score(tmp_path) -> None:
	"""zip 不挂分享按钮，系列即使有统计也不写评分。"""
	service, cache = make_service(
		tmp_path, kind="series", item=make_series(read_count=4000, like_count=180))

	async def upload(artifact: DownloadArtifact) -> str:
		return "ZIP_FILE_ID"

	outcome = run(service.deliver("dsz", SERIES_LINK, upload=upload))

	assert outcome.artifact is not None
	assert outcome.artifact.file_type == "zip"
	assert outcome.artifact.score is None
	cached = cache.get_valid("series:16181401:zip")
	assert cached.score is None


def test_download_writes_canonical_tags_to_cache(tmp_path) -> None:
	"""下载时把规范标签写进 file_id 缓存：分享按它判断是否兽人小说。"""
	service, cache = make_service(tmp_path, item=make_novel(tags=["兽人"]))

	async def upload(artifact: DownloadArtifact) -> str:
		return "FILE_ID"

	outcome = run(service.deliver("dn", NOVEL_LINK, upload=upload))

	assert outcome.artifact is not None
	assert "Furry" in outcome.artifact.tags
	cached = cache.get_valid("novel:18012577:txt")
	assert "Furry" in cached.tags


def test_auto_series_txt_gets_score(tmp_path) -> None:
	"""自动选择最终落到 txt 时才需要评分。"""
	service, cache = make_service(
		tmp_path,
		kind="series",
		item=make_series(read_count=4000, like_count=180),
		save_ext="txt",
	)

	async def upload(artifact: DownloadArtifact) -> str:
		return "TXT_FILE_ID"

	outcome = run(service.deliver("ds", SERIES_LINK, upload=upload))

	assert outcome.artifact is not None
	assert outcome.artifact.file_type == "txt"
	assert outcome.artifact.score == 7.0
	cached = cache.get_valid("series:16181401:txt")
	assert cached.score == 7.0


def test_deliver_schedules_cleanup_when_upload_fails(monkeypatch, tmp_path) -> None:
	"""上传抛错也要调度清理（异常原样抛给 handler，本地不长期堆积）。"""
	service, _ = make_service(tmp_path)
	seen: list[DownloadArtifact] = []
	scheduled = patch_cleanup(monkeypatch, service)

	async def upload(artifact: DownloadArtifact) -> None:
		seen.append(artifact)
		raise RuntimeError("boom")

	with pytest.raises(RuntimeError):
		run(service.deliver("dn", NOVEL_LINK, upload=upload))

	assert len(seen) == 1
	assert seen[0].path is not None
	assert [path for path, _key, _delay in scheduled] == [seen[0].path]


def test_same_link_prepare_is_serialized(tmp_path) -> None:
	"""同一链接并发 prepare 串行：后到的请求等前一个完成，再复用它的结果。"""
	cache = FileCacheStore(path=tmp_path / "files_cache.json", default_ttl_days=1)
	active = 0
	peak = 0
	saves: list[str] = []

	async def fake_fetch(link: str) -> FakeItem:
		return FakeItem()

	async def fake_save(link: str, ext: str):
		nonlocal active, peak
		active += 1
		peak = max(peak, active)
		try:
			await asyncio.sleep(0.01)
			saves.append(ext)
			path = tmp_path / f"out.{ext or 'txt'}"
			path.write_text("data", encoding="utf-8")
			return path
		finally:
			active -= 1

	async def fake_resolve(link: str, kind: str) -> str:
		return link

	service = DownloadService(
		cache=cache,
		fetch_fn=fake_fetch,
		save_fn=fake_save,
		resolve_link_fn=fake_resolve,
		resolve_source_fn=lambda link: FakeSource("series"),
		list_manager=FakeListManager(furry={"42"}),
	)

	async def main():
		return await asyncio.gather(
			service.prepare("dst", SERIES_LINK),
			service.prepare("dst", SERIES_LINK),
		)

	results = run(main())

	assert len(results) == 2
	assert peak == 1  # 同一时刻只有一路在保存
	assert len(saves) == 2  # 串行执行：第二次仍会抓取（prepare 不写 file_id 缓存）


def test_different_links_are_not_serialized(tmp_path) -> None:
	"""锁按链接生效：不同作品仍可并发，不能被一把全局锁串成一队。"""
	other_link = "https://linpx.ink/pixiv/series/16181402"

	async def fake_fetch(link: str) -> FakeItem:
		return FakeItem()

	async def fake_resolve(link: str, kind: str) -> str:
		return link

	async def main():
		both_started = asyncio.Event()
		entered = 0

		async def fake_save(link: str, ext: str):
			nonlocal entered
			entered += 1
			if entered == 2:
				both_started.set()
			# 若被串行化，第一路会在这里超时
			await asyncio.wait_for(both_started.wait(), timeout=1)
			item_id = link.rsplit("/", 1)[-1]
			path = tmp_path / f"out-{item_id}.{ext or 'txt'}"
			path.write_text("data", encoding="utf-8")
			return path

		service = DownloadService(
			cache=FileCacheStore(
				path=tmp_path / "files_cache.json", default_ttl_days=1),
			fetch_fn=fake_fetch,
			save_fn=fake_save,
			resolve_link_fn=fake_resolve,
			resolve_source_fn=lambda link: FakeSource("series"),
			list_manager=FakeListManager(furry={"42"}),
		)
		return await asyncio.gather(
			service.prepare("dst", SERIES_LINK),
			service.prepare("dst", other_link),
		)

	results = run(main())

	assert len(results) == 2
	assert results[0].item_id == "16181401"
	assert results[1].item_id == "16181402"


def test_deliver_same_link_uploads_once(tmp_path) -> None:
	"""并发 deliver 同一链接：第二个等第一个传完，直接复用它的 file_id 缓存。"""
	cache = FileCacheStore(path=tmp_path / "files_cache.json", default_ttl_days=1)
	saves: list[str] = []
	fetches: list[str] = []
	uploads: list[DownloadArtifact] = []

	async def fake_fetch(link: str) -> FakeItem:
		fetches.append(link)
		return FakeItem()

	async def fake_save(link: str, ext: str):
		saves.append(ext)
		await asyncio.sleep(0.01)
		path = tmp_path / "out.txt"
		path.write_text("data", encoding="utf-8")
		return path

	async def fake_resolve(link: str, kind: str) -> str:
		return link

	service = DownloadService(
		cache=cache,
		fetch_fn=fake_fetch,
		save_fn=fake_save,
		resolve_link_fn=fake_resolve,
		resolve_source_fn=lambda link: FakeSource("novel"),
		list_manager=FakeListManager(furry={"42"}),
	)

	async def upload(artifact: DownloadArtifact) -> str:
		uploads.append(artifact)
		await asyncio.sleep(0.01)
		# 新上传返回 file_id，由服务层写缓存
		return "FILE_ID"

	async def main():
		return await asyncio.gather(
			service.deliver("dn", NOVEL_LINK, upload=upload),
			service.deliver("dn", NOVEL_LINK, upload=upload),
		)

	outcomes = run(main())

	assert len(outcomes) == 2
	assert len(uploads) == 2
	assert len(saves) == 1  # 第二路命中缓存，不再抓取/落盘
	assert len(fetches) == 1
	assert sum(1 for artifact in uploads if artifact.from_cache) == 1
	cached = [artifact for artifact in uploads if artifact.from_cache][0]
	assert cached.file_id == "FILE_ID"


@pytest.mark.parametrize("cached", [False, True])
def test_deliver_refused_after_author_blacklisted(tmp_path, cached) -> None:
	"""菜单发出后作者被拉黑：旧的下载按钮（无论是否命中缓存）都不能再拿到文件。"""
	service, cache = make_service(
		tmp_path, list_manager=FakeListManager(black={"42"}))
	if cached:
		cache.set("novel:18012577:txt", "FILE_ID", file_name="a.txt", author_id="42")
	uploads: list = []

	async def upload(artifact) -> None:
		uploads.append(artifact)

	with pytest.raises(DownloadForbiddenError):
		run(service.deliver("dn", NOVEL_LINK, upload=upload))
	assert uploads == []
	assert not (tmp_path / "out.txt").exists()


def test_deliver_writes_local_path_into_cache(monkeypatch, tmp_path) -> None:
	"""下载不上传 WebDAV；缓存写入 file_id 与 local_path（延迟删除前仍在）。"""
	service, cache = make_service(tmp_path)
	patch_cleanup(monkeypatch, service)

	async def upload(artifact: DownloadArtifact) -> str:
		assert artifact.path is not None
		assert artifact.path.exists()
		return "FILE_ID"

	async def scenario():
		outcome = await service.deliver("dn", NOVEL_LINK, upload=upload)
		return outcome, cache.get_valid("novel:18012577:txt")

	outcome, cached = run(scenario())

	assert cached is not None
	assert cached.file_id == "FILE_ID"
	assert cached.local_path  # 延迟删除前路径仍记在缓存里
	assert outcome.artifact is not None


def test_deliver_caches_even_without_file_id(monkeypatch, tmp_path) -> None:
	"""上传未返回 file_id 时仍用 local_path 写缓存，避免分享立刻失效。"""
	service, cache = make_service(tmp_path)
	patch_cleanup(monkeypatch, service)

	async def upload(artifact: DownloadArtifact) -> str:
		return ""

	async def scenario():
		outcome = await service.deliver("dn", NOVEL_LINK, upload=upload)
		return outcome, cache.get_valid("novel:18012577:txt")

	outcome, cached = run(scenario())

	assert cached is not None
	assert cached.file_id == ""
	assert cached.local_path
	assert outcome.artifact is not None


def test_prepare_from_cache_reuses_local_path(tmp_path) -> None:
	"""命中缓存时若本地源文件还在，artifact.path 可回填。"""
	service, cache = make_service(tmp_path)
	local = tmp_path / "a.txt"
	local.write_text("body", encoding="utf-8")
	cache.set(
		"novel:18012577:txt", "FILE_ID",
		file_name="a.txt", author_id="42",
		local_path=str(local))

	artifact = run(service.prepare("dn", NOVEL_LINK))

	assert isinstance(artifact, DownloadArtifact)
	assert artifact.from_cache is True
	assert artifact.path == local
	assert artifact.file_id == "FILE_ID"


def test_author_download_quota_limits_per_user_per_day(
		monkeypatch, tmp_path) -> None:
	"""每天每个 TG 用户可下载作者 2 次；第 3 次直接拒绝且不再上传。"""
	service, _ = make_service(tmp_path, kind="author", item=make_author())
	patch_cleanup(monkeypatch, service)
	uploads: list[DownloadArtifact] = []

	async def upload(artifact: DownloadArtifact) -> str:
		uploads.append(artifact)
		return "ZIP_FILE_ID"

	for _ in range(2):
		outcome = run(service.deliver(
			"dan", AUTHOR_LINK, upload=upload, user_id=123))
		assert outcome.artifact is not None

	with pytest.raises(DownloadQuotaExceededError) as exc_info:
		run(service.deliver("dan", AUTHOR_LINK, upload=upload, user_id=123))

	assert exc_info.value.used == 2
	assert exc_info.value.limit == 2
	assert exc_info.value.base_limit == 2
	assert exc_info.value.share_bonus == 1
	assert exc_info.value.max_limit == 5
	assert len(uploads) == 2
	assert service.quotas.status(123).remaining == 0


def test_author_download_quota_is_isolated_per_user(
		monkeypatch, tmp_path) -> None:
	service, _ = make_service(tmp_path, kind="author", item=make_author())
	patch_cleanup(monkeypatch, service)

	async def upload(artifact: DownloadArtifact) -> str:
		return "ZIP_FILE_ID"

	for _ in range(2):
		run(service.deliver("dan", AUTHOR_LINK, upload=upload, user_id=1))
	with pytest.raises(DownloadQuotaExceededError):
		run(service.deliver("dan", AUTHOR_LINK, upload=upload, user_id=1))

	# 另一个 TG 用户不受影响；命中 file_id 缓存也要计入下载次数
	outcome = run(service.deliver(
		"dan", AUTHOR_LINK, upload=upload, user_id=2))
	assert outcome.artifact is not None
	assert outcome.artifact.from_cache is True
	assert service.quotas.status(2).used == 1


def test_non_author_download_does_not_use_author_quota(
		monkeypatch, tmp_path) -> None:
	"""只有下载作者（dan）计配额，单篇下载不扣。"""
	service, _ = make_service(tmp_path, kind="novel")
	patch_cleanup(monkeypatch, service)

	async def upload(artifact: DownloadArtifact) -> str:
		return "FILE_ID"

	for _ in range(4):
		outcome = run(service.deliver(
			"dn", NOVEL_LINK, upload=upload, user_id=123))
		assert outcome.artifact is not None
	assert service.quotas.status(123).used == 0


def test_failed_author_download_refunds_quota(monkeypatch, tmp_path) -> None:
	service, _ = make_service(tmp_path, kind="author", item=make_author())
	patch_cleanup(monkeypatch, service)

	async def failing_upload(artifact: DownloadArtifact) -> str:
		raise RuntimeError("upload failed")

	with pytest.raises(RuntimeError):
		run(service.deliver(
			"dan", AUTHOR_LINK, upload=failing_upload, user_id=123))

	status = service.quotas.status(123)
	assert status.used == 0
	assert status.pending == 0
	assert status.remaining == 2
	assert service.quotas.refund_unfinished() == 0


def test_member_can_download_unlisted_author(monkeypatch, tmp_path) -> None:
	"""会员下载未收录作者整包：不因兽人作者名单被拒，并照常扣次数。"""
	service, _ = make_service(
		tmp_path, kind="author", item=make_author(),
		list_manager=FakeListManager())
	patch_cleanup(monkeypatch, service)
	service.members.set_expires_at(
		123, utc_now() + timedelta(days=30), plan_months=1)

	async def upload(artifact: DownloadArtifact) -> str:
		return "ZIP_FILE_ID"

	outcome = run(service.deliver(
		"dan", AUTHOR_LINK, upload=upload, user_id=123))

	assert outcome.artifact is not None
	assert service.quotas.status(123, is_member=True).used == 1


def test_member_author_download_still_rejects_blacklist(
		monkeypatch, tmp_path) -> None:
	service, _ = make_service(
		tmp_path, kind="author", item=make_author(),
		list_manager=FakeListManager(black={"42"}))
	patch_cleanup(monkeypatch, service)
	service.members.set_expires_at(
		123, utc_now() + timedelta(days=30), plan_months=1)

	async def upload(artifact: DownloadArtifact) -> str:
		return "ZIP_FILE_ID"

	with pytest.raises(DownloadForbiddenError) as exc_info:
		run(service.deliver("dan", AUTHOR_LINK, upload=upload, user_id=123))
	assert exc_info.value.access.status == "blacklisted"
	assert service.quotas.status(123, is_member=True).used == 0


def test_member_novel_download_still_requires_furry_list(
		monkeypatch, tmp_path) -> None:
	service, _ = make_service(
		tmp_path, kind="novel", list_manager=FakeListManager())
	patch_cleanup(monkeypatch, service)
	service.members.set_expires_at(
		123, utc_now() + timedelta(days=30), plan_months=1)

	async def upload(artifact: DownloadArtifact) -> str:
		return "FILE_ID"

	with pytest.raises(DownloadForbiddenError) as exc_info:
		run(service.deliver("dn", NOVEL_LINK, upload=upload, user_id=123))
	assert exc_info.value.access.status == "needs_apply"


def test_forbidden_author_download_refunds_quota(
		monkeypatch, tmp_path) -> None:
	service, _ = make_service(
		tmp_path, kind="author", item=make_author(),
		list_manager=FakeListManager(black={"42"}))
	patch_cleanup(monkeypatch, service)

	async def upload(artifact: DownloadArtifact) -> str:
		return "ZIP_FILE_ID"

	with pytest.raises(DownloadForbiddenError):
		run(service.deliver(
			"dan", AUTHOR_LINK, upload=upload, user_id=123))
	assert service.quotas.status(123).used == 0


def test_public_share_bonus_increases_author_quota(
		monkeypatch, tmp_path) -> None:
	"""公开分享 +1 次后可以下载作者 3 次（分享一次后当天上限 3）。"""
	service, _ = make_service(tmp_path, kind="author", item=make_author())
	patch_cleanup(monkeypatch, service)
	assert service.quotas.add_share_bonus(123) == 3

	async def upload(artifact: DownloadArtifact) -> str:
		return "ZIP_FILE_ID"

	for _ in range(3):
		outcome = run(service.deliver(
			"dan", AUTHOR_LINK, upload=upload, user_id=123))
		assert outcome.artifact is not None
	with pytest.raises(DownloadQuotaExceededError) as exc_info:
		run(service.deliver("dan", AUTHOR_LINK, upload=upload, user_id=123))
	assert exc_info.value.limit == 3


def test_member_author_download_has_higher_limit(
		monkeypatch, tmp_path) -> None:
	"""会员：基础 1 + 会员加成 5 = 6 次；第 7 次被拒并给出会员文案字段。"""
	quotas = DownloadQuotaStore(
		path=tmp_path / "download_quotas.json",
		daily_limit=1, share_bonus=1, max_limit=5,
		member_bonus=5, member_max_limit=10)
	service, _ = make_service(
		tmp_path, kind="author", item=make_author(), quotas=quotas)
	patch_cleanup(monkeypatch, service)
	service.members.set_expires_at(
		123, utc_now() + timedelta(days=30), plan_months=3)
	uploads: list[DownloadArtifact] = []

	async def upload(artifact: DownloadArtifact) -> str:
		uploads.append(artifact)
		return "ZIP_FILE_ID"

	for _ in range(6):
		outcome = run(service.deliver(
			"dan", AUTHOR_LINK, upload=upload, user_id=123))
		assert outcome.artifact is not None
	with pytest.raises(DownloadQuotaExceededError) as exc_info:
		run(service.deliver("dan", AUTHOR_LINK, upload=upload, user_id=123))

	error = exc_info.value
	assert error.used == 6
	assert error.limit == 6
	assert error.is_member is True
	assert error.base_limit == 1
	assert error.member_bonus == 5
	assert error.member_max_limit == 10
	assert "会员每天 6 次" in str(error)
	assert len(uploads) == 6
	assert service.quotas.status(123, is_member=True).remaining == 0


def test_expired_member_author_download_uses_non_member_limit(
		monkeypatch, tmp_path) -> None:
	"""会员到期后（只剩过期记录）按非会员额度：每天 1 次，第 2 次即被拒。"""
	quotas = DownloadQuotaStore(
		path=tmp_path / "download_quotas.json",
		daily_limit=1, share_bonus=1, max_limit=5,
		member_bonus=5, member_max_limit=10)
	service, _ = make_service(
		tmp_path, kind="author", item=make_author(), quotas=quotas)
	patch_cleanup(monkeypatch, service)
	service.members.set_expires_at(
		123, utc_now() - timedelta(days=1), plan_months=1)

	async def upload(artifact: DownloadArtifact) -> str:
		return "ZIP_FILE_ID"

	assert run(service.deliver(
		"dan", AUTHOR_LINK, upload=upload, user_id=123)).artifact is not None
	with pytest.raises(DownloadQuotaExceededError) as exc_info:
		run(service.deliver("dan", AUTHOR_LINK, upload=upload, user_id=123))

	error = exc_info.value
	assert error.is_member is False
	assert error.limit == 1
	assert "开通会员每天最多 10 次" in str(error)
	assert service.quotas.status(123).limit == 1


def test_has_cached_author_pack_reads_local_zip(tmp_path) -> None:
	"""作者整包缓存只看 author:id:zip，不发网络请求。"""
	service, cache = make_service(tmp_path, kind="author", item=make_author())

	assert service.has_cached_author_pack(AUTHOR_LINK) is False
	cache.set("author:42:zip", "FILE_ID", file_name="a.zip")
	assert service.has_cached_author_pack(AUTHOR_LINK) is True


def test_successful_author_download_is_not_refunded_on_startup(
		monkeypatch, tmp_path) -> None:
	"""发出文件后标完成。下次启动不退回这次次数，也不续跑。"""
	service, _ = make_service(tmp_path, kind="author", item=make_author())
	patch_cleanup(monkeypatch, service)

	async def upload(artifact: DownloadArtifact) -> str:
		return "ZIP_FILE_ID"

	run(service.deliver("dan", AUTHOR_LINK, upload=upload, user_id=123))
	assert service.quotas.status(123).used == 1
	assert service.quotas.status(123).pending == 0
	assert service.quotas.refund_unfinished() == 0
	assert service.quotas.status(123).used == 1


def test_interrupted_author_pack_is_refunded_on_startup(
		monkeypatch, tmp_path) -> None:
	"""只扣了次数、进程就停了：启动把这笔当天扣次退回，用户可以再下。"""
	service, _ = make_service(tmp_path, kind="author", item=make_author())
	patch_cleanup(monkeypatch, service)
	service.reserve_author_quota(123)
	assert service.quotas.status(123).pending == 1

	assert service.quotas.refund_unfinished() == 1
	assert service.quotas.status(123).used == 0
	assert service.quotas.status(123).pending == 0

	async def upload(artifact: DownloadArtifact) -> str:
		return "ZIP_FILE_ID"

	outcome = run(service.deliver(
		"dan", AUTHOR_LINK, upload=upload, user_id=123))
	assert outcome.artifact is not None


def test_reserved_quota_is_not_consumed_twice(monkeypatch, tmp_path) -> None:
	"""调用方已经扣过配额时，deliver 不再扣第二次；失败仍归还这一次。"""
	service, _ = make_service(tmp_path, kind="author", item=make_author())
	patch_cleanup(monkeypatch, service)
	service.reserve_author_quota(123)

	async def upload(artifact: DownloadArtifact) -> str:
		return "ZIP_FILE_ID"

	run(service.deliver(
		"dan", AUTHOR_LINK, upload=upload, user_id=123, quota_reserved=True))
	assert service.quotas.status(123).used == 1

	async def fail(artifact: DownloadArtifact) -> str:
		raise OSError("disk")

	with pytest.raises(OSError):
		run(service.deliver(
			"dan", AUTHOR_LINK, upload=fail, user_id=123, quota_reserved=True))
	assert service.quotas.status(123).used == 0


def test_reserved_quota_is_refunded_when_task_is_cancelled(
		monkeypatch, tmp_path) -> None:
	"""后台任务被取消时归还已扣的作者配额。"""
	service, _ = make_service(tmp_path, kind="author", item=make_author())
	patch_cleanup(monkeypatch, service)
	service.reserve_author_quota(123)

	async def upload(artifact: DownloadArtifact) -> str:
		await asyncio.sleep(30)
		return "ZIP_FILE_ID"

	async def scenario() -> None:
		task = asyncio.create_task(service.deliver(
			"dan", AUTHOR_LINK, upload=upload, user_id=123, quota_reserved=True))
		await asyncio.sleep(0)
		task.cancel()
		with pytest.raises(asyncio.CancelledError):
			await task

	run(scenario())
	assert service.quotas.status(123).used == 0


def test_author_pack_limiter_rejects_when_full() -> None:
	"""同时只允许 AUTHOR_PACK_CONCURRENCY 个作者整包。"""
	limiter = get_author_pack_limiter()
	limiter.reset()
	assert limiter.try_acquire() is True
	assert limiter.try_acquire() is False
	limiter.release()
	assert limiter.try_acquire() is True
	limiter.reset()


def test_has_cached_series_zip_reads_local_zip(tmp_path) -> None:
	"""系列链接只查 series:id:zip。单篇链接不查网络，直接视为未命中。"""
	cache = FileCacheStore(path=tmp_path / "files_cache.json", default_ttl_days=1)
	service = DownloadService(cache=cache)
	fetches: list[str] = []

	async def fetch(link: str):
		fetches.append(link)
		raise AssertionError("缓存判断不应抓网络")

	service._fetch = fetch

	assert service.has_cached_series_zip(SERIES_LINK) is False
	cache.set("series:16181401:zip", "FILE_ID", file_name="s.zip")
	assert service.has_cached_series_zip(SERIES_LINK) is True
	assert service.has_cached_series_zip(NOVEL_LINK) is False
	assert fetches == []


def test_series_zip_limiter_stays_separate_from_author_pack() -> None:
	"""系列 zip 与作者整包各同时 1 个，互不占用。"""
	author = get_author_pack_limiter()
	series = get_series_zip_limiter()
	author.reset()
	series.reset()
	assert author.try_acquire() is True
	assert series.try_acquire() is True
	assert author.try_acquire() is False
	assert series.try_acquire() is False
	author.reset()
	series.reset()
