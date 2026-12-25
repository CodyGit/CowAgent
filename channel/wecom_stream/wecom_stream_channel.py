# date: 2026-12-24 17:42
# author: cody
# description: 连接本机 wecom-stream-bot WebSocket 服务的企微渠道，订阅消息事件并发送文本/图片/文件

import itertools
import json
import os
import queue
import threading
import time
import urllib.parse
from typing import Any, Dict, Optional, Tuple

import websocket

from bridge.context import Context, ContextType
from bridge.reply import Reply, ReplyType
from channel.chat_channel import ChatChannel, check_contain
from channel.file_cache import get_file_cache
from channel.wecom_stream.wecom_stream_message import (
    WecomStreamMessage,
    classify_session,
)
from common import state_dir
from common.expired_dict import ExpiredDict
from common.log import logger
from common.media_download import MAX_FILE_BYTES, MAX_IMAGE_BYTES, download_to_file
from common.ws_client_compat import websocket_app_run_forever
from config import conf

DEFAULT_WS_URL = "ws://127.0.0.1:8766"
DEFAULT_SESSION_TYPES = ("single", "group", "wechat_contact")
DEFAULT_SEND_TIMEOUT = 90
WS_RECONNECT_BASE_SECONDS = 5
WS_RECONNECT_MAX_SECONDS = 180
WS_RECONNECT_STABLE_SECONDS = 60
_MAX_REMOTE_MEDIA_SECONDS = 60
_SESSION_TYPE_ALIASES = {
    "r": "group",
    "s": "single",
    "m": "wechat_contact",
    "o": "app",
    "y": "system",
}


class WecomStreamError(RuntimeError):
    """Error returned by the wecom-stream-bot service or its connection."""

    def __init__(self, code: str, message: str, job_id: Optional[str] = None):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.job_id = job_id


def _media_extension(content_type: str, url: str, is_image: bool) -> str:
    ct = (content_type or "").lower()
    if "jpeg" in ct or "jpg" in ct:
        return ".jpg"
    if "png" in ct:
        return ".png"
    if "webp" in ct:
        return ".webp"
    if "gif" in ct:
        return ".gif"
    if "pdf" in ct:
        return ".pdf"
    if "mp4" in ct:
        return ".mp4"
    url_path = urllib.parse.urlparse(url).path
    ext = os.path.splitext(url_path)[1].lower()
    if ext and len(ext) <= 8 and ext[1:].isalnum():
        return ext
    return ".png" if is_image else ".bin"


