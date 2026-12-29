from __future__ import annotations

from sources.errors import SourceError


class PixivError(SourceError):
	"""Pixiv 来源错误。消息直接给用户看。"""


class PixivAuthError(PixivError):
	"""刷新令牌不可用。"""


class PixivNetworkError(PixivError):
	"""网络或接口暂时失败。"""


class PixivRateLimitError(PixivError):
	"""请求过于频繁，账号都在冷却。"""


class PixivNotFoundError(PixivError):
	"""作品不存在、未公开，或当前令牌看不到。"""


class PixivParseError(PixivError):
	"""链接里解析不出 ID。"""
