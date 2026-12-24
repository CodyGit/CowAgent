# date: 2026-12-24 17:42
# author: cody
# description: 将 wecom-stream-bot 的 message.new 消息对象转换为 ChatMessage

from bridge.context import ContextType
from channel.chat_message import ChatMessage

SESSION_TYPE_PREFIXES = {
    "R:": "group",
    "S:": "single",
    "M:": "wechat_contact",
    "O:": "app",
    "Y:": "system",
}

TEXT_MESSAGE_TYPES = frozenset({
    "消息",
    "Markdown",
    "链接卡片",
    "app消息",
    "转发消息",
    "组合消息",
})


def classify_session(conversation_id: str) -> str:
    """Return the session type of a wecom-stream-bot conversation id."""
    for prefix, session_type in SESSION_TYPE_PREFIXES.items():
        if conversation_id.startswith(prefix):
            return session_type
    return "other"


def _attachment_path(data: dict, kind: str):
    for item in data.get("attachments") or []:
        if not isinstance(item, dict) or item.get("kind") != kind:
            continue
        path = item.get("path")
        if isinstance(path, str) and path.strip():
            return path
    return None


class WecomStreamMessage(ChatMessage):
    """Message wrapper for wecom-stream-bot message.new events."""

    def __init__(self, raw: dict, self_id: str = "", self_name: str = ""):
        super().__init__(raw)
        self.raw = raw
        self.session_type = classify_session(str(raw.get("conversation_id") or ""))
        self.is_group = self.session_type == "group"
        self.message_type = str(raw.get("message_type") or "")
        self.image_path = None
        self.file_path = None

        conversation_id = str(raw.get("conversation_id") or "")
        conversation_name = str(raw.get("conversation_name") or "")
        sender_id = raw.get("sender_id")
        sender_name = str(raw.get("sender_name") or "")

        self.msg_id = self._build_msg_id(raw)
        self.create_time = raw.get("send_time") or 0
        self.ctype = None
        self.content = ""

        quote = raw.get("quote") if isinstance(raw.get("quote"), dict) else {}
        self.quoted_content = str(quote.get("content") or "")

        self.from_user_id = str(sender_id) if sender_id not in (None, "") else "system"
        self.from_user_nickname = sender_name
        self.to_user_id = str(self_id or conversation_id)
        self.to_user_nickname = ""
        self.other_user_id = conversation_id
        self.other_user_nickname = conversation_name or conversation_id
        self.actual_user_id = self.from_user_id
        self.actual_user_nickname = sender_name or self.from_user_id
        self.is_at = False
        self.self_display_name = self_name or None

        if self.message_type == "图片":
            self.ctype = ContextType.IMAGE
            self.image_path = _attachment_path(raw, "image")
            self.content = self.image_path or ""
        elif self.message_type == "文件":
            self.ctype = ContextType.FILE
            self.file_path = _attachment_path(raw, "file")
            self.content = self.file_path or ""
        elif self.message_type in TEXT_MESSAGE_TYPES:
            content = raw.get("content")
            content = content if isinstance(content, str) else ""
            if content.strip():
                self.ctype = ContextType.TEXT
                self.content = content

        if self.is_group and self_name:
            if self.ctype == ContextType.TEXT and f"@{self_name}" in self.content:
                self.is_at = True
            elif not self.is_at and quote.get("sender") == self_name:
                self.is_at = True

    @staticmethod
    def _build_msg_id(raw: dict) -> str:
        conversation_id = str(raw.get("conversation_id") or "")
        message_id = raw.get("message_id")
        if message_id not in (None, "", 0):
            return f"{conversation_id}:{message_id}"
        return "{}:{}:{}:{}".format(
            conversation_id,
            raw.get("server_id") or "",
            raw.get("sequence") or "",
            raw.get("send_time") or "",
        )
