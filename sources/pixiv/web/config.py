"""Pixiv Web API 的请求参数。公开页面链接在 sources.pixiv.urls。"""

BASE = "https://www.pixiv.net"
API_BASE = f"{BASE}/ajax"
REFERER = f"{BASE}/"

ENV_COOKIE = "PIXIV_COOKIE"
COOKIE_SEPARATOR = "||"
LANG = "zh"

USER_AGENT = (
	"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
	"(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
ACCEPT_LANGUAGE = "zh-CN,zh;q=0.9,ja;q=0.8,en;q=0.7"
HEADERS = {
	"Referer": REFERER,
	"User-Agent": USER_AGENT,
	"Accept": "application/json",
	"Accept-Language": ACCEPT_LANGUAGE,
}

MIN_INTERVAL = 0.5
GLOBAL_MIN_INTERVAL = 0.3
REQUEST_JITTER = 0.2
MAX_REQUESTS_PER_ACCOUNT = 100
RATE_LIMIT_COOLDOWN = 900
