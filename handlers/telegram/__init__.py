"""Telegram 适配器：回复、文件上传、中转频道发送、测试频道日志、成员状态与授权。"""

from handlers.telegram.error_report import (
	error_handler,
	report_unhandled_error,
	send_error_report,
)
from handlers.telegram.log_channel import log_to_test_channel
from handlers.telegram.membership import (
	clear_membership_cache,
	get_transit_member_status,
	transit_admin_policy,
)
from handlers.telegram.admin import admin_rights, promote_to_transit_admin
from handlers.telegram.commands import (
	ADMIN_ONLY_COMMANDS,
	ADMIN_PRIVATE_COMMANDS,
	GROUP_COMMANDS,
	PRIVATE_COMMANDS,
	clear_admin_commands,
	clear_command_menu_cache,
	set_admin_commands,
	setup_bot_commands,
	sync_private_menu_for_decision,
	sync_transit_admin_commands,
	sync_user_commands,
)
from handlers.telegram.permissions import (
	all_chats_rights,
	check_transit_rights,
	chats_report_text,
	report_text,
	transit_rights,
)
from handlers.telegram.reply import reply
from handlers.telegram.takedown import chat_target, delete_message, takedown_author
from handlers.telegram.transit import (
	blacklist_caption,
	send_blacklist_card,
	send_to_transit,
	send_transit_message,
	send_transit_text,
	transit_author_caption,
)
from handlers.telegram.upload import SentDocument, upload_file

__all__ = [
	"ADMIN_ONLY_COMMANDS",
	"ADMIN_PRIVATE_COMMANDS",
	"admin_rights",
	"all_chats_rights",
	"blacklist_caption",
	"chat_target",
	"check_transit_rights",
	"chats_report_text",
	"clear_admin_commands",
	"clear_command_menu_cache",
	"clear_membership_cache",
	"delete_message",
	"error_handler",
	"get_transit_member_status",
	"GROUP_COMMANDS",
	"log_to_test_channel",
	"PRIVATE_COMMANDS",
	"promote_to_transit_admin",
	"reply",
	"report_text",
	"report_unhandled_error",
	"send_blacklist_card",
	"send_error_report",
	"send_to_transit",
	"send_transit_message",
	"send_transit_text",
	"SentDocument",
	"set_admin_commands",
	"setup_bot_commands",
	"sync_private_menu_for_decision",
	"sync_transit_admin_commands",
	"sync_user_commands",
	"takedown_author",
	"transit_admin_policy",
	"transit_author_caption",
	"transit_rights",
	"upload_file",
]
