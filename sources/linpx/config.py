from sources.utils import IdRule

BASE = "https://linpx.ink"
API_BASE = "https://api.linpx.ink"
HEADERS = {"Referer": "https://linpx.ink/"}

# linpx link
LINPX_HOST = r"(?:https?://)?(?:www\.|api\.)?(?:linpx|furrynovel)\.(?:ink|xyz)"
NOVEL_PATTERN = rf"{LINPX_HOST}/(?:pn|pixiv/novel)/(\d+)"
SERIES_PATTERN = rf"{LINPX_HOST}/pixiv/series/(\d+)"
AUTHOR_PATTERN = rf"{LINPX_HOST}/(?:pu|pixiv/user)/(\d+)(?:/cache)?"

# 提取规则：pattern 负责抓 ID，label 用于解析失败的提示文案。
NOVEL = IdRule(NOVEL_PATTERN, "小说")
SERIES = IdRule(SERIES_PATTERN, "系列")
AUTHOR = IdRule(AUTHOR_PATTERN, "作者")
