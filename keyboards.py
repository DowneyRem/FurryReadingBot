from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from sources.pixiv.urls import url_author


def apply_author_keyboard(author_url: str) -> InlineKeyboardMarkup:
	return InlineKeyboardMarkup(
		[[
			InlineKeyboardButton(text="✅ 申请兽人作者", callback_data=f"af;{author_url}"),
			InlineKeyboardButton(text="🈲 申请下架", callback_data=f"ab;{author_url}"),
			InlineKeyboardButton(text="🗑️ 取消", callback_data="ignore")
		]]
	)


def confirm_furry_keyboard(author_url: str) -> InlineKeyboardMarkup:
	return InlineKeyboardMarkup(
		[[
			InlineKeyboardButton(text="✅ 确认", callback_data=f"afy;{author_url}"),
			InlineKeyboardButton(text="↩️ 返回", callback_data=f"ba;{author_url}"),
		]]
	)


def confirm_black_keyboard(author_url: str) -> InlineKeyboardMarkup:
	return InlineKeyboardMarkup(
		[[
			InlineKeyboardButton(text="✅ 确认", callback_data=f"aby;{author_url}"),
			InlineKeyboardButton(text="↩️ 返回", callback_data=f"ba;{author_url}"),
		]]
	)


def notice_confirm_keyboard(token: str) -> InlineKeyboardMarkup:
	"""`/notice` 发送前的确认 / 取消按钮；`token` 指向进程内待发送内容。"""
	return InlineKeyboardMarkup(
		[[
			InlineKeyboardButton(text="✅ 发送", callback_data=f"ncy;{token}"),
			InlineKeyboardButton(text="❌ 取消", callback_data=f"ncn;{token}"),
		]]
	)


def review_furry_keyboard(author_id: str | int) -> InlineKeyboardMarkup:
	return InlineKeyboardMarkup(
		[
			[
				InlineKeyboardButton(text="✅ 通过", callback_data=f"rfy;{author_id}"),
				InlineKeyboardButton(text="❌ 拒绝", callback_data=f"rfn;{author_id}"),
				InlineKeyboardButton(text="🏡 主页", url=url_author(author_id)),
			],
		]
	)


def review_black_keyboard(author_id: str | int) -> InlineKeyboardMarkup:
	return InlineKeyboardMarkup(
		[
			[
				InlineKeyboardButton(text="🈲 下架", callback_data=f"rby;{author_id}"),
				InlineKeyboardButton(text="❌ 拒绝", callback_data=f"rbn;{author_id}"),
				InlineKeyboardButton(text="🏡 主页", url=url_author(author_id)),
			],
		]
	)


def retry_takedown_keyboard(author_id: str | int) -> InlineKeyboardMarkup:
	"""下架有删除失败时挂在回执上：再点一次重跑删除。"""
	return InlineKeyboardMarkup(
		[[
			InlineKeyboardButton(text="🔁 重试删除", callback_data=f"rbt;{author_id}"),
			InlineKeyboardButton(text="🗑️ 取消", callback_data=f"ignore"),
		]]
	)


def down_novel_keyboard(link: str) -> InlineKeyboardMarkup:
	return InlineKeyboardMarkup(
		[[
			InlineKeyboardButton(text="📄 下载本章", callback_data=f"dn;{link}"),
			InlineKeyboardButton(text="👤 查看作者", callback_data=f"ba;{link}"),
			InlineKeyboardButton(text="🗑️ 取消", callback_data=f"ignore"),
		]]
	)


def down_novel_series_keyboard(link: str) -> InlineKeyboardMarkup:
	return InlineKeyboardMarkup(
		[[
			InlineKeyboardButton(text="📒 下载系列 txt", callback_data=f"dst;{link}"),
			InlineKeyboardButton(text="📚 下载系列 zip", callback_data=f"dsz;{link}"),
			InlineKeyboardButton(text="🤖 自动选择", callback_data=f"ds;{link}"),
		], [
			InlineKeyboardButton(text="📄 下载本章", callback_data=f"dn;{link}"),
			InlineKeyboardButton(text="👤 查看作者", callback_data=f"ba;{link}"),
			InlineKeyboardButton(text="🗑️ 取消", callback_data=f"ignore"),
		]]
	)


