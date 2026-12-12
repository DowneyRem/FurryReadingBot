from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

from sources.format import format_tags
from sources.tags import canonicalize_tags
from sources.utils import IdRule, get_id


@dataclass
class Novel:
	novel_id: str
	novel_url: str
	novel_title: str
	
	series_id: str | None
	series_url: str | None
	series_title: str | None
	
	author_id: str
	author_url: str
	author_name: str
	
	caption: str
	content: str
	tags: list[str]
	
	like_count: int
	read_count: int
	comment_count: int
	# score: int
	
	create_date: str
	images: str = ""
	source: str = ""
	raw: dict[str, Any] = field(default_factory=dict)
	
	def __post_init__(self) -> None:
		"""入口即规范：来源写法换成规范名，txt 头部 / 文案 / 缓存自动一致。"""
		self.tags = canonicalize_tags(self.tags)
	
	@property
	def id(self) -> str:
		return self.novel_id
	
	@property
	def title(self) -> str:
		return self.novel_title
	
	@property
	def url(self) -> str:
		return self.novel_url
	
	def __str__(self):
		text = [
			f"{self.title}",
			f"作者：{self.author_name} (#a{self.author_id})",
		]
		if self.tags:
			text.append(f"标签：{format_tags(self.tags)}")
		text.append(self.url)
		return "\n".join(text)

	def __repr__(self):
		return f"{self.source}Source({self.url})"


@dataclass
class Series:
	novel_id: str
	novel_url: str
	novel_title: str
	
	series_id: str
	series_url: str
	series_title: str
	
	author_id: str
	author_url: str
	author_name: str
	
	caption: str = ""
	tags: list[str] = field(default_factory=list)
	total: int = 0
	
	novel_ids: list[str] = field(default_factory=list)
	novel_titles: list[str] = field(default_factory=list)
	
	like_count: int = 0
	read_count: int = 0
	comment_count: int = 0
	score: int = 0

	source: str = ""
	raw: dict[str, Any] = field(default_factory=dict)
	
	def __post_init__(self) -> None:
		"""入口即规范：来源写法换成规范名。"""
		self.tags = canonicalize_tags(self.tags)
	
	@property
	def id(self) -> str:
		return self.series_id
	
	@property
	def title(self) -> str:
		return self.series_title
	
	@property
	def url(self) -> str:
		return self.series_url
	
	def __str__(self):
		text = [
			f"{self.title}",
			f"作者：{self.author_name} (#a{self.author_id})",
		]
		if self.tags:
			text.append(f"标签：{format_tags(self.tags)}")
		text.append(self.url)
		return "\n".join(text)

	def __repr__(self):
		return f"{self.source}Source({self.url})"


@dataclass
class Author:
	novel_id: str
	novel_url: str
	novel_title: str
	
	series_id: str | None
	series_url: str | None
	series_title: str | None
	
	author_id: str
	author_url: str
	author_name: str
	
	comment: str = ""
	image_url: str = ""
	tags: list[str] = field(default_factory=list)
	novel_ids: list[str] = field(default_factory=list)
	series_ids: list[str] = field(default_factory=list)
	
	source: str = ""
	raw: dict[str, Any] = field(default_factory=dict)

	def __post_init__(self) -> None:
		"""入口即规范：来源写法换成规范名。"""
		self.tags = canonicalize_tags(self.tags)

	@property
	def id(self) -> str:
		return self.author_id

	@property
	def title(self) -> str:
		return self.author_name

	@property
	def url(self) -> str:
		return self.author_url
	
	def __str__(self):
		text = [
			f"作者：{self.author_name} ({self.author_id})",
			f"小说：共{len(self.novel_ids)}篇，系列：共{len(self.series_ids)}篇",
		]
		if self.tags:
			text.append(f"标签：{format_tags(self.tags)}")
		text.append(self.url)
		return "\n".join(text)
	
	def __repr__(self):
		return f"{self.source}Source({self.url})"


class NovelSource(ABC):
	"""小说来源：只负责识别链接、拉取并解析模型，不碰文件系统。"""

	name: str
	parse_error: type[Exception]

	def require_id(self, link: str, rule: IdRule) -> str:
		"""宽松版：纯数字 ID 直接用；否则从文本里抓链接 ID，失败抛本源错误。"""
		found = link if link.isdigit() else get_id(link, rule.pattern)
		if not found:
			raise self.parse_error(f"无法从文本中解析 {self.name} {rule.label} ID", raw=link)
		return found

	@abstractmethod
	def is_novel_link(self, link: str) -> bool:
		"""链接是否为 novel """

	@abstractmethod
	def is_series_link(self, link: str) -> bool:
		"""链接是否为 series """

	@abstractmethod
	def is_author_link(self, link: str) -> bool:
		"""链接是否为 author """

	@abstractmethod
	def can_handle(self, link: str) -> bool:
		"""链接是否属于本源"""

	@abstractmethod
	async def fetch_novel(self, link: str) -> Novel:
		"""拉取并解析为 Novel """

	@abstractmethod
	async def fetch_series(self, link: str) -> Series:
		"""拉取系列并解析为 Series """

	@abstractmethod
	async def fetch_author(self, link: str) -> Author:
		"""拉取作者并解析为 Author """

	async def fetch_author_latest(self, link: str) -> Author | None:
		"""可选能力：作者资料 + 最新作品摘要；来源不支持时返回 None。"""
		return None
