"""Callback 路由：只负责分发，不实现具体业务。"""

from __future__ import annotations

import logging

from telegram import Update
from telegram.ext import ContextTypes

from handlers.telegram import reply
from handlers.callbacks.apply import apply_furry, apply_furry_confirm
from handlers.callbacks.blacklist import (
	blacklist_approve,
	blacklist_reject,
	request_blacklist,
	request_blacklist_confirm,
	retry_takedown,
)
from handlers.callbacks.review import apply_approve, apply_reject
from handlers.callbacks.download import download
from handlers.callbacks.pack import pack_period
from handlers.callbacks.notice import notice_cancel, notice_confirm
from handlers.callbacks.share import (
	share_private,
	share_public,
	share_reject,
	share_transit_approve,
	share_transit_reject,
)
from handlers.callbacks.author import back_to_author
from sources.errors import SourceError


logger = logging.getLogger(__name__)

# 只删消息、不进业务的 action
CANCEL_ACTIONS = {
	"ignore",
}

# 中转频道核验按钮：handler 自己 answer，非管理员要弹窗提示且不能动卡片
REVIEW_ACTIONS = {"rfy", "rfn", "rby", "rbn", "rbt", "cfy", "cfn"}

# 公告确认 / 取消：handler 自己 answer（可能 show_alert），且未授权点击时不能先清掉按钮
NOTICE_ACTIONS = {"ncy", "ncn"}

# 其它需要 handler 自己 answer（可能带 show_alert）的 action
SELF_ANSWER_ACTIONS = {"pk"} | NOTICE_ACTIONS

# action -> handler：keyboards.py 产出的 action 必须在这里或 CANCEL_ACTIONS 中
HANDLERS = {
	# 下载
	"dn": download,
	"ds": download,
	"dst": download,
	"dsz": download,
	"dan": download,
	# 查看作者 / 确认页「↩️ 返回」共用：ba -> back_to_author
	"ba": back_to_author,
	# 申请兽人作者：af 告知后果，afy 确认提交
	"af": apply_furry,
	"afy": apply_furry_confirm,
	# 作者申请下架：ab 告知后果，aby 受理并回材料清单
	"ab": request_blacklist,
	"aby": request_blacklist_confirm,
	# 中转频道核验兽人作者申请：rfy 通过，rfn 拒绝
	"rfy": apply_approve,
	"rfn": apply_reject,
	# 中转频道核验作者下架申请：rby 拉黑，rbn 拒绝
	"rby": blacklist_approve,
	"rbn": blacklist_reject,
	# 下架回执上的「重试删除」
	"rbt": retry_takedown,
	# 分享
	"snp": share_public,
	"sna": share_private,
	"snn": share_reject,
	# 中转频道核验兽人小说：cfy 放行到兽人小说频道，cfn 不通过并结掉卡片
	"cfy": share_transit_approve,
	"cfn": share_transit_reject,
	# 管理员打包 WebDAV 合集：pk;2026 / pk;2026H1 / pk;2026S1 / pk;202601
	"pk": pack_period,
	# 公告确认 / 取消
	"ncy": notice_confirm,
	"ncn": notice_cancel,
}


async def button_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
	query = update.callback_query
	if query is None or not query.data:
		return

	data = query.data
	action, _, rest = data.partition(";")
	if action not in REVIEW_ACTIONS and action not in SELF_ANSWER_ACTIONS:
		await query.answer()

	if action in CANCEL_ACTIONS:
		try:
			await query.delete_message()
		except Exception:
			pass
		return

	handler = HANDLERS.get(action)
	if handler is None:
		await reply(update, context, "暂不支持该操作。")
		return

	try:
		if action not in NOTICE_ACTIONS:
			await query.edit_message_reply_markup(reply_markup=None)
		await handler(update, context, data=data)
	except FileNotFoundError:
		await reply(update, context, "抱歉，未找到生成的文件")
	except (NotImplementedError, SourceError) as e:
		await reply(update, context, str(e))
	except Exception:
		logger.exception("callback 失败 action=%s", action)
		await reply(update, context, "处理失败，请稍后重试")
