"""会员激活码命令：用户 `/redeem`，管理员 `/gencode`、`/revokecode`、`/grant`。

产品语义：

  - `/redeem <激活码>`：只在私聊可用（群里发码容易被别人抢注）；激活码绑定
    第一个激活的 TG 用户，之后再提交一律回「无效或已被使用」，不透露是谁用了；
  - `/gencode [月数] [数量]`：管理员按档位批量生成未使用码，一行一个方便直接粘到
    爱发电「自动随机回复」码池；不带参数查看各档位余量；
  - `/revokecode <激活码>`：管理员作废（泄露 / 退款）；已使用码只标记作废，
    不自动扣会员，回复里会带上绑定用户与到期时间提醒人工处理；
  - `/grant <用户ID> <月数>`：管理员手动加会员（与激活共用叠加规则）。

限流与一码一用都在 `services/membership_service.py`；这里只做参数解析、权限校验与文案。
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from telegram import Update
from telegram.ext import ContextTypes

from config import ACTIVATION_CODE_PLANS, ACTIVATION_MAX_BATCH
from handlers.telegram import transit_admin_policy
from handlers.telegram.admin import chat_type_name
from services.membership_service import (
	ACTIVATION_LIFETIME,
	ACTIVATION_RATE_LIMITED,
	GRANT_LIFETIME,
	GRANT_NO_MEMBERSHIP,
	REVOKE_ALREADY,
	REVOKE_NOT_FOUND,
	MembershipService,
)
from storage.activation_codes import (
	PLAN_LIFETIME,
	STATUS_USED,
	mask_code,
	normalize_code,
)
from utils.json import JsonDict
from utils.time import UTC_PLUS_8, format_remaining, parse_iso, plan_days


logger = logging.getLogger(__name__)

# 管理员手动加 / 减会员的月数上限（防止手滑多打几个 0）
MAX_GRANT_MONTHS = 600

PLAN_LABELS = {
	PLAN_LIFETIME: "永久卡",
	1: "月卡（1 个月）",
	3: "季卡（3 个月）",
	6: "半年卡（6 个月）",
	12: "年卡（12 个月）",
}

ADMIN_DENIED = "⚠️ 仅中转频道管理员可以管理激活码"
REDEEM_PRIVATE_ONLY = "⚠️ 请私聊 Bot 发送 /redeem（激活码会绑定第一个激活的人）"
REDEEM_USAGE = "用法：/redeem <激活码>"
REDEEM_INVALID = "❌ 激活码无效或已被使用"
REDEEM_RATE_LIMITED = "⏳ 尝试过于频繁，请 {wait} 后再试"
REDEEM_SUCCESS = "✅ 激活成功：{plan}\n会员到期时间：{expires}（UTC+8）"
REDEEM_SUCCESS_LIFETIME = "✅ 激活成功：永久卡\n会员有效期：永久（不过期）"
REDEEM_ALREADY_LIFETIME = "ℹ️ 你已经是永久会员，无需激活（该码未被消耗）"
NO_MEMBER = "ℹ️ 你当前没有有效会员"
MEMBER_ACTIVE = "✅ 会员有效期至：{expires}（UTC+8）"
LIFETIME_ACTIVE = "✅ 永久会员（永不过期）"

GENCODE_USAGE = "\n".join([
	"用法：/gencode <月数> [数量]",
	f"可用月数：{' / '.join(str(m) for m in ACTIVATION_CODE_PLANS)}"
	f"（{PLAN_LIFETIME} = 永久会员）",
	f"数量默认 1，单次最多 {ACTIVATION_MAX_BATCH}；不带参数查看码池余量",
])
GENCODE_TOO_MANY = f"⚠️ 单次最多生成 {ACTIVATION_MAX_BATCH} 个"
GENCODE_HEADER = (
	"✅ 已生成 {count} 个「{plan}」激活码\n"
	"以下每行一个，可直接粘贴到爱发电的自动随机回复：\n")
REVOKE_USAGE = "用法：/revokecode <激活码>"
REVOKE_NOT_FOUND_TEXT = "❌ 没有这个激活码"
REVOKE_ALREADY_TEXT = "ℹ️ 激活码 {code} 已经是作废状态"
REVOKE_DONE_TEXT = "✅ 已作废激活码 {code}"
REVOKE_USED_WARNING = (
	"⚠️ 该码已被用户 {user_id} 使用（{expires}），已标记作废；\n"
	"会员时长不会自动撤销，如需退款扣减请人工处理")
GRANT_USAGE = "\n".join([
	"用法：/grant <用户ID> <月数>",
	"月数可为负（扣除时长），例：/grant 123456789 -1 扣除 1 个月（30 天）",
	f"正数上限 {MAX_GRANT_MONTHS} 个月；永久会员不参与加减",
])
GRANT_DONE = "✅ 已给用户 {user_id} 增加 {duration}\n会员到期时间：{expires}（UTC+8）"
GRANT_REDUCED = "✅ 已给用户 {user_id} 扣除 {duration}\n会员到期时间：{expires}（UTC+8）"
GRANT_EXPIRED = "✅ 已给用户 {user_id} 扣除 {duration}\n该用户会员已到期"
GRANT_LIFETIME_TEXT = "⚠️ 用户 {user_id} 是永久会员，无需调整时长"
GRANT_NO_MEMBERSHIP_TEXT = "ℹ️ 用户 {user_id} 当前没有有效会员，无法减少时长"


def plan_label(months: int) -> str:
	"""档位文案：永久 / 已知档位带名称，其它按「N 个月」。"""
	return PLAN_LABELS.get(int(months), f"{months} 个月")


def grant_duration(months: int) -> str:
	"""`/grant` 文案里的时长：月数 + 折算天数（如「3 个月（91 天）」）。"""
	value = int(months)
	return f"{abs(value)} 个月（{abs(plan_days(value))} 天）"


def format_time(moment: datetime) -> str:
	"""按 UTC+8 展示时间，方便国内用户对账。"""
	return moment.astimezone(UTC_PLUS_8).strftime("%Y-%m-%d %H:%M")


def parse_int(value: Any) -> int | None:
	"""解析整数参数；不是整数返回 None。"""
	try:
		return int(str(value).strip())
	except (TypeError, ValueError):
		return None


def expiry_detail(record: Any) -> str:
	"""已使用码的到期描述：定时会员显示到期时间，永久码显示「永久会员」。"""
	expires = parse_iso(str(record.get("expires_at") or ""))
	if expires:
		return f"会员到期 {format_time(expires)}"
	if parse_int(record.get("plan_months")) == PLAN_LIFETIME:
		return "永久会员"
	return "到期时间未知"


def status_text(status: JsonDict, *, with_usage: bool = True) -> str:
	"""`/redeem` 不带参数时的会员状态提示。"""
	if status.lifetime:
		text = LIFETIME_ACTIVE
	elif not status.active:
		text = NO_MEMBER
	else:
		expires = parse_iso(str(status.expires_at or ""))
		text = MEMBER_ACTIVE.format(
			expires=format_time(expires) if expires else status.expires_at)
	return f"{text}\n{REDEEM_USAGE}" if with_usage else text


def stats_text(stats: dict[int, JsonDict]) -> str:
	"""各档位码池余量。"""
	lines = ["📦 激活码码池"]
	if not stats:
		lines.append("还没有生成过激活码")
	for months, bucket in stats.items():
		lines.append(
			f"{plan_label(months)}：未使用 {bucket.get('unused', 0)}"
			f" / 已使用 {bucket.get('used', 0)}"
			f" / 已作废 {bucket.get('revoked', 0)}")
	lines.extend(["", GENCODE_USAGE])
	return "\n".join(lines)


def batch_text(months: int, codes: list[str]) -> str:
	"""生成结果：抬头 + 一行一个激活码。"""
	header = GENCODE_HEADER.format(
		count=len(codes), plan=plan_label(months))
	return header + "\n".join(codes)


async def _require_admin(
		update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
	"""管理员校验（中转频道 creator / administrator，默认拒绝）。"""
	message = update.effective_message
	user = update.effective_user
	if message is None or user is None:
		return False
	decision = await transit_admin_policy(context.bot).check(user.id)
	if decision.allowed:
		return True
	logger.warning(
		"非管理员尝试管理激活码 user=%s status=%s", user.id, decision.status)
	await message.reply_text(ADMIN_DENIED)
	return False


async def redeem(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
	"""/redeem <激活码>：私聊激活会员；不带参数查当前会员状态。"""
	message = update.effective_message
	user = update.effective_user
	if message is None or user is None:
		return

	chat = getattr(update, "effective_chat", None)
	if chat_type_name(getattr(chat, "type", None)) != "private":
		await message.reply_text(REDEEM_PRIVATE_ONLY)
		return

	service = MembershipService()
	args = [str(arg) for arg in (getattr(context, "args", None) or [])]
	if not args:
		await message.reply_text(status_text(service.member_status(user.id)))
		return

	result = service.activate(user.id, "".join(args))
	if result.ok:
		logger.info(
			"用户激活成功 user=%s plan=%s code=%s",
			user.id, result.plan_months, mask_code(result.code))
		if result.plan_months == PLAN_LIFETIME:
			await message.reply_text(REDEEM_SUCCESS_LIFETIME)
			return
		await message.reply_text(REDEEM_SUCCESS.format(
			plan=plan_label(result.plan_months),
			expires=format_time(result.expires_at)))
		return
	if result.status == ACTIVATION_LIFETIME:
		await message.reply_text(REDEEM_ALREADY_LIFETIME)
		return
	if result.status == ACTIVATION_RATE_LIMITED:
		await message.reply_text(REDEEM_RATE_LIMITED.format(
			wait=format_remaining(result.retry_after)))
		return
	logger.info("用户激活失败 user=%s status=%s", user.id, result.status)
	await message.reply_text(REDEEM_INVALID)


async def gencode(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
	"""/gencode [月数] [数量]：管理员生成激活码（不带参数看码池余量）。"""
	if not await _require_admin(update, context):
		return
	message = update.effective_message
	user = update.effective_user
	service = MembershipService()
	args = [str(arg) for arg in (getattr(context, "args", None) or [])]
	if not args:
		await message.reply_text(stats_text(service.stats()))
		return

	months = parse_int(args[0])
	if months is None or not (
			months == PLAN_LIFETIME or months in ACTIVATION_CODE_PLANS):
		await message.reply_text(GENCODE_USAGE)
		return
	count = 1
	if len(args) > 1:
		parsed = parse_int(args[1])
		if parsed is None or parsed <= 0:
			await message.reply_text(GENCODE_USAGE)
			return
		count = parsed
	if count > ACTIVATION_MAX_BATCH:
		await message.reply_text(GENCODE_TOO_MANY)
		return

	codes = service.generate(months, count)
	logger.info(
		"/gencode user=%s plan=%s count=%s", user.id, months, len(codes))
	await message.reply_text(batch_text(months, codes))


async def revokecode(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
	"""/revokecode <激活码>：管理员作废（泄露 / 退款）。"""
	if not await _require_admin(update, context):
		return
	message = update.effective_message
	user = update.effective_user
	args = [str(arg) for arg in (getattr(context, "args", None) or [])]
	if not args:
		await message.reply_text(REVOKE_USAGE)
		return

	raw = "".join(args)
	result = MembershipService().revoke(raw)
	if result.status == REVOKE_NOT_FOUND:
		await message.reply_text(REVOKE_NOT_FOUND_TEXT)
		return
	record = result.record or {}
	code = str(record.get("code") or normalize_code(raw))
	if result.status == REVOKE_ALREADY:
		await message.reply_text(REVOKE_ALREADY_TEXT.format(code=code))
		return

	logger.info(
		"/revokecode user=%s code=%s previous=%s",
		user.id, mask_code(code), record.get("status"))
	if record.get("status") == STATUS_USED or record.get("tg_user_id"):
		await message.reply_text(REVOKE_USED_WARNING.format(
			user_id=record.get("tg_user_id") or "未知",
			expires=expiry_detail(record)))
		return
	await message.reply_text(REVOKE_DONE_TEXT.format(code=code))


async def grant_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
	"""/grant <用户ID> <月数>：管理员手动加会员。"""
	if not await _require_admin(update, context):
		return
	message = update.effective_message
	user = update.effective_user
	args = [str(arg) for arg in (getattr(context, "args", None) or [])]
	if len(args) < 2:
		await message.reply_text(GRANT_USAGE)
		return

	user_id = args[0].strip()
	months = parse_int(args[1])
	if (not user_id.isdigit() or months is None or months == 0
			or abs(months) > MAX_GRANT_MONTHS):
		await message.reply_text(GRANT_USAGE)
		return

	result = MembershipService().grant(user_id, months)
	if result.status == GRANT_LIFETIME:
		await message.reply_text(GRANT_LIFETIME_TEXT.format(user_id=user_id))
		return
	if result.status == GRANT_NO_MEMBERSHIP:
		await message.reply_text(
			GRANT_NO_MEMBERSHIP_TEXT.format(user_id=user_id))
		return

	duration = grant_duration(months)
	if months > 0:
		text = GRANT_DONE.format(
			user_id=user_id,
			duration=duration,
			expires=format_time(result.expires_at))
	elif result.active:
		text = GRANT_REDUCED.format(
			user_id=user_id,
			duration=duration,
			expires=format_time(result.expires_at))
	else:
		text = GRANT_EXPIRED.format(user_id=user_id, duration=duration)
	logger.info(
		"/grant admin=%s target=%s months=%s days=%s active=%s",
		user.id, user_id, months, result.duration_days, result.active)
	await message.reply_text(text)
