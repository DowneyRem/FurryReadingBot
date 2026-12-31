from __future__ import annotations

from telegram import Update
from telegram.ext import ContextTypes

from config import FURRY_READING, author_daily_cap
from handlers.admin import promote_from_deeplink
from handlers.telegram import (
	all_chats_rights,
	chats_report_text,
	sync_private_menu_for_decision,
	transit_admin_policy,
)
from handlers.telegram.admin import chat_type_name


USER_COMMANDS = (
	"/start - 开始使用",
	"/help - 查看命令",
	# "/ping 查看 uid 和语言",
	# "",
	"/down <链接> - 下载并分享",
	"/furry <主页链接/ID> - 申请收录兽人作者",
	"/black <主页链接/ID> - 申请下架作者作品",
	"",
	"/sponsor - 会员购买 & 开源支持",
	"/redeem <激活码> - 激活/查询会员（私聊）",
	"/promote [用户名/UID] - 申请 Bot 管理权限",
)

ADMIN_COMMANDS = (
	"⚠️ 仅限管理可用：",
	"/check - 检测 Bot 权限",
	"/review - 推送待审核申请",
	"/sync [data|linpx] - 同步运行数据",
	"/notice <内容> - 向所有用户发送公告",
	"/pack [26|26H1|26S1|2601] - 打包小说合集",
	"",
	"/furryadd <主页链接/ID> - 添加兽人作者",
	"/blackadd <主页链接/ID> - 下架指定作者",
	"/furryremove <主页链接/ID> - 删除兽人作者",
	"/blackremove <主页链接/ID> - 取消下架作者",
	"",
	"/codeadd [月数] [数量] - 生成/查看激活码",
	"/coderemove <激活码> - 作废激活码",
	"/grant <用户ID> <月数> - 手动增减会员",
)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
	# 入群提示里的深链：t.me/<bot>?start=promote → 只给点击者本人授权
	args = list(getattr(context, "args", []) or [])
	if args and str(args[0]).strip().lower() == "promote":
		await promote_from_deeplink(update, context)
		return

	message = update.effective_message
	if message is None:
		return
	user = update.effective_user
	chat = getattr(update, "effective_chat", None)
	# 私聊 /start 顺带补一次管理员菜单：Bot 停机期间被授权 / 撤权都不会漏。
	# clear_unknown=False：普通新用户第一次 /start 不应该多发一次删除菜单请求。
	if (user is not None
			and chat_type_name(getattr(chat, "type", None)) == "private"):
		decision = await transit_admin_policy(context.bot).check(user.id)
		await sync_private_menu_for_decision(
			update, context.bot, user.id, decision, clear_unknown=False)

	text = [
		f"你好，我是 {FURRY_READING} 的小说分享 Bot",
		f"向我发送 Pixiv 小说链接即可下载小说",
		f"点击按钮即可分享至 {FURRY_READING}",
	]
	await message.reply_text("\n".join(text))


def help_text(*, is_admin: bool) -> str:
	"""帮助文案：非管理员只有公开命令，管理员额外看到管理命令。"""
	tips = ["<参数> 为必需参数，[参数] 为可选参数"]
	lines = list(USER_COMMANDS)
	if is_admin:
		lines.extend(["", *ADMIN_COMMANDS, ""])
	lines.extend(tips)
	return "\n".join(lines)


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
	"""/help：按中转频道管理员身份决定是否附带管理命令。"""
	message = update.effective_message
	user = update.effective_user
	if message is None:
		return

	is_admin = False
	if user is not None:
		decision = await transit_admin_policy(context.bot).check(user.id)
		is_admin = decision.allowed
		await sync_private_menu_for_decision(
			update, context.bot, user.id, decision)
	await message.reply_text(help_text(is_admin=is_admin))


async def check_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
	"""/check：逐个聊天报 Bot 的权限（不校验管理员）。

	和启动自检的区别：`.env` 里配置的所有频道（正式 / 中转 / 测试）都看，
	权限齐不齐都回；齐全只回一行「✅ 权限齐全」，缺权限只列缺的那几项。
	没配任何频道时回一句提示，不去查 Telegram。
	"""
	message = update.effective_message
	if message is None:
		return

	entries = await all_chats_rights(context.bot)
	if not entries:
		await message.reply_text(
			"⚠️ 没有可检测的频道：.env 里没有配置任何频道")
		return
	await message.reply_text(chats_report_text(entries))


async def ping(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
	text = [
		f"chat_id: <code>{update.message.chat.id}</code>",
		f"language: <code>{update.message.from_user.language_code}</code>",
	]
	await update.message.reply_text(text="\n".join(text), parse_mode="HTML")


def sponsor_text() -> str:
	"""会员 / 非会员的作者下载次数按当前配置现算，不计入公开分享能加到的次数。"""
	member_cap = author_daily_cap(member=True)
	guest_cap = author_daily_cap(member=False)
	return "\n".join([
		"🎁 当前会员权益：",
		"作者打包下载：",
		f"👑 会员用户：每天 {member_cap} 次（不含分享奖励）",
		f"👤 一般用户：每天 {guest_cap} 次（不含分享奖励）",
		f"每公开分享1次，即可获得1次作者打包下载次数，每天最多可获的4次",
		"",
		"💜 购买会员激活码（爱发电）：",
		"https://afdian.com/a/DowneyRem",
		"付款后在爱发电收到激活码 → 私聊 Bot 发送：/redeem <激活码>",
		"⚠️ 注意：@FurryReadingBot 与 @PixivNBot 会员不通用",
		"会员费用将优先用于续费下一年度的服务器",
		"",
		"💖 Github Sponsor：",
		"https://github.com/DowneyRem/FurryReadingBot",
	])


async def sponsor(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
	"""/sponsor：会员购买入口（爱发电链接 / 权益 / 激活指引）与开源支持链接。"""
	message = update.effective_message
	if message is None:
		return
	await message.reply_text(sponsor_text())
