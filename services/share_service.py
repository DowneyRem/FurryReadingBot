"""分享业务：冷却、并发去重、缓存校验、兽人判定、频道选择、caption、上传与记录。

Telegram 相关部分留在 handlers：
  - 本模块不 import telegram；
  - 上传通过 `share(..., upload=...)` 注入；
  - handler 只负责解析 callback、渲染状态文案。

分流规则：
  - 规范化标签命中 `Furry`，或未识别标签里兽人种族别名出现至少两次
    （下载时写进缓存，判定见 `sources.tags.is_furry`）
    → 正式频道（`targets()`，按模式与评分决定频道与群组）；
  - 标签仍判断不了，且本地 txt 还在：用正文小词表再扫一遍
    （`policy.content.body_suggests_furry`）。某个词在开头两段里都出现
    才视为兽人小说。收颜色前缀、「兽 / 人 / 族」、「身 / 爪 / 根 / 棒 / 穴」
    和两个字以上的动物名。单字和「头 / 吻 / 尾 / 蹄」不参与。zip 不参与分享，不扫；
  - 标签和正文都不够、本地文件已删、或词表不可用 → `TRANSIT_CHANNEL`，
    等管理员人工核验。不做大模型识别。

群组规则（`targets()`）：
  - `prod`：仅当目标频道包含 `FURRY_READING` 时附带 `FURRY_READING_NEW_GROUP`；
  - `test`：固定附带 `TEST_GROUP`。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from pathlib import Path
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
from policy.content import BODY_SCAN_CHARS, body_suggests_furry
from services import packaging
from sources import resolve_source
from sources.tags import is_furry
from storage.download_quotas import DownloadQuotaStore, get_download_quotas
from storage.file_cache import FileCacheStore, get_file_cache
from storage.members import MemberStore, get_members
from storage.share_records import ShareRecordStore, get_share_records
from utils.json import JsonDict
from utils.links import get_id


logger = logging.getLogger(__name__)

ShareStatus = Literal[
	"shared", "inflight", "cooldown", "cache_missing", "no_channel", "forbidden",
	# 所有频道都发送失败
	"failed",
]
TransitApproveStatus = Literal[
	"approved", "invalid_link", "cache_missing", "forbidden", "no_channel", "failed",
]

# 未确认兽人小说时挂在频道 caption 顶部：中转频道管理员据此判断要不要放行
TRANSIT_NOTICE = "⚠️ 待核验：标签未命中 #Furry，先转中转频道，确认后再发正式频道"
# 正文只扫单个 txt 的开头。后文多半是角色名字，再往下读几乎不增加召回。


def official_caption(caption: str) -> str:
	"""去掉中转 caption 顶部的「待核验」提示，得到正式频道用的文案。"""
	text = (caption or "").strip()
	if text.startswith(TRANSIT_NOTICE):
		text = text[len(TRANSIT_NOTICE):].lstrip("\n")
	return text


def resolve_work(link: str) -> tuple[str, str] | None:
	"""作品链接 → (kind, item_id)；来源不认识 / 解析不出 id 时返回 None。"""
	source = resolve_source(link)
	if source is None:
		return None
	if source.is_series_link(link):
		kind = "series"
	elif source.is_novel_link(link):
		kind = "novel"
	elif source.is_author_link(link):
		kind = "author"
	else:
		return None
	item_id = get_id(link)
	return (kind, item_id) if item_id else None

# 作品级判定统一走 `sources.tags.is_furry()`：先认规范标签 #Furry，不按 group 判断。
# Human / NonHuman / DemiHuman 同属 species 组但不是兽人，不会命中；
# Bear / Cat / Dragon 等子类通过词表 parents 闭包带上 Furry，同样命中。
# 仍无法判断时，种族别名子串（龙 ⊂ 火龙 / 灭尽龙）合计至少两次也视为兽人。
# 标签还是判断不了，才读本地正文，走 policy.content 的小词表。


def _local_body_is_furry(local_path: str) -> bool:
	"""本地 txt 是否达到兽人词频。zip、目录、读不到的路径都当没有。"""
	if not local_path:
		return False
	path = Path(local_path)
	try:
		if not path.is_file() or path.suffix.lower() != ".txt":
			return False
		data = path.read_bytes()[: BODY_SCAN_CHARS * 4]
		text = data.decode("utf-8", errors="replace")[:BODY_SCAN_CHARS]
	except Exception:
		logger.warning("正文兽人词表扫描失败，改走中转", exc_info=True)
		return False
	if not text:
		return False
	return body_suggests_furry(text)


@dataclass(frozen=True)
class ShareRequest:
	kind: str
	item_id: str
	file_type: str = "txt"
	public: bool = True
	user_id: int | None = None
	user_name: str = ""
	# 评分决定正式期的频道范围；None 表示还没评分，按低分处理
	score: float | None = None


@dataclass(frozen=True)
class ShareArtifact:
	item_id: str
	file_type: str
	cache_key: str
	file_id: str
	filename: str
	caption: str
	# 作品链接：分享到频道后「添加本文至书架」按钮要用
	link: str = ""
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


@dataclass(frozen=True)
class ShareTargets:
	"""一次分享的频道与发送目标。

	- `channels`：正式频道（回执展示、失败归属，不含群组）；
	- `send`：实际发送的 chat_id（频道 + 按规则附带的群组）。
	"""
	channels: tuple[str, ...]
	send: tuple[str, ...]


# 上传适配器：把产物发到一个频道，返回 message_id 或 (message_id, file_id)；失败抛异常
ShareUploadOutcome = int | tuple[int, str]
ShareUploadCallback = Callable[[ShareArtifact, str], Awaitable[ShareUploadOutcome]]


@dataclass(frozen=True)
class TransitApproveResult:
	"""中转频道放行结果；handler 据此决定回执与后续归档。"""

	status: TransitApproveStatus
	artifact: ShareArtifact | None = None
	partial_failed: bool = False
	failed_channels: tuple[str, ...] = ()


@dataclass(frozen=True)
class TransitRejectResult:
	"""中转频道拒绝结果；handler 据此调度本地清理。"""

	cache_key: str = ""
	local_path: str = ""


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
		quotas: DownloadQuotaStore | None = None,
		members: MemberStore | None = None,
	) -> None:
		self._cache = cache
		self._policy = policy
		self._records = records
		self._channels = channels
		self._group = group
		self._support_text = support_text
		self._mode = mode
		self._score_threshold = score_threshold
		self._quotas = quotas
		self._members = members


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
				"读取会员状态失败，按非会员计算分享奖励上限 user=%s",
				user_id, exc_info=True)
			return False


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


	def targets(self, score: float | None = None) -> ShareTargets:
		"""本次分享的频道与发送目标（包含按规则附带的群组）。

		test：TEST_CHANNEL，附带 TEST_GROUP；
		prod 高分：FURRY_READING + FURRY_NOVELS，附带 FURRY_READING_NEW_GROUP；
		prod 低分 / 未评分：FURRY_NOVELS，不带群组。
		"""
		# 正式频道：注入 `channels=` 时直接用它
		if self._channels is not None:
			channels = self._channels
		elif self.mode == "prod":
			if score is not None and score >= self.score_threshold:
				channels = tuple(c for c in (FURRY_READING, FURRY_NOVELS) if c)
			else:
				channels = tuple(c for c in (FURRY_NOVELS,) if c)
		else:
			channels = tuple(c for c in (TEST_CHANNEL,) if c)
		if not channels:
			return ShareTargets(channels=(), send=())

		# 群组：按模式 / 频道直接分支，构造注入 group= 优先
		if self.mode == "prod" and FURRY_READING not in channels:
			# prod 低分 / 未评分：只发 FURRY_NOVELS，不带群组
			group = ""
		elif self._group is not None:
			group = self._group
		elif self.mode == "prod":
			# prod 只有发 FURRY_READING 时才附带
			group = FURRY_READING_NEW_GROUP
		else:
			# test：固定附带 TEST_GROUP
			group = TEST_GROUP
		return ShareTargets(
			channels=channels,
			send=tuple(dict.fromkeys(
				chat_id for chat_id in (*channels, group) if chat_id)))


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
				"inflight", channels=self.targets(request.score).channels)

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
				"cache_missing", channels=self.targets(request.score).channels)

		score = request.score if request.score is not None else cached.score

		# 缓存由下载时写入：link / 作者 / 标签 / 评分都在里面
		link = str(cached.link or "")
		author_id = str(cached.author_id or "")
		author_name = str(cached.author_name or "")
		tags = tuple(cached.tags or ())

		# 作品级判定：命中 Furry，或这一部小说的种族别名子串够次数，才发正式频道。
		# 子串补判只看当前作品的标签，不用于把多部作品标签合在一起的作者申请。
		# 标签仍判断不了时，再用本地正文的小词表补一次。文件已删就维持中转。
		transit = not is_furry(tags, count_race_substrings=True)
		if transit and _local_body_is_furry(str(cached.local_path or "")):
			transit = False
		if transit:
			# 中转内容只发中转频道，不发群组
			channels = (TRANSIT_CHANNEL,) if TRANSIT_CHANNEL else ()
			send_targets = channels
		else:
			# 频道交给回执展示，群组只作为发送目标（不暴露群 id）
			plan = self.targets(score)
			channels = plan.channels
			send_targets = plan.send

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
			item_id=request.item_id,
			file_type=request.file_type,
			cache_key=cache_key,
			file_id=str(cached.file_id or ""),
			filename=cached.file_name or "",
			caption=caption,
			link=link,
			local_path=local_path,
			transit=transit,
		)

		targets, failed, artifact = await self._send_targets(
			send_targets, artifact, upload, label=share_key)

		official = set(channels)
		# 实际多发的 chat_id 就是群组：prod 低分 / 中转不附带群组
		group = next((chat for chat in send_targets if chat not in official), "")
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
		# 公开分享成功 → 当天「下载作者」额度按 AUTHOR_DOWNLOAD_SHARE_BONUS 增加（当日有效，封顶见配额存储）
		if request.public and request.user_id is not None:
			try:
				is_member = self._is_member(request.user_id)
				limit = self.quotas.add_share_bonus(
					request.user_id, is_member=is_member)
				logger.info(
					"公开分享奖励 #u%s 今日下载作者上限 %s 次（%s）",
					request.user_id, limit, "会员" if is_member else "非会员")
			except Exception:
				# 奖励写入失败不影响已经完成的频道分享
				logger.exception("公开分享奖励写入失败 #u%s", request.user_id)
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


	async def _send_targets(
		self,
		send_targets: tuple[str, ...],
		artifact: ShareArtifact,
		upload: ShareUploadCallback,
		*,
		label: str,
	) -> tuple[list[tuple[str, int]], list[str], ShareArtifact]:
		"""逐目标上传；若首次上传补回新 file_id，写回缓存并供后续目标复用。"""
		sent: list[tuple[str, int]] = []
		failed: list[str] = []
		current = artifact
		for chat_id in send_targets:
			try:
				outcome = await upload(current, chat_id)
			except Exception:
				logger.exception("分享失败 %s chat=%s", label, chat_id)
				failed.append(chat_id)
				continue
			if isinstance(outcome, tuple):
				message_id, uploaded_file_id = outcome
				if uploaded_file_id and not current.file_id:
					self.cache.update_file_id(current.cache_key, uploaded_file_id)
					current = replace(current, file_id=uploaded_file_id)
			else:
				message_id = int(outcome)
			sent.append((chat_id, int(message_id)))
		return sent, failed, current


	async def approve_transit(
		self,
		link: str,
		*,
		raw_caption: str = "",
		transit_chat_id: str | int | None = None,
		transit_message_id: int | None = None,
		upload: ShareUploadCallback,
	) -> TransitApproveResult:
		"""cfy：按当前分享目标规则放行中转作品，写正式记录并摘掉中转记录。"""
		work = resolve_work(link)
		if work is None:
			return TransitApproveResult("invalid_link")
		kind, item_id = work

		cache_key = FileCacheStore.make_key(kind, item_id, "txt")
		cached = self.cache.get_valid(cache_key)
		if not cached:
			return TransitApproveResult("cache_missing")

		author_id = str(cached.author_id or "")
		author_name = str(cached.author_name or "")
		if not self.policy.check(author_id, author_name).can_download:
			return TransitApproveResult("forbidden")

		send_targets = self.targets(cached.score).send
		if not send_targets:
			return TransitApproveResult("no_channel")

		caption = official_caption(raw_caption)
		artifact = ShareArtifact(
			item_id=item_id,
			file_type="txt",
			cache_key=cache_key,
			file_id=str(cached.file_id or ""),
			filename=str(cached.file_name or ""),
			caption=caption,
			link=str(cached.link or ""),
			local_path=str(cached.local_path or ""),
			transit=False,
		)
		sent, failed, final_artifact = await self._send_targets(
			send_targets, artifact, upload, label=f"{kind}:{item_id}")
		if not sent:
			return TransitApproveResult(
				"failed", failed_channels=tuple(failed))

		self.records.record(
			author_id=author_id,
			author_name=author_name,
			kind=kind,
			item_id=item_id,
			messages=sent,
			title=(caption.splitlines()[0] if caption else ""),
			count=False,
		)
		self._drop_transit_record(
			kind, item_id, author_id, transit_chat_id, transit_message_id)
		return TransitApproveResult(
			"approved",
			artifact=final_artifact,
			partial_failed=bool(failed),
			failed_channels=tuple(failed),
		)


	def reject_transit(
		self,
		link: str,
		*,
		transit_chat_id: str | int | None = None,
		transit_message_id: int | None = None,
	) -> TransitRejectResult:
		"""cfn：摘掉中转消息记录并返回本地待清理路径。"""
		work = resolve_work(link)
		if work is None:
			return TransitRejectResult()
		kind, item_id = work

		cache_key = FileCacheStore.make_key(kind, item_id, "txt")
		cached = self.cache.get_valid(cache_key)
		author_id = str(cached.author_id or "") if cached else ""
		self._drop_transit_record(
			kind, item_id, author_id, transit_chat_id, transit_message_id)
		return TransitRejectResult(
			cache_key=cache_key,
			local_path=str(cached.local_path or "") if cached else "",
		)


	def _drop_transit_record(
		self,
		kind: str,
		item_id: str,
		author_id: str,
		chat_id: str | int | None,
		message_id: int | None,
	) -> None:
		"""中转卡片即将删除：先把这条中转消息从分享记录里摘掉，避免下架时删空。"""
		if not author_id or not chat_id or not message_id:
			return
		self.records.remove_message(author_id, kind, item_id, chat_id, message_id)


	async def discard_local(self, cache_key: str, local_path: str = "") -> None:
		"""立刻删除本地源文件，并清掉缓存里的 local_path。"""
		path = local_path
		if not path:
			cached = self.cache.get_valid(cache_key)
			if cached is not None:
				path = str(cached.local_path or "")
		if path:
			try:
				await packaging.discard(Path(path))
			except Exception:
				logger.exception("删除本地文件失败 %s", path)
		try:
			self.cache.clear_local_path(cache_key)
		except Exception:
			logger.exception("清理缓存 local_path 失败 %s", cache_key)