def down_series_keyboard(link: str, auto: bool = True) -> InlineKeyboardMarkup:
	buttons1 = [
		InlineKeyboardButton(text="📒 下载系列 txt", callback_data=f"dst;{link}"),
		InlineKeyboardButton(text="📚 下载系列 zip", callback_data=f"dsz;{link}")
	]
	buttons2 = []
	if auto:
		buttons1.append(InlineKeyboardButton(text="🤖 自动选择", callback_data=f"ds;{link}"))
		buttons2.append(InlineKeyboardButton(text="📄 下载首章", callback_data=f"dn;{link}"))

	buttons2.extend(
		[
			InlineKeyboardButton(text="👤 查看作者", callback_data=f"ba;{link}"),
			InlineKeyboardButton(text="🗑️ 取消", callback_data=f"ignore"),
		])
	return InlineKeyboardMarkup([buttons1, buttons2])


def down_author_keyboard(author_url: str, is_furry: bool=True) -> InlineKeyboardMarkup:
	buttons = []
	if is_furry:
		buttons.append(InlineKeyboardButton(text="👤 全部下载", callback_data=f"dan;{author_url}"))
	else:
		buttons.append(InlineKeyboardButton(text="✅ 申请兽人作者", callback_data=f"af;{author_url}"))
	buttons.append(InlineKeyboardButton(text="🈲 申请下架", callback_data=f"ab;{author_url}"))
	buttons.append(InlineKeyboardButton(text="🗑️ 取消", callback_data=f"ignore"))
	return InlineKeyboardMarkup([buttons])


def share_novel_keyboard(kind: str, item_id: str, file_type: str = "txt") -> InlineKeyboardMarkup:
	payload = f"{kind};{item_id};{file_type}"
	# 非 txt 不提供分享：返回空键盘是既有约定（Feature），不要改成挂按钮或 None。
	if file_type != "txt":
		return InlineKeyboardMarkup([[]])
	return InlineKeyboardMarkup(
		[[
			InlineKeyboardButton(text="🉑 公开分享", callback_data=f"snp;{payload}"),
			InlineKeyboardButton(text="㊙️ 私密分享", callback_data=f"sna;{payload}"),
			InlineKeyboardButton(text="🈲 拒绝分享", callback_data=f"snn;{payload}"),
		]]
	)


def check_furry_keyboard(link: str) -> InlineKeyboardMarkup:
	return InlineKeyboardMarkup(
		[[
			InlineKeyboardButton(text="🉑 允许分享", callback_data=f"cfy;{link}"),
			InlineKeyboardButton(text="🈲 禁止分享", callback_data=f"cfn;{link}"),
		]]
	)


def pack_period_keyboard(year: int) -> InlineKeyboardMarkup:
	"""`/pack` 无参数时的时间段按钮；年份固定为当前年。

	第一行全年和两个半年，第二行四个季度，按钮文字就是合集名。
	"""
	return InlineKeyboardMarkup(
		[[
			InlineKeyboardButton(
				text=str(year), callback_data=f"pk;{year}"),
			InlineKeyboardButton(
				text=f"{year}H1", callback_data=f"pk;{year}H1"),
			InlineKeyboardButton(
				text=f"{year}H2", callback_data=f"pk;{year}H2"),
		], [
			InlineKeyboardButton(
				text=f"{year}S1", callback_data=f"pk;{year}S1"),
			InlineKeyboardButton(
				text=f"{year}S2", callback_data=f"pk;{year}S2"),
			InlineKeyboardButton(
				text=f"{year}S3", callback_data=f"pk;{year}S3"),
			InlineKeyboardButton(
				text=f"{year}S4", callback_data=f"pk;{year}S4"),
		]]
	)


def import_to_legado_keyboard(link: str) -> InlineKeyboardMarkup:
	return InlineKeyboardMarkup(
		[[
			InlineKeyboardButton(
				text="⬇️ 下载 开源阅读",
				url="https://pixivsource.pages.dev/Download"),
			InlineKeyboardButton(
				text="🚀 导入 Pixiv 书源",
				url="https://pixivsource.pages.dev/Import?src=https://cdn.jsdelivr.net/gh/DowneyRem/PixivSource@main/pixiv.json"),
		], [
			InlineKeyboardButton(
				text="🚀 导入 Linpx 书源",
				url="https://pixivsource.pages.dev/Import?src=https://cdn.jsdelivr.net/gh/DowneyRem/PixivSource@main/linpx.json"),
			InlineKeyboardButton(
				text="➕ 添加本文至书架",
				url=f"https://pixivsource.pages.dev/Import?src=legado://import/addToBookshelf?src={link}"),
		]]
	)
