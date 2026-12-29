import logging

from telegram import Update
from telegram.ext import ContextTypes

from config import FURRY_NOVELS, FURRY_READING
from keyboards import (
	apply_author_keyboard,
	down_author_keyboard,
	down_novel_keyboard,
	down_novel_series_keyboard,
	down_series_keyboard,
)
from services import (
	DownloadService,
	DownloadInvalidLinkError,
	DownloadUnsupportedLinkError,
)
from sources.errors import SourceError

logger = logging.getLogger(__name__)


async def download(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
	message = update.effective_message
	if message is None or not message.text:
		return

	service = DownloadService()
	try:
		offer = await service.inspect_text(message.text)
	except DownloadInvalidLinkError:
		await message.reply_text("请发送一个有效的小说、系列或作者链接。")
		return
	except DownloadUnsupportedLinkError:
		await message.reply_text("暂不支持该链接，请发送 Pixiv / Linpx 的小说、系列或作者链接。")
		return
	except SourceError as e:
		await message.reply_text(str(e))
		return
	except Exception:
		logger.exception("检查下载链接失败 text=%s", message.text)
		await message.reply_text("获取作品信息失败，请稍后重试。")
		return

	user = getattr(update, "effective_user", None)
	user_id = getattr(user, "id", None) if user is not None else None
	access = service.check_access(offer, user_id=user_id)
	if access.status == "blacklisted":
		text = [
			f"不好意思，作者 {access.author_name} 已禁止通过本 Bot 下载小说并分享至 {FURRY_READING} 以及 {FURRY_NOVELS}",
			f"", "如需下载其他 Pixiv 小说，可以使用 @PixivNBot 或 @PixivNovelBot",
		]
		await message.reply_text("\n".join(text))
		return

	if access.status == "needs_apply":
		text = [
			"不好意思，本 Bot 仅可下载、分享兽人小说。",
			f"作者：{access.author_name}（#a{access.author_id}）目前不在兽人作者名单", "",
			f"申请其为兽人小说作者？",
			f"如需下载其他 Pixiv 小说，可以使用 @PixivNBot 或 @PixivNovelBot",
		]
		await message.reply_text(
			text="\n".join(text),
			reply_markup=apply_author_keyboard(offer.author_url),
		)
		return

	if offer.kind == "novel":
		if offer.has_series:
			markup = down_novel_series_keyboard(offer.link)
		else:
			markup = down_novel_keyboard(offer.link)
	elif offer.kind == "series":
		markup = down_series_keyboard(offer.link)
	else:
		markup = down_author_keyboard(offer.link)

	await message.reply_text(text=offer.description, reply_markup=markup)
