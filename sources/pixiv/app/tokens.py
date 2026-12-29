"""Pixiv App API 刷新令牌轮换。登录是同步的，调用方放到线程里。"""

from __future__ import annotations

import logging
import random
import threading

import pixivpy3
from pixivpy3 import AppPixivAPI

from sources.pixiv.errors import PixivAuthError


logger = logging.getLogger(__name__)


class TokenRoundRobin:
	def __init__(self, tokens: list[str] | None = None) -> None:
		self.tokens = [token.strip() for token in (tokens or []) if token and token.strip()]
		self.apis: list[AppPixivAPI] = []
		self._call_count = 0
		self._ready = False
		self.run_count_max = 30
		self._lock = threading.RLock()

	def login(self, token: str, index: int = 0) -> bool:
		try:
			api = AppPixivAPI()
			api.set_accept_language("zh-cn")
			api.auth(refresh_token=token)
		except pixivpy3.utils.PixivError as exc:
			logger.warning("Pixiv token #%s 登录失败：%s", index + 1, exc)
			return False
		with self._lock:
			self.apis.append(api)
		logger.info("Pixiv token #%s 可用", index + 1)
		return True

	def check_tokens(self) -> None:
		with self._lock:
			if self._ready:
				return
			self.apis.clear()
			self._call_count = 0
		if not self.tokens:
			raise PixivAuthError("PIXIV_TOKENS 未配置")
		for index, token in enumerate(self.tokens):
			self.login(token, index)
		with self._lock:
			if not self.apis:
				raise PixivAuthError("没有可用的 Pixiv 刷新令牌")
			if len(self.apis) > 1:
				random.shuffle(self.apis)
			self._ready = True
		logger.info("Pixiv 令牌就绪：%s 个", len(self.apis))

	def get_api(self) -> AppPixivAPI:
		self.check_tokens()
		with self._lock:
			self._call_count += 1
			index = int((self._call_count - 1) / self.run_count_max) % len(self.apis)
			return self.apis[index]
