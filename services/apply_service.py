"""申请业务：链接解析、名单校验、重复待审、1 天 1 次冷却、写入申请记录、送审编排。

Telegram 相关部分留在 handlers：
  - 本模块不 import telegram；
  - 送中转通过 `submit(..., send_transit=...)` 注入；
  - handler 只负责文案、键盘和消息编辑。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Awaitable, Callable, Literal

from sources import (
	fetch as sources_fetch,
	fetch_author_latest as sources_fetch_author_latest,
)
from policy.author import AuthorPolicy
from services.review_service import ReviewResult, ReviewService
from services.tag_service import is_furry_tags
from storage import ListManager, get_lists
from storage.furry_request import FurryRequestStore, get_furry_requests
from utils.json import JsonDict
from utils.links import get_id


logger = logging.getLogger(__name__)

ApplyInspectionStatus = Literal[
	"needs_confirm", "pending", "cooldown", "blacklisted", "already_furry",
]
ApplySubmissionStatus = Literal[
	"submitted", "pending", "cooldown", "blacklisted", "already_furry",
	# 系列标签命中兽人标签：提交时已自动通过并写入兽人作者名单
	"auto_approved",
]


class ApplyError(Exception):
	"""申请相关错误的基类。"""


class ApplyInvalidLinkError(ApplyError):
	"""链接里解析不出作者 ID。"""


@dataclass(frozen=True)
class ApplyInspection:
	"""申请前的检查结果，handler 据此渲染提示或确认按钮。"""

	status: ApplyInspectionStatus
	author_id: str
	author_name: str
	link: str
	record: JsonDict | None = None
	# status == "cooldown" 时还要等多少秒（同一作者 1 天只能申请一次）
	remaining_seconds: float = 0.0
	# 作者全部系列的标签（去重后的来源写法，模型构造时已规范化为规范名）
	tags: tuple[str, ...] = ()
	# 系列标签不足以判断时，补充的最新 3 篇作品标签
	latest_tags: tuple[str, ...] = ()


@dataclass(frozen=True)
class ApplySubmission:
	"""提交结果；`transit_sent` 表示中转频道消息是否成功发出。"""

	status: ApplySubmissionStatus
	author_id: str
	author_name: str
	link: str
	record: JsonDict | None = None
	transit_sent: bool = False
	# status == "cooldown" 时还要等多少秒
	remaining_seconds: float = 0.0
	# 自动核验实际使用的标签（系列标签 + 必要时的最新作品标签）
	tags: tuple[str, ...] = ()
	# 系列标签未命中时补抓的最新 3 篇作品标签；没走回退时为空
	latest_tags: tuple[str, ...] = ()
	# status == "auto_approved" 时有值：自动核验的 ReviewResult
	review: ReviewResult | None = None


# (申请记录, 自动核验结果)。review 为空 = 未命中兽人标签，按原文案发核验卡片；
# review.status == "approved" = 已自动通过，发审核回执（审核人由 handler 渲染成 Bot）。
TransitCallback = Callable[[JsonDict, ReviewResult | None], Awaitable[bool]]


class ApplyService:
	"""申请用例的统一入口。"""

	def __init__(
		self,
		furry_requests: FurryRequestStore | None = None,
		*,
		list_manager: ListManager | None = None,
		policy: AuthorPolicy | None = None,
		review_service: ReviewService | None = None,
		fetch_fn: Callable[[str], Awaitable[object]] | None = None,
		latest_fetch_fn: Callable[[str], Awaitable[object | None]] | None = None,
	) -> None:
		self._furry_requests = furry_requests
		self._list_manager = list_manager
		self._policy = policy
		self._review_service = review_service
		self._fetch = fetch_fn or sources_fetch
		self._fetch_latest = latest_fetch_fn or sources_fetch_author_latest


	@property
	def furry_requests(self) -> FurryRequestStore:
		if self._furry_requests is None:
			self._furry_requests = get_furry_requests()
		return self._furry_requests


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
	def review_service(self) -> ReviewService:
		"""自动核验走和人工核验同一套审核用例（状态、名单、回滚都复用）。"""
		if self._review_service is None:
			self._review_service = ReviewService(
				furry_requests=self.furry_requests,
				list_manager=self.list_manager,
			)
		return self._review_service


	def pending_records(self) -> list[JsonDict]:
		"""返回所有待审核申请，供 `/review` 重推使用。"""
		return [
			record for record in self.furry_requests.records().values()
			if str(record.status or "") == FurryRequestStore.STATUS_PENDING
		]


	async def inspect(self, link: str) -> ApplyInspection:
		"""检查作者是否可申请，并返回申请所需信息。"""
		author_id = self._author_id(link)
		blocked = self._blocked(link, author_id)
		if blocked is not None:
			return blocked

		record = self.furry_requests.get(author_id)
		if record and str(record.status or "") == FurryRequestStore.STATUS_PENDING:
			return ApplyInspection(
				status="pending",
				author_id=author_id,
				author_name=str(record.author_name or author_id),
				link=link,
				record=record,
			)

		remaining = self.furry_requests.apply_remaining(author_id)
		if remaining > 0:
			return ApplyInspection(
				status="cooldown",
				author_id=author_id,
				author_name=str((record.author_name if record else "") or author_id),
				link=link,
				record=record,
				remaining_seconds=remaining,
			)

		author = await self._fetch(link)
		name = str(getattr(author, "author_name", "") or author_id)
		# Pixiv 的 fetch_author 已经请求过 profile/all，系列标签就在同一个响应里；
		# 这里直接复用，不额外发一次网络请求。
		tags = tuple(
			str(tag) for tag in (getattr(author, "tags", ()) or ())
			if str(tag).strip()
		)
		return ApplyInspection(
			status="needs_confirm",
			author_id=author_id,
			author_name=name,
			link=link,
			tags=tags,
		)


	async def _latest_tags(self, link: str) -> tuple[str, ...]:
		"""系列标签未命中时，补抓作者最新作品标签；失败按空处理，转人工。

		Pixiv 的 `works/latest` 解析后放在 `Author.tags`（最后 3 篇作品的标签）；
		没有该接口的来源返回 None，不额外请求。
		"""
		try:
			author = await self._fetch_latest(link)
		except Exception:
			logger.warning("申请 %s 获取最新作品失败，转人工核验", link, exc_info=True)
			return ()
		if author is None:
			return ()
		return tuple(
			str(tag) for tag in (getattr(author, "tags", ()) or ())
			if str(tag).strip()
		)


	async def submit(
		self,
		link: str,
		*,
		user_id: str | int,
		user_name: str,
		send_transit: TransitCallback | None = None,
		auto_reviewer_id: str | int | None = None,
		auto_reviewer_name: str = "",
	) -> ApplySubmission:
		"""检查 -> 写入申请记录 -> 自动核验 / 送中转，返回提交结果。

		作者系列标签命中兽人标签时直接调用 `ReviewService` 通过并写名单；
		未命中（或自动核验失败）时保持 pending，由中转频道管理员人工核验。
		"""
		inspection = await self.inspect(link)
		if inspection.status != "needs_confirm":
			return ApplySubmission(
				status=inspection.status,
				author_id=inspection.author_id,
				author_name=inspection.author_name,
				link=link,
				record=inspection.record,
				remaining_seconds=inspection.remaining_seconds,
			)

		# inspect 与 submit 之间可能被其他用户抢先提交，再确认一次
		record = self.furry_requests.get(inspection.author_id)
		if record and str(record.status or "") == FurryRequestStore.STATUS_PENDING:
			return ApplySubmission(
				status="pending",
				author_id=inspection.author_id,
				author_name=str(record.author_name or inspection.author_id),
				link=link,
				record=record,
			)

		# 冷却同理：1 天内已经有人提过，就不再写记录、不再送中转
		remaining = self.furry_requests.apply_remaining(inspection.author_id)
		if remaining > 0:
			return ApplySubmission(
				status="cooldown",
				author_id=inspection.author_id,
				author_name=str(
					(record.author_name if record else "") or inspection.author_name),
				link=link,
				record=record,
				remaining_seconds=remaining,
			)

		record = self.furry_requests.submit(
			inspection.author_id,
			author_name=inspection.author_name,
			link=link,
			user_id=user_id,
			user_name=user_name,
		)
		logger.info(
			"收到兽人作者申请：%s=(%s) count=%s user=%s",
			record.author_name, record.author_id, record.count, record.user_id,
		)

		# 自动核验：先看 profile/all 的 novelSeries；未命中再补抓 works/latest
		# 最后 3 篇作品的标签。核验与人工审核共用 ReviewService，状态 / 名单 /
		# 失败回滚行为一致。
		tags = inspection.tags
		latest_tags: tuple[str, ...] = ()
		if not is_furry_tags(tags):
			latest_tags = await self._latest_tags(link)
			if latest_tags:
				tags = tuple(dict.fromkeys((*tags, *latest_tags)))
			logger.info(
				"申请 %s 系列标签未命中：series=%s latest=%s",
				inspection.author_id, list(inspection.tags), list(latest_tags),
			)

		status: ApplySubmissionStatus = "submitted"
		review: ReviewResult | None = None
		if is_furry_tags(tags):
			try:
				review = self.review_service.review(
					inspection.author_id,
					"approve",
					reviewer_id=auto_reviewer_id,
					reviewer_name=auto_reviewer_name,
				)
			except Exception:
				# 名单写盘失败时 ReviewService 已把状态回滚为 pending，转人工核验
				logger.exception(
					"申请 %s 自动核验失败，转人工核验", inspection.author_id)
			else:
				if review.status == "approved" or (
					review.status == "already_processed"
					and review.previous_status == FurryRequestStore.STATUS_APPROVED
				):
					status = "auto_approved"
					record = (
						review.record
						or self.furry_requests.get(inspection.author_id)
						or record
					)
				elif review.status == "blacklisted":
					status = "blacklisted"
					record = review.record or record
				logger.info(
					"申请 %s 自动核验：tags=%s result=%s",
					inspection.author_id, list(tags), review.status,
				)

		transit_sent = False
		# 自动通过时发审核回执；未命中时发原有核验卡片，交给管理员处理。
		# 作者在黑名单时不发（审核结果已经是拒绝，管理员无需再操作）。
		if send_transit is not None and status in ("submitted", "auto_approved"):
			try:
				transit_sent = bool(await send_transit(record, review))
			except Exception:
				logger.exception("申请 %s 送中转失败", record.author_id)

		return ApplySubmission(
			status=status,
			author_id=inspection.author_id,
			author_name=str(record.author_name or inspection.author_name),
			link=link,
			record=record,
			transit_sent=transit_sent,
			tags=tags,
			latest_tags=latest_tags,
			review=review,
		)


	def _author_id(self, link: str) -> str:
		author_id = get_id(link)
		if not author_id:
			raise ApplyInvalidLinkError("无法从链接中解析作者 ID。")
		return author_id


	def _blocked(self, link: str, author_id: str) -> ApplyInspection | None:
		"""黑名单禁止申请；已在兽人作者名单则无需申请。"""
		decision = self.policy.check(author_id)
		if decision.status == "blacklisted":
			return ApplyInspection(
				"blacklisted", decision.author_id, decision.author_name, link)
		if decision.status == "furry":
			return ApplyInspection(
				"already_furry", decision.author_id, decision.author_name, link)
		return None
