"""分享业务：冷却、并发去重、缓存校验、兽人判定、频道选择、caption、上传与记录。

Telegram 相关部分留在 handlers：
  - 本模块不 import telegram；
  - 上传通过 `share(..., upload=...)` 注入；
  - handler 只负责解析 callback、渲染状态文案。

分流规则：
  - 标签命中 `Furry`（下载时写进缓存，见 `FURRY_TAG`）→ 正式频道（`channels()`，按评分决定范围）；
  - 标签信息不足 → `TRANSIT_CHANNEL` 中转频道，等管理员人工核验。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Awaitable, Callable, Literal

from config import (
	FURRY_NOVELS,
	FURRY_READING,
	FURRY_READING_NEW_GROUP,
	SHARE_MODE,
	SHARE_SCORE_THRESHOLD,
	TEST_CHANNEL,
	TEST_GROUP,
	TRANSIT_CHANNEL,
)
from policy.author import AuthorPolicy
from storage.file_cache import FileCacheStore, get_file_cache
from storage.share_records import ShareRecordStore, get_share_records
from utils.json import JsonDict


logger = logging.getLogger(__name__)

ShareStatus = Literal[
	"shared", "inflight", "cooldown", "cache_missing", "no_channel", "forbidden",
	# 所有频道都发送失败
	"failed",
]

# 未确认兽人小说时挂在频道 caption 顶部：中转频道管理员据此判断要不要放行
TRANSIT_NOTICE = "⚠️ 待核验：标签未命中 #Furry，先转中转频道，确认后再发正式频道"

# 作品级兽人判定只认这一个规范标签：`Novel/Series/Author.__post_init__` 已经用
# `canonicalize_tags()` 把「兽人」「ケモノ」「Bear」等写法归一（species 子类的
# parents 闭包也会带上 Furry），所以这里直接看值即可，不再重复跑词表。
FURRY_TAG = "Furry"


@dataclass(frozen=True)
class ShareRequest:
	kind: str
	item_id: str
	file_type: str = "txt"
	public: bool = True
	user_id: int | None = None
	user_name: str = ""
	# 作者优先取请求里的，其次取 file_id 缓存（下载时写入）
	author_id: str = ""
	author_name: str = ""
	# 评分决定正式期的频道范围；None 表示还没评分，按低分处理
	score: float | None = None


@dataclass(frozen=True)
class ShareArtifact:
	kind: str
	item_id: str
	file_type: str
	cache_key: str
	file_id: str
	filename: str
	channels: tuple[str, ...]
	caption: str
	public: bool
	# 作品链接：分享到频道后「添加本文至书架」按钮要用
	link: str = ""
	# WebDAV 临时区路径：分享成功后 MOVE 到长期区（为空说明下载时没归档）
	remote_path: str = ""
	# 本地源文件：无 file_id 时分享直接上传；延迟删除前仍可用
	local_path: str = ""
	# True = 这次发的是中转频道；handler 据此挂核验键盘（cfy / cfn）
	transit: bool = False


@dataclass(frozen=True)
class ShareResult:
	status: ShareStatus
	messages: tuple[JsonDict, ...] = ()
	share_count: int = 0
	remaining_seconds: float = 0.0
	channels: tuple[str, ...] = ()
	# 发送失败的频道：部分成功时 status 仍为 shared（不含群组）
	failed_channels: tuple[str, ...] = ()
	# 群组发送失败：回执只说频道，不暴露群 id
	group_failed: bool = False
	artifact: ShareArtifact | None = None
	# forbidden 时给展示层用
	author_status: str = ""
	author_name: str = ""
	# 本次分流用的评分；None 表示未评分，按低分处理
	score: float | None = None
	# True = 本次发的是中转频道（标签未确认兽人小说），文案要按核验提示渲染
	transit: bool = False


# 上传适配器：把产物发到一个频道，返回 message_id；失败抛异常
ShareUploadCallback = Callable[[ShareArtifact, str], Awaitable[int]]


# 正在发送中的作品 key，避免并发点击造成重复分享
_inflight: set[str] = set()


class ShareService:
	"""分享用例的统一入口。"""

	def __init__(
		self,
		cache: FileCacheStore | None = None,
		*,
		records: ShareRecordStore | None = None,
		channels: tuple[str, ...] | None = None,
		group: str | None = None,
		support_text: str | None = None,
		mode: str | None = None,
		score_threshold: float | None = None,
		policy: AuthorPolicy | None = None,
	) -> None:
		self._cache = cache
		self._policy = policy
		self._records = records
		self._channels = channels
		self._group = group
		self._support_text = support_text
		self._mode = mode
		self._score_threshold = score_threshold


	@property
	def cache(self) -> FileCacheStore:
		if self._cache is None:
			self._cache = get_file_cache()
		return self._cache


	@property
	def records(self) -> ShareRecordStore:
		if self._records is None:
			self._records = get_share_records()
		return self._records


	@property
	def policy(self) -> AuthorPolicy:
		if self._policy is None:
			self._policy = AuthorPolicy()
		return self._policy


	@property
	def mode(self) -> str:
		if self._mode is None:
			self._mode = SHARE_MODE
		return self._mode


	@property
	def score_threshold(self) -> float:
		if self._score_threshold is None:
			self._score_threshold = SHARE_SCORE_THRESHOLD
		return self._score_threshold


	@property
	def group(self) -> str:
		"""分享附带的群组：`test` 用 `TEST_GROUP`，`prod` 用 `FURRY_READING_NEW_GROUP`。"""
		if self._group is None:
			self._group = TEST_GROUP if self.mode != "prod" else FURRY_READING_NEW_GROUP
		return self._group


	def with_group(self, channels: tuple[str, ...]) -> tuple[str, ...]:
		"""频道 + 群组：空值跳过，重复 chat_id 只保留一次。"""
		return tuple(dict.fromkeys(
			chat_id for chat_id in (*channels, self.group) if chat_id))


	def send_targets(self, score: float | None = None) -> tuple[str, ...]:
		"""用户分享的实际发送目标：正式频道 + 群组（中转内容不走这里）。"""
		return self.with_group(self.channels(score))


	def novels_channels(self) -> tuple[str, ...]:
		"""兽人小说频道 + 群组；`cfy` 放行与低分分享共用。"""
		if not FURRY_NOVELS:
			return ()
		return self.with_group((FURRY_NOVELS,))


	def channels(self, score: float | None = None) -> tuple[str, ...]:
		"""本次分享的目标频道（只含频道，不含群组；群组见 `send_targets()`）。

		test：只发测试频道；
		prod：高分（score >= 阈值）发兽人阅读 + 兽人小说，低分 / 未评分只发兽人小说。
		"""
		if self._channels is not None:
			return self._channels
		if self.mode == "prod":
			if score is not None and score >= self.score_threshold:
				candidates = (FURRY_READING, FURRY_NOVELS)
			else:
				candidates = (FURRY_NOVELS,)
		else:
			candidates = (TEST_CHANNEL,)
		return tuple(chat_id for chat_id in candidates if chat_id)


	def transit_channels(self) -> tuple[str, ...]:
		"""标签未确认兽人小说时的目标：中转频道，等管理员人工核验。"""
		return (TRANSIT_CHANNEL,) if TRANSIT_CHANNEL else ()


	@property
	def support_text(self) -> str:
		if self._support_text is None:
			self._support_text = FURRY_READING
		return self._support_text


	async def share(
		self,
		request: ShareRequest,
		*,
		upload: ShareUploadCallback,
	) -> ShareResult:
		"""校验并发 / 缓存 / 权限 / 冷却 / 频道 -> 逐频道发送 -> 记录发送成功的频道。

		单个频道失败不影响其他频道；只要有一个频道成功，就记录并进入冷却，
		避免用户重试时把已成功的频道再发一遍。
		"""
		share_key = ShareRecordStore.make_key(request.kind, request.item_id)
		if share_key in _inflight:
			return ShareResult(
				"inflight", channels=self.channels(request.score))

		# 检查与发送之间有 await（上传），整段都要占住，避免连点重复发送
		_inflight.add(share_key)
		try:
			return await self._share(request, share_key, upload)
		finally:
			_inflight.discard(share_key)


	async def _share(
		self,
		request: ShareRequest,
		share_key: str,
		upload: ShareUploadCallback,
	) -> ShareResult:
		# 先查缓存：作者 id / 评分 / 标签都在缓存里，
		# 冷却按作者查，频道按「是否兽人小说 + 评分」选
		cache_key = FileCacheStore.make_key(
			request.kind, request.item_id, request.file_type)
		cached = self.cache.get_valid(cache_key)
		if not cached:
			return ShareResult(
				"cache_missing", channels=self.channels(request.score))

		score = request.score if request.score is not None else cached.score

		# 缓存由下载时写入：link / 作者 / 标签 / 评分都在里面
		link = str(cached.link or "")
		author_id = str(request.author_id or cached.author_id or "")
		author_name = str(request.author_name or cached.author_name or "")
		tags = tuple(cached.tags or ())

		# 作品级判定：命中 Furry 才发正式频道，其余转中转频道人工核验
		transit = FURRY_TAG not in tags
		if transit:
			channels = self.transit_channels()
			send_targets = channels
		else:
			# 频道交给回执展示，群组只作为发送目标（不暴露群 id）
			channels = self.channels(score)
			send_targets = self.with_group(channels)

		decision = self.policy.check(author_id, author_name)
		if not decision.can_download:
			return ShareResult(
				"forbidden",
				channels=channels,
				author_status=decision.status,
				author_name=decision.author_name,
				score=score,
				transit=transit,
			)

		remaining = self.records.remaining(
			author_id, request.kind, request.item_id)
		if remaining > 0:
			return ShareResult(
				"cooldown",
				remaining_seconds=remaining,
				channels=channels,
				score=score,
				transit=transit,
			)

		if not channels:
			return ShareResult("no_channel", score=score, transit=transit)

		caption = self._build_caption(
			request, cached, score, furry=not transit)
		local_path = str(cached.local_path or "")
		artifact = ShareArtifact(
			kind=request.kind,
			item_id=request.item_id,
			file_type=request.file_type,
			cache_key=cache_key,
			file_id=str(cached.file_id or ""),
			filename=cached.file_name or "",
			channels=send_targets,
			caption=caption,
			public=request.public,
			link=link,
			remote_path=str(cached.remote_path or ""),
			local_path=local_path,
			transit=transit,
		)

		targets: list[tuple[str, int]] = []
		failed: list[str] = []
		for chat_id in send_targets:
			try:
				targets.append((chat_id, await upload(artifact, chat_id)))
			except Exception:
				logger.exception("分享失败 %s chat=%s", share_key, chat_id)
				failed.append(chat_id)

		official = set(channels)
		group = self.group
		failed_channels = tuple(chat for chat in failed if chat in official)
		# 群和频道配成同一个 chat_id 时按频道算，不重复报群组失败
		group_failed = bool(group) and group not in official and group in failed

		if not targets:
			return ShareResult(
				"failed", channels=channels, failed_channels=failed_channels,
				group_failed=group_failed, score=score, transit=transit)

		title = (cached.caption or "").splitlines()[0] if cached.caption else ""
		work = self.records.record(
			author_id=author_id,
			author_name=author_name,
			kind=request.kind,
			item_id=request.item_id,
			messages=targets,
			title=title,
			user_id=request.user_id,
			user_name=request.user_name,
		)
		logger.info(
			"分享记录 %s 消息 %s 条，累计 %s 次（%s）",
			share_key, len(targets), work.share_count,
			"中转频道" if transit else ("正式频道 + 群组" if group else "正式频道"),
		)
		return ShareResult(
			"shared",
			messages=tuple(
				JsonDict(chat_id=str(chat_id), message_id=message_id)
				for chat_id, message_id in targets
			),
			share_count=int(work.share_count or 0),
			# 回执只显示频道；群组消息仍在 targets / records 里，下架时能删到
			channels=tuple(chat_id for chat_id, _ in targets if chat_id in official),
			failed_channels=failed_channels,
			group_failed=group_failed,
			artifact=artifact,
			score=score,
			transit=transit,
		)


	def _build_caption(
		self,
		request: ShareRequest,
		cached: JsonDict,
		score: float,
		*,
		furry: bool = True,
	) -> str:
		"""频道文案：核验提示（仅中转）+ 作品信息 + 分享者 + 本次评分 + 支持作者。
		"""
		caption: list[str] = []
		if not furry:
			caption.extend([TRANSIT_NOTICE, ""])
		caption.extend([(cached.caption or "").strip(), ""])
		if request.public and request.user_name:
			caption.append(f"来自 {request.user_name} 的分享")
		else:
			caption.append("来自 匿名用户 的分享")
		caption.append(f"推荐指数：{float(score):g} (仅供参考)")
		caption.append(f"喜欢还请去源站收藏或评论，以支持作者 {self.support_text}")
		return "\n".join(caption)
