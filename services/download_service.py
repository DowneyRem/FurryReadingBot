"""下载业务：链接检查、作者权限、缓存、抓取、保存与上传编排。

Telegram 相关的展示与上传适配留在 handlers：
  - 本模块不 import telegram；
  - 上传通过 `deliver(..., upload=...)` 注入，便于测试与替换；
  - handler 只负责把本模块返回的结构渲染成消息 / 按钮。
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import AsyncIterator, Awaitable, Callable, Literal

from config import (
	AUTHOR_PACK_CONCURRENCY,
	LOCAL_FILE_KEEP_SECONDS,
	SERIES_ZIP_CONCURRENCY,
)
from sources import (
	fetch as sources_fetch,
	resolve_link as sources_resolve_link,
	resolve_source as sources_resolve_source,
)
from sources.base import Author, Novel, NovelSource, Series
from services import packaging
from policy.author import AuthorPolicy
from policy.scoring import calculate_score
from storage import ListManager, get_lists
from storage.download_quotas import DownloadQuotaStore, get_download_quotas
from storage.file_cache import FileCacheStore, get_file_cache
from storage.members import MemberStore, get_members
from utils.json import JsonDict
from utils.links import get_id, get_url


logger = logging.getLogger(__name__)

DownloadKind = Literal["novel", "series", "author"]
AccessStatus = Literal["allowed", "blacklisted", "needs_apply"]


class DownloadError(Exception):
	"""下载相关错误的基类，handler 可按类型给出不同提示。"""


class DownloadInvalidLinkError(DownloadError):
	"""消息里没有有效链接，或链接里解析不出作品 ID。"""


class DownloadUnsupportedLinkError(DownloadError):
	"""链接不属于任何已注册来源。"""


class DownloadUnsupportedActionError(DownloadError):
	"""callback 动作不在下载白名单里。"""


class DownloadForbiddenError(DownloadError):
	"""按当前名单该作者不能下载（例如菜单发出后作者被拉黑）。"""

	def __init__(self, access: "AuthorAccess") -> None:
		self.access = access
		super().__init__(f"作者 {access.author_name} 当前不可下载：{access.status}")


class DownloadQuotaExceededError(DownloadError):
	"""当日下载作者次数已用完；公开分享可增加次数，会员基础上限更高。"""

	def __init__(
		self,
		*,
		used: int,
		limit: int,
		base_limit: int,
		share_bonus: int,
		max_limit: int,
		is_member: bool = False,
		member_bonus: int = 0,
		member_max_limit: int = 0,
	) -> None:
		self.used = used
		self.limit = limit
		self.base_limit = base_limit
		self.share_bonus = share_bonus
		self.max_limit = max_limit
		self.is_member = is_member
		self.member_bonus = member_bonus
		self.member_max_limit = member_max_limit
		if is_member:
			base = base_limit + member_bonus
			cap = member_max_limit
			who = "会员每天"
			upgrade = ""
		else:
			base = base_limit
			cap = max_limit
			who = "每天"
			upgrade = (
				f"，开通会员每天最多 {member_max_limit} 次"
				if member_max_limit > max_limit else "")
		super().__init__(
			f"今日下载作者次数已用完（{used}/{limit}），"
			f"{who} {base} 次，公开分享每次 +{share_bonus} 次，"
			f"最多 {cap} 次{upgrade}"
		)


@dataclass(frozen=True)
class DownloadOffer:
	"""链接检查结果：handler 据此渲染作品信息和下载按钮。"""

	kind: DownloadKind
	link: str
	description: str
	author_id: str
	author_name: str
	author_url: str
	has_series: bool = False


@dataclass(frozen=True)
class AuthorAccess:
	"""作者维度的下载权限判定结果。"""

	status: AccessStatus
	author_id: str
	author_name: str


@dataclass(frozen=True)
class FormatChoice:
	"""系列 txt / zip 缓存同时存在时，要求用户先选择格式。"""

	link: str


@dataclass(frozen=True)
class DownloadArtifact:
	"""一次下载的产物：可能来自 file_id 缓存，也可能是本地文件。"""

	kind: DownloadKind
	item_id: str
	file_type: str
	target_link: str
	caption: str
	cache_key: str
	file_id: str | None = None
	path: Path | None = None
	filename: str | None = None
	cleanup: bool = False
	from_cache: bool = False
	# 作者信息：写进 file_id 缓存，分享记录以作者为第一层 key
	author_id: str = ""
	author_name: str = ""
	# 规范标签：写进 file_id 缓存，分享时按它判断是否兽人小说（走正式频道还是中转）
	tags: tuple[str, ...] = ()
	# 推荐指数：下载时按作品统计算好，写进缓存供分享分流；作者整包为 None
	score: float | None = None


@dataclass(frozen=True)
class DownloadOutcome:
	"""`deliver` 的结果：要么已上传，要么需要用户选择格式。"""

	artifact: DownloadArtifact | None = None
	format_choice_link: str | None = None


# 上传适配器：发送产物并返回 Telegram 的 file_id
UploadCallback = Callable[[DownloadArtifact], Awaitable[str]]


# 同一个链接同一时刻只允许一个下载任务：每次打包都有独立工作目录，不会互相写坏文件；
# 串行是为了让后到的请求等第一个上传完，直接复用它写下的 file_id 缓存，
# 不再重复抓取、打包和上传。
# asyncio.Lock 绑定事件循环，所以按 loop 分组（测试里每个 asyncio.run 都是新 loop）。
_locks: dict[asyncio.AbstractEventLoop, dict[str, asyncio.Lock]] = {}
_held: ContextVar[frozenset[str]] = ContextVar("download_held_locks", default=frozenset())


class PackSlotLimiter:
	"""后台打包同时进行的个数。事件循环单线程，计数即可，不绑定某个循环。"""

	def __init__(self, limit: Callable[[], int]) -> None:
		self._limit = limit
		self.running = 0

	def try_acquire(self) -> bool:
		"""占一个名额。已满返回 False，调用方不要开始打包。"""
		limit = self._limit()
		if limit < 1:
			limit = 1
		if self.running >= limit:
			return False
		self.running += 1
		return True

	def release(self) -> None:
		"""归还一个名额。重复归还不把计数打成负数。"""
		if self.running > 0:
			self.running -= 1

	def reset(self) -> None:
		"""测试隔离用。"""
		self.running = 0


_author_pack_limiter = PackSlotLimiter(lambda: AUTHOR_PACK_CONCURRENCY)
_series_zip_limiter = PackSlotLimiter(lambda: SERIES_ZIP_CONCURRENCY)


def get_author_pack_limiter() -> PackSlotLimiter:
	"""进程内唯一的作者整包限流。与系列 zip 的名额分开，同时只打 1 个。"""
	return _author_pack_limiter


def get_series_zip_limiter() -> PackSlotLimiter:
	"""进程内唯一的系列 zip 限流。不占用作者整包的名额。"""
	return _series_zip_limiter


def refund_interrupted_author_packs() -> int:
	"""启动时退回没做完的作者整包扣次。不续跑，也不另起进程。"""
	count = get_download_quotas().refund_unfinished()
	if count:
		logger.info("启动退回未完成的作者打包次数：%s", count)
	return count


def _lock_for(link: str) -> asyncio.Lock:
	"""取该链接在当前事件循环上的锁。"""
	loop = asyncio.get_running_loop()
	return _locks.setdefault(loop, {}).setdefault(link, asyncio.Lock())


@asynccontextmanager
async def _exclusive(link: str) -> AsyncIterator[None]:
	"""同一链接串行执行；同一任务内可重入（`deliver` 的锁要包住 `prepare`）。"""
	held = _held.get()
	if link in held:
		yield
		return

	async with _lock_for(link):
		token = _held.set(held | {link})
		try:
			yield
		finally:
			_held.reset(token)


class DownloadService:
	"""下载用例的统一入口。"""

	_ACTIONS: dict[str, tuple[DownloadKind, str]] = {
		"dn": ("novel", "txt"),
		"ds": ("series", "auto"),
		"dst": ("series", "txt"),
		"dsz": ("series", "zip"),
		"dan": ("author", "zip"),
	}
	AUTO_CANDIDATES = ("txt", "zip")


	def __init__(
		self,
		cache: FileCacheStore | None = None,
		*,
		fetch_fn: Callable[[str], Awaitable[Novel | Series | Author]] | None = None,
		save_fn: Callable[[str, str], Awaitable[Path]] | None = None,
		discard_fn: Callable[[Path], Awaitable[None]] | None = None,
		resolve_link_fn: Callable[[str, str], Awaitable[str]] | None = None,
		resolve_source_fn: Callable[[str], NovelSource | None] | None = None,
		list_manager: ListManager | None = None,
		policy: AuthorPolicy | None = None,
		quotas: DownloadQuotaStore | None = None,
		members: MemberStore | None = None,
	) -> None:
		self._cache = cache
		self._fetch = fetch_fn or sources_fetch
		self._save = save_fn or packaging.build
		self._discard = discard_fn or packaging.discard
		self._resolve_link = resolve_link_fn or sources_resolve_link
		self._resolve_source = resolve_source_fn or sources_resolve_source
		self._list_manager = list_manager
		self._policy = policy
		self._quotas = quotas
		self._members = members


	@classmethod
	def supports_action(cls, action: str) -> bool:
		"""该 callback 动作是否属于下载。"""
		return action in cls._ACTIONS


	@staticmethod
	def _score(item: Novel | Series | Author, file_type: str) -> float | None:
		"""只有 txt 会带分享按钮，也只有小说 / 系列的 txt 需要评分。

		作者整包没有阅读 / 收藏统计，直接返回 None，分享时按未评分分流。
		"""
		if file_type != "txt" or not isinstance(item, (Novel, Series)):
			return None
		return calculate_score(item.read_count, item.like_count)


	@property
	def cache(self) -> FileCacheStore:
		if self._cache is None:
			self._cache = get_file_cache()
		return self._cache


	@property
	def list_manager(self) -> ListManager:
		if self._list_manager is None:
			self._list_manager = get_lists()
		return self._list_manager


	@property
	def policy(self) -> AuthorPolicy:
		if self._policy is None:
			self._policy = AuthorPolicy(self.list_manager)
		return self._policy


	@property
	def quotas(self) -> DownloadQuotaStore:
		if self._quotas is None:
			self._quotas = get_download_quotas()
		return self._quotas


	@property
	def members(self) -> MemberStore:
		if self._members is None:
			self._members = get_members()
		return self._members


	def _is_member(self, user_id: str | int) -> bool:
		"""读当前会员状态；读失败按非会员算（低额度，不放宽）。"""
		try:
			return self.members.is_active(user_id)
		except Exception:
			logger.warning(
				"读取会员状态失败，按非会员计算下载作者配额 user=%s",
				user_id, exc_info=True)
			return False


	async def inspect_text(self, text: str) -> DownloadOffer:
		"""从用户消息里提取唯一链接并检查。"""
		link = get_url(text)
		if not isinstance(link, str) or not link:
			raise DownloadInvalidLinkError("请发送一个有效的小说、系列或作者链接。")
		return await self.inspect_link(link)


	async def inspect_link(self, link: str) -> DownloadOffer:
		"""解析来源类型并拉取元信息，供 handler 展示下载菜单。"""
		source = self._resolve_source(link)
		if source is None:
			raise DownloadUnsupportedLinkError(f"暂不支持该链接：{link}")

		if source.is_novel_link(link):
			kind: DownloadKind = "novel"
		elif source.is_series_link(link):
			kind = "series"
		elif source.is_author_link(link):
			kind = "author"
		else:
			raise DownloadUnsupportedLinkError(f"暂不支持该链接：{link}")

		item = await self._fetch(link)
		return DownloadOffer(
			kind=kind,
			link=link,
			description=str(item),
			author_id=str(getattr(item, "author_id", "") or ""),
			author_name=str(getattr(item, "author_name", "") or ""),
			author_url=str(getattr(item, "author_url", "") or ""),
			has_series=bool(getattr(item, "series_id", "")),
		)


	def is_member(self, user_id: str | int | None) -> bool:
		"""当前用户是否为有效会员。没有用户 ID 时按非会员。"""
		if user_id is None:
			return False
		return self._is_member(user_id)


	def check_access(
		self, offer: DownloadOffer, *, user_id: str | int | None = None,
	) -> AuthorAccess:
		"""按当前名单判断该作者能否下载（规则见 `policy.author`）。

		作者链接且 ``user_id`` 是会员时，不要求在兽人作者名单里。
		黑名单仍然拒绝。单篇和系列链接不受这个例外影响。
		"""
		return self._access(
			offer.author_id,
			offer.author_name,
			skip_furry_list=self._member_author_link(offer.kind == "author", user_id),
		)


	def _member_author_link(
		self, author_link: bool, user_id: str | int | None,
	) -> bool:
		return author_link and self.is_member(user_id)


	def _access(
		self, author_id: str, author_name: str, *, skip_furry_list: bool = False,
	) -> AuthorAccess:
		decision = self.policy.check(author_id, author_name)
		if decision.status == "blacklisted":
			return AuthorAccess("blacklisted", decision.author_id, decision.author_name)
		if decision.can_download or skip_furry_list:
			return AuthorAccess("allowed", decision.author_id, decision.author_name)
		return AuthorAccess("needs_apply", decision.author_id, decision.author_name)


	async def prepare(
		self, action: str, link: str, *, user_id: str | int | None = None,
	) -> FormatChoice | DownloadArtifact:
		"""缓存优先地准备下载产物；不负责上传。"""
		mapping = self._ACTIONS.get(action)
		if mapping is None:
			raise DownloadUnsupportedActionError(f"暂不支持该下载操作：{action}")
		if not link:
			raise DownloadInvalidLinkError("下载链接为空。")

		# 同一链接串行：并发抓取/落盘会写同一个输出路径
		async with _exclusive(link):
			return await self._prepare(action, link, user_id=user_id)


	async def _prepare(
		self, action: str, link: str, *, user_id: str | int | None = None,
	) -> FormatChoice | DownloadArtifact:
		kind, requested_type = self._ACTIONS[action]

		# 单篇链接要求下载系列时解析为其所属系列；系列链接下载单篇时落到首章
		target_link = await self._resolve_link(link, kind)
		item_id = get_id(target_link)
		if not item_id:
			raise DownloadInvalidLinkError("无法从链接中解析作品 ID。")

		file_type = requested_type
		cache_key = FileCacheStore.make_key(kind, item_id, file_type)
		cached: JsonDict | None = None

		# 系列 auto：优先复用 txt / zip；两者都在时让用户选择
		if file_type == "auto" and kind == "series":
			hits = self._find_cached(kind, item_id)
			if len(hits) > 1:
				return FormatChoice(target_link)
			if hits:
				file_type, cache_key, cached = hits[0]
				logger.info("自动命中缓存 %s %s", cache_key, cached.file_name)
		else:
			cached = self.cache.get_valid(cache_key)

		logger.debug("prepare %s %s %s %s", action, kind, item_id, target_link)

		if cached:
			logger.info("命中缓存 %s %s", cache_key, cached.file_name)
			author_id = str(cached.author_id or "")
			author_name = str(cached.author_name or "")
			self._ensure_allowed(
				author_id, author_name, author_link=kind == "author", user_id=user_id)
			local = str(cached.local_path or "")
			local_path = Path(local) if local and Path(local).is_file() else None
			return DownloadArtifact(
				kind=kind,
				item_id=item_id,
				file_type=file_type,
				target_link=target_link,
				caption=cached.caption or "",
				cache_key=cache_key,
				file_id=cached.file_id or None,
				path=local_path,
				filename=cached.file_name or None,
				cleanup=False,
				from_cache=True,
				author_id=author_id,
				author_name=author_name,
				tags=tuple(cached.tags or ()),
				score=cached.score if file_type == "txt" else None,
			)

		item = await self._fetch(target_link)
		self._ensure_allowed(
			str(item.author_id), str(item.author_name),
			author_link=kind == "author", user_id=user_id)
		caption = str(item)
		path = Path(await self._save(target_link, file_type))

		if file_type == "auto":
			file_type = path.suffix.lstrip(".").lower() or "txt"
			cache_key = FileCacheStore.make_key(kind, item_id, file_type)
			cached = self.cache.get_valid(cache_key)

		# 格式定下来后再算：只有 txt 会带分享按钮，也只有 txt 需要评分
		score = self._score(item, file_type)

		if cached:
			# 保存期间其他人已完成上传，直接复用其 file_id
			await self._discard(path)
			return DownloadArtifact(
				kind=kind,
				item_id=item_id,
				file_type=file_type,
				target_link=target_link,
				caption=caption,
				cache_key=cache_key,
				file_id=cached.file_id,
				filename=cached.file_name or path.name,
				cleanup=False,
				from_cache=True,
				author_id=str(cached.author_id or ""),
				author_name=str(cached.author_name or ""),
				tags=tuple(cached.tags or ()),
				score=score,
			)

		return DownloadArtifact(
			kind=kind,
			item_id=item_id,
			file_type=file_type,
			target_link=target_link,
			caption=caption,
			cache_key=cache_key,
			path=path,
			filename=path.name,
			cleanup=True,
			author_id=str(getattr(item, "author_id", "") or ""),
			author_name=str(getattr(item, "author_name", "") or ""),
			tags=tuple(getattr(item, "tags", None) or ()),
			score=score,
		)


	def has_cached_author_pack(self, link: str) -> bool:
		"""作者整包是否已有可复用缓存。只查本地，不抓网络。"""
		item_id = get_id(link)
		if not item_id:
			return False
		cache_key = FileCacheStore.make_key("author", item_id, "zip")
		return self.cache.get_valid(cache_key) is not None


	def has_cached_series_zip(self, link: str) -> bool:
		"""系列 zip 是否已有可复用缓存。只查本地，不抓网络。

		按钮若带的是单篇链接，系列 ID 不在链接里，这里视为未命中。
		后台任务里的 ``deliver`` 会再解析；真有缓存时很快就能发出。
		"""
		source = self._resolve_source(link)
		if source is None or not source.is_series_link(link):
			return False
		item_id = get_id(link)
		if not item_id:
			return False
		cache_key = FileCacheStore.make_key("series", item_id, "zip")
		return self.cache.get_valid(cache_key) is not None


	def reserve_author_quota(self, user_id: str | int) -> None:
		"""扣一次当日作者配额；不够抛 DownloadQuotaExceededError。"""
		is_member = self._is_member(user_id)
		if not self.quotas.consume(user_id, is_member=is_member):
			raise self._quota_exceeded(user_id, is_member=is_member)


	def refund_author_quota(self, user_id: str | int | None) -> None:
		"""归还一次作者配额。无记录或已是 0 时不写盘。"""
		self._refund_quota(user_id)


	def _quota_exceeded(
		self, user_id: str | int, *, is_member: bool,
	) -> DownloadQuotaExceededError:
		snapshot = self.quotas.status(user_id, is_member=is_member)
		return DownloadQuotaExceededError(
			used=int(snapshot.used or 0),
			limit=int(snapshot.limit or 0),
			base_limit=self.quotas.daily_limit,
			share_bonus=self.quotas.share_bonus,
			max_limit=self.quotas.max_limit,
			is_member=is_member,
			member_bonus=self.quotas.member_bonus,
			member_max_limit=self.quotas.member_max_limit,
		)


	async def deliver(
		self,
		action: str,
		link: str,
		*,
		upload: UploadCallback,
		user_id: str | int | None = None,
		quota_reserved: bool = False,
	) -> DownloadOutcome:
		"""准备产物 -> 发给用户 -> 写 file_id/本地路径缓存 -> 本地文件延迟删除。

		WebDAV 不在下载阶段上传：用户确认分享到正式频道或中转 cfy 放行后再归档。
		下载作者（kind=author）按 TG 用户扣当日配额（见 storage/download_quotas.py）；
		user_id 为空时（内部调用 / 测试）不扣配额。
		``quota_reserved=True`` 表示调用方已经扣过，这里失败时仍会归还，不会再扣一次。
		"""
		# 锁覆盖「准备 + 上传」：并发的同一链接会等第一个上传完，
		# 然后直接命中它写下的 file_id 缓存，不再重复抓取、落盘和上传。
		async with _exclusive(link):
			return await self._deliver(
				action, link, upload=upload, user_id=user_id,
				quota_reserved=quota_reserved)


	async def _deliver(
		self,
		action: str,
		link: str,
		*,
		upload: UploadCallback,
		user_id: str | int | None = None,
		quota_reserved: bool = False,
	) -> DownloadOutcome:
		kind = self._ACTIONS.get(action, (None, ""))[0]
		owns_quota = False
		try:
			if kind == "author" and user_id is not None:
				if not quota_reserved:
					self.reserve_author_quota(user_id)
				owns_quota = True
			prepared = await self.prepare(action, link, user_id=user_id)
			if isinstance(prepared, FormatChoice):
				if owns_quota:
					self._refund_quota(user_id)
					owns_quota = False
				return DownloadOutcome(format_choice_link=prepared.link)

			artifact = prepared
			local_path = str(artifact.path) if artifact.path is not None else ""
			try:
				file_id = await upload(artifact)
				# 首次下载：file_id 可能为空，本地路径仍要进缓存，否则马上点分享会失效。
				if not artifact.from_cache and (file_id or local_path):
					self.cache.set(
						artifact.cache_key,
						file_id or "",
						file_name=artifact.filename or "",
						caption=artifact.caption,
						link=artifact.target_link,
						author_id=artifact.author_id,
						author_name=artifact.author_name,
						score=artifact.score,
						tags=artifact.tags,
						local_path=local_path,
					)
				elif artifact.from_cache and file_id and not artifact.file_id:
					self.cache.update_file_id(artifact.cache_key, file_id)
			finally:
				# 按 LOCAL_FILE_KEEP_SECONDS 延迟删除本地产物（用户分享 / 拒绝时会提前删）
				if artifact.cleanup and artifact.path is not None:
					self._schedule_discard(
						artifact.path, artifact.cache_key, LOCAL_FILE_KEEP_SECONDS)
			if owns_quota:
				# 文件已经交给用户：留下扣次，清掉未完成标记。
				# 进程若在这之前被杀掉，启动时会把这笔当天扣次退回。
				self.quotas.complete(user_id or "")
			return DownloadOutcome(artifact=artifact)
		except BaseException:
			# 抓取 / 落盘 / 上传失败，以及任务被取消，都不该占用当天额度
			if owns_quota:
				self._refund_quota(user_id)
			raise


	def _refund_quota(self, user_id: str | int | None) -> None:
		try:
			self.quotas.refund(user_id or "")
		except Exception:
			logger.exception("归还下载作者配额失败 user=%s", user_id)

	def _schedule_discard(
		self, path: Path, cache_key: str, delay_seconds: float,
	) -> None:
		"""到期后删本地工作目录，并清掉缓存里的 local_path。

		无运行中的事件循环时（极少数同步路径）不删：留给进程启动
		``clear_work_root`` 扫掉残留。
		"""
		async def _run() -> None:
			try:
				if delay_seconds > 0:
					await asyncio.sleep(delay_seconds)
				await self._discard(path)
			except Exception:
				logger.exception("延迟删除本地文件失败 %s", path)
			finally:
				try:
					self.cache.clear_local_path(cache_key)
				except Exception:
					logger.exception("清理缓存 local_path 失败 %s", cache_key)

		try:
			loop = asyncio.get_running_loop()
		except RuntimeError:
			logger.warning(
				"无运行中的事件循环，跳过延迟删除 %s（启动时 clear_work_root 会清）",
				path)
			return
		loop.create_task(_run())


	def _ensure_allowed(
		self, author_id: str, author_name: str, *,
		author_link: bool, user_id: str | int | None,
	) -> None:
		"""每次真正交付前按当前名单复查，菜单展示时的判定可能已过期。"""
		access = self._access(
			author_id, author_name,
			skip_furry_list=self._member_author_link(author_link, user_id),
		)
		if access.status != "allowed":
			raise DownloadForbiddenError(access)


	def _find_cached(self, kind: str, item_id: str) -> list[tuple[str, str, JsonDict]]:
		"""查找有效缓存，返回 [(file_type, cache_key, cached), ...]。"""
		hits: list[tuple[str, str, JsonDict]] = []
		for candidate in self.AUTO_CANDIDATES:
			cache_key = FileCacheStore.make_key(kind, item_id, candidate)
			cached = self.cache.get_valid(cache_key)
			if cached:
				hits.append((candidate, cache_key, cached))
		return hits
