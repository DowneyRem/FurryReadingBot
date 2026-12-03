"""测试频道日志适配器：把关键动作留档到 TEST_CHANNEL。"""

from __future__ import annotations

import logging

from telegram.ext import ContextTypes

from config import TEST_CHANNEL


logger = logging.getLogger(__name__)


async def log_to_test_channel(
		context: ContextTypes.DEFAULT_TYPE, text: str,
		*, parse_mode: str | None = None) -> bool:
	"""把一段文本发进测试频道留档，返回是否发送成功。

	日志是旁路：未配频道 / 内容为空 / Telegram 报错都只记日志并返回 False，
	绝不能因为日志发不出去就把主流程（下载）算失败。

	parse_mode 由调用方决定（如 ``ParseMode.HTML`` 用于带用户链接的日志）；
	不做截断——传 HTML 时截断可能切坏标签，调用方保证内容长度合规。
	"""
	if not TEST_CHANNEL:
		logger.debug("未配置测试频道，日志无法发送：%s", text)
		return False
	content = (text or "").strip()
	if not content:
		return False

	try:
		await context.bot.send_message(
			chat_id=TEST_CHANNEL,
			text=content,
			parse_mode=parse_mode,
			disable_web_page_preview=True,
		)
		return True
	except Exception:
		logger.exception("测试频道日志发送失败")
		return False
