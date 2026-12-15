"""管理员作者名单快捷业务：直接增删兽人作者名单 / 黑名单。

与用户申请流程的区别：不写申请记录、不占冷却、不需要截图；
Telegram 管理员校验、参数提取与中转回执留在 `handlers/author.py`。
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Awaitable, Callable, Literal, Sequence

from services.takedown_service import TakedownResult
from sources import fetch as sources_fetch, resolve_source
from sources.pixiv.urls import url_author
from storage import ListManager, get_lists
from utils.links import get_id, get_url


logger = logging.getLogger(__name__)

# 名单 note：与走流程写下的「兽人作者申请通过」/「作者本人申请下架」区分开
FURRY_NOTE = "管理员直接添加"
BLACK_NOTE = "管理员直接拉黑"

# 批量参数分隔：空白 + 中英文逗号、顿号、分号、竖线
_BATCH_SEPARATORS = re.compile(r"[\s,，、;；|]+")

AuthorFetchFn = Callable[[str], Awaitable[object]]
AuthorTakedownCallback = Callable[[str], Awaitable[TakedownResult]]


def normalize_author_link(arg: str, *, allow_id: bool = True) -> str:
	"""把 /black、/furry、/blackadd、/furryadd 等参数归一化成 Pixiv 作者主页链接。

	`allow_id=False` 时只认作者主页链接，用于扫描被回复消息的正文，
	避免把正文里的普通数字误当成作者 ID。
	"""
	value = (arg or "").strip()
	if not value:
		return ""
	if allow_id and value.isdigit():
		return url_author(value)
	source = resolve_source(value)
	if source is None or not source.is_author_link(value):
		return ""
	author_id = get_id(value)
	return url_author(author_id) if author_id else ""


def _links_in(text: str, *, allow_id: bool) -> list[str]:
	"""从一段文本里取出作者主页链接；`allow_id` 控制裸数字是否算作者 ID。"""
	urls = get_url(text)
	if isinstance(urls, str):
		urls = [urls]
	links = [link for link in (normalize_author_link(url) for url in urls) if link]
	if not links and allow_id:
		link = normalize_author_link(text)
		if link:
			links.append(link)
	return links


def extract_author_links(args, reply_text: str = "") -> list[str]:
	"""把命令参数 / 被回复正文里的所有作者 ID 归一化成 Pixiv 主页链接并按顺序去重。"""
	links: list[str] = []
	seen: set[str] = set()

	def push(link: str) -> None:
		author_id = get_id(link)
		if not link or not author_id or author_id in seen:
			return
		seen.add(author_id)
		links.append(link)

	for arg in args or []:
		raw = str(arg or "").strip()
		if not raw:
			continue
		for chunk in _BATCH_SEPARATORS.split(raw):
			for link in _links_in(chunk, allow_id=True):
				push(link)

	# 被回复的正文只认真正的作者链接，不把普通数字当作者 ID
	for chunk in _BATCH_SEPARATORS.split(reply_text or ""):
		for link in _links_in(chunk, allow_id=False):
			push(link)

	return links


@dataclass(frozen=True)
class AddFurryItem:
	author_id: str
	name: str
	status: Literal["added", "existing", "blacklisted"]


@dataclass(frozen=True)
class AddFurryBatchResult:
	items: tuple[AddFurryItem, ...] = ()

	@property
	def added(self) -> list[tuple[str, str]]:
		return [(i.author_id, i.name) for i in self.items if i.status == "added"]

	@property
	def existing(self) -> list[tuple[str, str]]:
		return [(i.author_id, i.name) for i in self.items if i.status == "existing"]

	@property
	def blacklisted(self) -> list[tuple[str, str]]:
		return [(i.author_id, i.name) for i in self.items if i.status == "blacklisted"]


@dataclass(frozen=True)
class AddBlackAdded:
	author_id: str
	name: str
	takedown: TakedownResult


@dataclass(frozen=True)
class AddBlackBatchResult:
	added: tuple[AddBlackAdded, ...] = ()
	existing: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class RemoveFurryBatchResult:
	removed: tuple[tuple[str, str], ...] = ()
	missing: tuple[tuple[str, str], ...] = ()
	still_blacklisted: int = 0


@dataclass(frozen=True)
class RemoveBlackBlocked:
	author_id: str
	name: str
	takedown: TakedownResult


@dataclass(frozen=True)
class RemoveBlackItem:
	author_id: str
	name: str
	takedown: TakedownResult


@dataclass(frozen=True)
class RemoveBlackBatchResult:
	removed: tuple[RemoveBlackItem, ...] = ()
	missing: tuple[tuple[str, str], ...] = ()
	blocked: tuple[RemoveBlackBlocked, ...] = ()


class AdminAuthorService:
	"""管理员名单快捷用例的统一入口（不依赖 Telegram）。"""

	def __init__(
		self,
		list_manager: ListManager | None = None,
		*,
		fetch_fn: AuthorFetchFn | None = None,
	) -> None:
		self._list_manager = list_manager
		self._fetch = fetch_fn or sources_fetch

	@property
	def list_manager(self) -> ListManager:
		if self._list_manager is None:
			self._list_manager = get_lists()
		return self._list_manager

	@staticmethod
	def _list_name(store, author_id: str) -> str:
		"""名单里没记名字时回落到作者 ID。"""
		return store.get_name(author_id) or author_id

	async def _author_name(self, link: str) -> str:
		"""抓一次作者名；失败只记日志（写名单不依赖网络，名单允许只记 ID）。"""
		try:
			author = await self._fetch(link)
			return str(getattr(author, "author_name", "") or "")
		except Exception:
			logger.warning("抓取作者信息失败 link=%s", link, exc_info=True)
			return ""

	async def add_furry(
		self,
		links: Sequence[str],
		*,
		note: str = FURRY_NOTE,
	) -> AddFurryBatchResult:
		"""批量把作者写入兽人作者名单（黑名单优先、已收录跳过）。"""
		lists = self.list_manager
		items: list[AddFurryItem] = []
		for link in links:
			author_id = get_id(link)
			if not author_id:
				continue
			if lists.is_blacklisted(author_id):
				items.append(AddFurryItem(
					author_id,
					self._list_name(lists.blacklist, author_id),
					"blacklisted",
				))
				continue
			if lists.is_furryauthor(author_id):
				items.append(AddFurryItem(
					author_id,
					self._list_name(lists.furrylist, author_id),
					"existing",
				))
				continue
			name = await self._author_name(link)
			lists.add_furrylist(author_id, name=name, note=note)
			items.append(AddFurryItem(author_id, name, "added"))
		return AddFurryBatchResult(items=tuple(items))

	async def add_black(
		self,
		links: Sequence[str],
		*,
		takedown: AuthorTakedownCallback,
		note: str = BLACK_NOTE,
	) -> AddBlackBatchResult:
		"""批量拉黑作者（移出兽人名单 + 加黑 + 下架历史分享）。"""
		lists = self.list_manager
		added: list[AddBlackAdded] = []
		existing: list[tuple[str, str]] = []
		for link in links:
			author_id = get_id(link)
			if not author_id:
				continue
			if lists.is_blacklisted(author_id):
				existing.append(
					(author_id, self._list_name(lists.blacklist, author_id)))
				continue
			name = await self._author_name(link)
			lists.remove_furrylist(author_id)
			lists.add_blacklist(author_id, name=name, note=note)
			result = await takedown(author_id)
			added.append(AddBlackAdded(author_id, name, result))
		return AddBlackBatchResult(
			added=tuple(added), existing=tuple(existing))

	def remove_furry(self, links: Sequence[str]) -> RemoveFurryBatchResult:
		"""批量把作者移出兽人作者名单（不拉黑、不删历史分享）。"""
		lists = self.list_manager
		removed: list[tuple[str, str]] = []
		missing: list[tuple[str, str]] = []
		still_blacklisted = 0
		for link in links:
			author_id = get_id(link)
			if not author_id:
				continue
			if not lists.is_furryauthor(author_id):
				missing.append(
					(author_id, self._list_name(lists.furrylist, author_id)))
				continue
			name = self._list_name(lists.furrylist, author_id)
			lists.remove_furrylist(author_id)
			removed.append((author_id, name))
			if lists.is_blacklisted(author_id):
				still_blacklisted += 1
		return RemoveFurryBatchResult(
			removed=tuple(removed),
			missing=tuple(missing),
			still_blacklisted=still_blacklisted,
		)

	async def remove_black(
		self,
		links: Sequence[str],
		*,
		takedown: AuthorTakedownCallback,
	) -> RemoveBlackBatchResult:
		"""批量解除拉黑；历史分享没删干净时保持拉黑，避免重试按钮失效。"""
		lists = self.list_manager
		removed: list[RemoveBlackItem] = []
		missing: list[tuple[str, str]] = []
		blocked: list[RemoveBlackBlocked] = []
		for link in links:
			author_id = get_id(link)
			if not author_id:
				continue
			if not lists.is_blacklisted(author_id):
				missing.append(
					(author_id, self._list_name(lists.blacklist, author_id)))
				continue
			name = self._list_name(lists.blacklist, author_id)
			result = await takedown(author_id)
			if result.failed:
				blocked.append(RemoveBlackBlocked(author_id, name, result))
				continue
			lists.remove_blacklist(author_id)
			removed.append(RemoveBlackItem(author_id, name, result))
		return RemoveBlackBatchResult(
			removed=tuple(removed),
			missing=tuple(missing),
			blocked=tuple(blocked),
		)
