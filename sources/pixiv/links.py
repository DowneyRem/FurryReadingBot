"""Linpx 代理链接 → Pixiv 原站链接。

Linpx（linpx.ink / furrynovel.ink）与 Pixiv 原站指向同一批作品，ID 也相同。
禁用 `LinpxSource` 后，用户仍可以直接粘贴 Linpx 链接：这里先把链接换成
Pixiv 原站链接，再交给 `PixivSource` 按原站解析。

链接规则复用 `sources.linpx.config`，避免两套正则各写一份、以后改漏。
"""

from __future__ import annotations

from sources.linpx.config import AUTHOR as LINPX_AUTHOR
from sources.linpx.config import NOVEL as LINPX_NOVEL
from sources.linpx.config import SERIES as LINPX_SERIES
from sources.pixiv.urls import url_author, url_novel, url_series
from sources.utils import get_id


# 顺序：系列在单篇前（两条正则不重叠，顺序只为阅读）；作者最后。
_LINPX_RULES = (
	(LINPX_SERIES, url_series),
	(LINPX_NOVEL, url_novel),
	(LINPX_AUTHOR, url_author),
)


def normalize_link(link: str) -> str:
	"""Linpx 代理链接 → 等价的 Pixiv 原站链接；其它链接原样返回。"""
	for rule, to_url in _LINPX_RULES:
		item_id = get_id(link, rule.pattern)
		if item_id:
			return to_url(item_id)
	return link