class WecomStreamChannel(ChatChannel):
    """Channel backed by a local wecom-stream-bot WebSocket service (single instance)."""

    NOT_SUPPORT_REPLYTYPE = [ReplyType.VOICE]

    def __init__(self):
        super().__init__()
        self._url = DEFAULT_WS_URL
        self._token = ""
        self._send_timeout = DEFAULT_SEND_TIMEOUT
        self._session_types = set(DEFAULT_SESSION_TYPES)
        self._stop_event = threading.Event()
        self._ws = None
        self._connected = False
        self._account_id = ""
        self._self_name = ""
        self._bootstrap_ready = threading.Event()
        self._bootstrap_attempts = 0
        self._startup_reported = False
        self._dispatcher_thread = None
        self._events = queue.Queue()
        self._pending: Dict[str, Dict[str, Any]] = {}
        self._pending_lock = threading.Lock()
        self._send_lock = threading.Lock()
        self._req_counter = itertools.count(1)
        self.received_msgs = ExpiredDict(60 * 30)

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    def startup(self):
        self._url = str(self.cfg("wecom_stream_url", DEFAULT_WS_URL) or DEFAULT_WS_URL).strip()
        self._token = str(self.cfg("wecom_stream_token", "") or "")
        self._send_timeout = self._parse_send_timeout(
            self.cfg("wecom_stream_send_timeout", DEFAULT_SEND_TIMEOUT)
        )
        self._session_types = self._parse_session_types(
            self.cfg("wecom_stream_session_types", list(DEFAULT_SESSION_TYPES))
        )
        logger.info(
            f"[WecomStream] Starting channel, url={self._url}, "
            f"session_types={sorted(self._session_types)}, send_timeout={self._send_timeout}s"
        )
        self._stop_event.clear()
        self._start_dispatcher()
        self._run_ws_loop()

    def stop(self):
        logger.info("[WecomStream] stop() called")
        self._stop_event.set()
        ws = self._ws
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass
        self._connected = False
        self._fail_pending("STOPPED", "channel stopped")
        try:
            self._events.put(None)
        except Exception:
            pass

    def bot_display_name(self) -> str:
        return self._self_name or ""

    @staticmethod
    def _parse_send_timeout(raw) -> float:
        try:
            value = float(raw)
        except (TypeError, ValueError):
            return float(DEFAULT_SEND_TIMEOUT)
        return value if value > 0 else float(DEFAULT_SEND_TIMEOUT)

    @staticmethod
    def _parse_session_types(raw) -> set:
        if isinstance(raw, str):
            items = [item.strip() for item in raw.split(",")]
        elif isinstance(raw, (list, tuple, set)):
            items = [str(item).strip() for item in raw]
        else:
            items = []
        result = set()
        for item in items:
            if not item:
                continue
            key = item.lower()
            result.add(_SESSION_TYPE_ALIASES.get(key, key))
        return result or set(DEFAULT_SESSION_TYPES)

    # ------------------------------------------------------------------
    # WebSocket connection
    # ------------------------------------------------------------------
    def _build_url(self) -> str:
        url = self._url
        if self._token:
            separator = "&" if "?" in url else "?"
            url = f"{url}{separator}token={urllib.parse.quote(self._token, safe='')}"
        return url

    def _run_ws_loop(self):
        state = {"failures": 0, "opened_at": None}
        while not self._stop_event.is_set():
            self._ws = websocket.WebSocketApp(
                self._build_url(),
                on_open=lambda ws: self._on_open(ws, state),
                on_message=self._on_message,
                on_error=self._on_error,
                on_close=self._on_close,
            )
            try:
                websocket_app_run_forever(self._ws, ping_interval=0, reconnect=0)
            except (SystemExit, KeyboardInterrupt):
                logger.info("[WecomStream] WebSocket loop interrupted")
                return
            except Exception as e:
                logger.error(f"[WecomStream] WebSocket run_forever error: {e}")
            if self._stop_event.is_set():
                return

            opened_for = 0.0
            if state["opened_at"] is not None:
                opened_for = time.time() - state["opened_at"]
                state["opened_at"] = None
            if opened_for >= WS_RECONNECT_STABLE_SECONDS:
                state["failures"] = 0

            state["failures"] += 1
            delay = min(
                WS_RECONNECT_MAX_SECONDS,
                WS_RECONNECT_BASE_SECONDS * (2 ** (state["failures"] - 1)),
            )
            if state["failures"] == 1:
                logger.error(f"[WecomStream] WebSocket lost, reconnecting in {delay}s")
            else:
                logger.warning(
                    f"[WecomStream] WebSocket still down, retrying in {delay}s "
                    f"(attempt {state['failures']})"
                )
            self._stop_event.wait(delay)

    def _on_open(self, ws, state: dict):
        state["opened_at"] = time.time()
        self._connected = True
        self._bootstrap_ready.clear()
        logger.info("[WecomStream] WebSocket connected")
        threading.Thread(
            target=self._bootstrap,
            name="wecom-stream-bootstrap",
            daemon=True,
        ).start()

    def _on_error(self, ws, error):
        logger.warning(f"[WecomStream] WebSocket error: {error}")

    def _on_close(self, ws, close_status_code, close_msg):
        logger.warning(
            f"[WecomStream] WebSocket closed: status={close_status_code}, msg={close_msg}"
        )
        self._connected = False
        self._bootstrap_ready.clear()
        self._fail_pending("CONNECTION_CLOSED", "websocket closed")

    def _on_message(self, ws, raw):
        try:
            message = json.loads(raw)
        except Exception as e:
            logger.warning(f"[WecomStream] Invalid JSON from service: {e}")
            return
        if not isinstance(message, dict):
            return

        if message.get("id") is not None:
            req_id = str(message.get("id"))
            with self._pending_lock:
                holder = self._pending.pop(req_id, None)
            if holder is not None:
                holder["response"] = message
                holder["event"].set()
            else:
                logger.debug(f"[WecomStream] Ignored response for unknown request id: {req_id}")
            return

        event_name = message.get("event")
        if event_name:
            self._events.put((str(event_name), message.get("data")))

    def _fail_pending(self, code: str, message: str):
        with self._pending_lock:
            holders = list(self._pending.values())
            self._pending.clear()
        for holder in holders:
            holder["response"] = {
                "ok": False,
                "error": {"code": code, "message": message},
            }
            holder["event"].set()

    def _request(
        self,
        action: str,
        params: Optional[dict] = None,
        timeout: float = 30.0,
    ) -> dict:
        if not self._connected or self._ws is None:
            raise WecomStreamError("NOT_CONNECTED", "wecom-stream-bot 未连接")

        req_id = f"cow-{next(self._req_counter)}"
        holder = {"event": threading.Event(), "response": None}
        with self._pending_lock:
            self._pending[req_id] = holder

        payload = {"id": req_id, "action": action, "params": params or {}}
        try:
            with self._send_lock:
                if not self._connected or self._ws is None:
                    raise WecomStreamError("NOT_CONNECTED", "wecom-stream-bot 未连接")
                self._ws.send(json.dumps(payload, ensure_ascii=False))
        except Exception:
            with self._pending_lock:
                self._pending.pop(req_id, None)
            raise

        if not holder["event"].wait(timeout=timeout):
            with self._pending_lock:
                self._pending.pop(req_id, None)
            raise WecomStreamError("TIMEOUT", f"请求 {action} 超时")

        response = holder["response"] or {}
        if not response.get("ok"):
            error = response.get("error") or {}
            raise WecomStreamError(
                str(error.get("code") or "UNKNOWN_ERROR"),
                str(error.get("message") or "请求失败"),
                error.get("job_id"),
            )
        return response.get("data") or {}

    # ------------------------------------------------------------------
    # Bootstrap: account id and own display name
    # ------------------------------------------------------------------
    def _bootstrap(self):
        self._bootstrap_attempts += 1
        status_error = None
        try:
            status = self._request("system.status", {}, timeout=15.0)
        except Exception as e:
            status = {}
            status_error = str(e)
            logger.warning(f"[WecomStream] Failed to query system.status: {e}")

        if status:
            self._account_id = str(status.get("account_id") or self._account_id or "")
            if not status.get("wecom_running", True):
                logger.warning(
                    "[WecomStream] WeCom client is not running; sends will queue until it starts"
                )
            if not status.get("uia_ready", True):
                logger.warning(
                    "[WecomStream] UIA is not ready; sending may fail until the WeCom window is usable"
                )
            if not status.get("events_enabled", True):
                logger.warning(
                    "[WecomStream] events.enabled is false in wecom-stream-bot; "
                    "no new messages will be pushed"
                )
            manual = status.get("manual_pause") or {}
            if manual.get("paused"):
                logger.info(
                    f"[WecomStream] Manual pause is active: {manual.get('reason') or '人为介入'}"
                )

        name = self._lookup_self_name(self._account_id)
        if name:
            self._self_name = name
            self.name = name
        elif not self._self_name:
            logger.info(
                "[WecomStream] Own WeCom display name not resolved; "
                "group @ detection relies on group_chat_prefix"
            )

        self._bootstrap_ready.set()
        if status_error:
            if self._bootstrap_attempts == 1:
                self.report_startup_error(status_error)
        elif not self._startup_reported:
            self._startup_reported = True
            self.report_startup_success()

    def _lookup_self_name(self, account_id: str) -> str:
        if not account_id:
            return ""
        try:
            data = self._request("contacts.list", {"limit": 20000}, timeout=15.0)
        except Exception as e:
            logger.debug(f"[WecomStream] contacts.list failed: {e}")
            return ""
        for item in data.get("items") or []:
            if not isinstance(item, dict):
                continue
            if str(item.get("id")) != account_id:
                continue
            for key in ("real_name", "name", "account"):
                value = str(item.get(key) or "").strip()
                if value:
                    return value
        return ""

    # ------------------------------------------------------------------
    # Event dispatch
    # ------------------------------------------------------------------
    def _start_dispatcher(self):
        if self._dispatcher_thread is not None and self._dispatcher_thread.is_alive():
            return
        self._dispatcher_thread = threading.Thread(
            target=self._dispatch_loop,
            name="wecom-stream-dispatch",
            daemon=True,
        )
        self._dispatcher_thread.start()

    def _dispatch_loop(self):
        while not self._stop_event.is_set():
            try:
                item = self._events.get(timeout=0.5)
            except queue.Empty:
                continue
            if item is None:
                break
            try:
                self._bootstrap_ready.wait(timeout=5.0)
                event_name, data = item
                self._handle_event(event_name, data)
            except Exception as e:
                logger.error(f"[WecomStream] Event handling error: {e}", exc_info=True)

    def _handle_event(self, event_name: str, data: Any):
        if event_name == "message.new":
            self._handle_new_message(data if isinstance(data, dict) else {})
        elif event_name == "control.changed":
            info = data if isinstance(data, dict) else {}
            logger.info(
                f"[WecomStream] Manual control changed: paused={info.get('paused')} "
                f"reason={info.get('reason')} source={info.get('source')}"
            )
        else:
            logger.debug(f"[WecomStream] Ignoring event: {event_name}")

    def _handle_new_message(self, data: dict):
        if data.get("is_self"):
            return

        conversation_id = str(data.get("conversation_id") or "")
        if not conversation_id:
            return
        session_type = classify_session(conversation_id)
        if session_type not in self._session_types:
            logger.debug(
                f"[WecomStream] Skip {session_type} conversation {conversation_id}"
            )
            return

        dedup_key = self._dedup_key(data)
        if dedup_key in self.received_msgs:
            logger.debug(f"[WecomStream] Duplicate message filtered: {dedup_key}")
            return
        self.received_msgs[dedup_key] = time.time()

        try:
            msg = WecomStreamMessage(
                data,
                self_id=self._account_id,
                self_name=self._self_name,
            )
        except Exception as e:
            logger.warning(f"[WecomStream] Failed to parse message: {e}")
            return

        if msg.ctype is None:
            logger.debug(
                f"[WecomStream] Skip unsupported message type={msg.message_type} "
                f"conversation={conversation_id}"
            )
            return

        if msg.ctype == ContextType.IMAGE:
            self._cache_inbound_media(msg, "image", msg.image_path)
            return
        if msg.ctype == ContextType.FILE:
            self._cache_inbound_media(msg, "file", msg.file_path)
            return
        if msg.ctype != ContextType.TEXT:
            return

        session_id = self._session_id_for(msg)
        file_cache = get_file_cache()
        cached_files = file_cache.get(session_id)
        if cached_files:
            refs = []
            for file_info in cached_files:
                file_type = file_info.get("type")
                file_path = file_info.get("path")
                if file_type == "image":
                    refs.append(f"[图片: {file_path}]")
                elif file_type == "video":
                    refs.append(f"[视频: {file_path}]")
                else:
                    refs.append(f"[文件: {file_path}]")
            if refs:
                msg.content = msg.content + "\n" + "\n".join(refs)
                logger.info(f"[WecomStream] Attached {len(refs)} cached file(s) to message")
            file_cache.clear(session_id)

        context = self._compose_context(
            msg.ctype,
            msg.content,
            isgroup=msg.is_group,
            msg=msg,
        )
        if not context:
            return
        from agent.team_addressing import stamp_speaker_from_channel

        stamp_speaker_from_channel(self, context, msg.content)
        self.produce(context)

    @staticmethod
    def _dedup_key(data: dict) -> tuple:
        conversation_id = str(data.get("conversation_id") or "")
        message_id = data.get("message_id")
        if message_id not in (None, "", 0):
            return (conversation_id, "mid", str(message_id))
        return (
            conversation_id,
            "srv",
            str(data.get("server_id") or ""),
            str(data.get("sequence") or ""),
            str(data.get("send_time") or ""),
        )

    def _session_id_for(self, msg: WecomStreamMessage) -> str:
        if msg.is_group:
            if conf().get("group_shared_session", True):
                return msg.other_user_id
            group_chat_in_one_session = conf().get("group_chat_in_one_session", [])
            if (
                msg.other_user_nickname in group_chat_in_one_session
                or "ALL_GROUP" in group_chat_in_one_session
            ):
                return msg.other_user_id
            return msg.actual_user_id
        return msg.other_user_id

    @staticmethod
    def _group_allowed(group_name: str) -> bool:
        if not group_name:
            return False
        config = conf()
        group_name_white_list = config.get("group_name_white_list", [])
        group_name_keyword_white_list = config.get("group_name_keyword_white_list", [])
        return bool(
            group_name in group_name_white_list
            or "ALL_GROUP" in group_name_white_list
            or check_contain(group_name, group_name_keyword_white_list)
        )

    def _cache_inbound_media(self, msg: WecomStreamMessage, file_type: str, path: Optional[str]):
        if not path:
            logger.warning(
                f"[WecomStream] {msg.message_type} message has no local cache path "
                f"(conversation={msg.other_user_id}, message_id={msg.msg_id})"
            )
            return
        if not os.path.isfile(path):
            logger.warning(f"[WecomStream] Cached {file_type} not found: {path}")
            return
        if msg.is_group and not self._group_allowed(msg.other_user_nickname):
            logger.debug(
                f"[WecomStream] Ignore media from non-whitelisted group {msg.other_user_nickname}"
            )
            return
        session_id = self._session_id_for(msg)
        get_file_cache().add(session_id, path, file_type=file_type)
        logger.info(f"[WecomStream] Cached {file_type} for session {session_id}: {path}")

    # ------------------------------------------------------------------
    # Send replies
    # ------------------------------------------------------------------
    def send(self, reply: Reply, context: Context):
        if reply is None or reply.type is None:
            return
        receiver = str(context.get("receiver") or "")
        if not receiver:
            logger.warning("[WecomStream] No receiver in context, reply dropped")
            return

        try:
            if reply.type in (ReplyType.TEXT, ReplyType.ERROR, ReplyType.INFO, ReplyType.TEXT_):
                self._send_text(receiver, reply.content)
            elif reply.type in (ReplyType.IMAGE, ReplyType.IMAGE_URL):
                path, is_temp = self._prepare_local_media(reply.content, is_image=True)
                if not path:
                    self._send_text(receiver, "[图片发送失败]")
                    return
                sent = self._send_attachment("message.send_image", receiver, path)
                if is_temp and sent:
                    self._remove_temp_file(path)
            elif reply.type in (ReplyType.FILE, ReplyType.VIDEO, ReplyType.VIDEO_URL):
                path, is_temp = self._prepare_local_media(reply.content, is_image=False)
                if not path:
                    self._send_text(receiver, "[文件发送失败]")
                    return
                sent = self._send_attachment("message.send_file", receiver, path)
                if is_temp and sent:
                    self._remove_temp_file(path)
            else:
                logger.warning(
                    f"[WecomStream] Unsupported reply type {reply.type}, sending as text"
                )
                self._send_text(receiver, reply.content)
        except Exception as e:
            # Swallow here: ChatChannel._send retries on exception, and a timed-out
            # send may already be queued in the service, so raising would duplicate.
            logger.error(f"[WecomStream] send error: {e}", exc_info=True)

    def _send_text(self, receiver: str, content: Any):
        text = str(content or "")
        if not text.strip():
            logger.warning("[WecomStream] Skip empty text reply")
            return
        params = {
            "conversation_id": receiver,
            "text": text,
            "wait": True,
            "wait_timeout": self._send_timeout,
        }
        try:
            data = self._request(
                "message.send_text",
                params,
                timeout=self._send_timeout + 15.0,
            )
        except WecomStreamError as e:
            logger.error(f"[WecomStream] send_text failed: {e}")
            return
        except Exception as e:
            logger.error(f"[WecomStream] send_text error: {e}")
            return
        if data.get("sent"):
            logger.info(
                f"[WecomStream] Text reply sent to {receiver} (job={data.get('job_id')})"
            )
        else:
            logger.info(
                f"[WecomStream] Text reply queued for {receiver} "
                f"(job={data.get('job_id')}, status={data.get('status')})"
            )

    def _send_attachment(self, action: str, receiver: str, path: str) -> bool:
        params = {
            "conversation_id": receiver,
            "path": path,
            "wait": True,
            "wait_timeout": self._send_timeout,
        }
        try:
            data = self._request(action, params, timeout=self._send_timeout + 15.0)
        except WecomStreamError as e:
            logger.error(f"[WecomStream] {action} failed: {e}")
            return False
        except Exception as e:
            logger.error(f"[WecomStream] {action} error: {e}")
            return False
        if data.get("sent"):
            logger.info(
                f"[WecomStream] {action} sent to {receiver} (job={data.get('job_id')})"
            )
            return True
        logger.info(
            f"[WecomStream] {action} queued for {receiver} "
            f"(job={data.get('job_id')}, status={data.get('status')})"
        )
        return False

    @staticmethod
    def _remove_temp_file(path: str):
        try:
            if path and os.path.basename(path).startswith("wecom_stream_"):
                os.remove(path)
        except OSError:
            pass

    def _prepare_local_media(self, source: Any, *, is_image: bool) -> Tuple[Optional[str], bool]:
        raw = str(source or "").strip()
        if not raw:
            return None, False
        if raw.startswith("file://"):
            raw = raw[7:]
        if raw.startswith(("http://", "https://")):
            try:
                return self._download_remote_media(raw, is_image), True
            except Exception as e:
                logger.error(f"[WecomStream] Failed to download media {raw}: {e}")
                return None, False
        try:
            path = urllib.parse.unquote(raw)
        except Exception:
            path = raw
        if os.path.isfile(path):
            return path, False
        logger.warning(f"[WecomStream] Media file not found: {raw}")
        return None, False

    @staticmethod
    def _download_remote_media(url: str, is_image: bool) -> str:
        prefix = "wecom_stream_img" if is_image else "wecom_stream_file"
        path = state_dir.tmp_file(prefix)
        max_bytes = MAX_IMAGE_BYTES if is_image else MAX_FILE_BYTES
        try:
            result = download_to_file(
                url,
                path,
                max_bytes=max_bytes,
                timeout=(5, 30),
                max_seconds=_MAX_REMOTE_MEDIA_SECONDS,
                guarded=True,
            )
        except Exception:
            try:
                os.remove(path)
            except OSError:
                pass
            raise
        ext = _media_extension(result.content_type, url, is_image)
        final_path = path + ext
        os.replace(path, final_path)
        return final_path
