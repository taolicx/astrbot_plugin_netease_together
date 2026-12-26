"""AstrBot 事件 / 过滤器 / 消息链 桩。"""
from typing import Any, Dict, List


class _Result:
    def __init__(self, kind, payload):
        self.kind = kind
        self.payload = payload

    def __repr__(self):
        return "<{} {}>".format(self.kind, str(self.payload)[:80])


class AstrMessageEvent:
    def __init__(self, message_str="", sender_id="10001", role="admin", umo="test:Group:1"):
        self._extra = {}
        self.stopped = False
        if hasattr(sender_id, "sender"):
            self.message_obj = sender_id
            self.message_str = message_str
            self.role = "member"
            self._sender_id = sender_id.sender.user_id
            self.session_id = umo
            self.unified_msg_origin = f"{role.id}:FriendMessage:{umo}"
            return
        self.message_str = message_str
        self.unified_msg_origin = umo
        self.role = role
        self._sender_id = sender_id
        self.message_obj = None

    def set_extra(self, key, value):
        self._extra[key] = value

    def get_extra(self, key, default=None):
        return self._extra.get(key, default)

    def stop_event(self):
        self.stopped = True

    def is_stopped(self):
        return self.stopped

    def cleanup_temporary_local_files(self):
        pass

    async def send(self, message):
        self._has_send_oper = True

    def get_sender_id(self):
        return self._sender_id

    def get_sender_name(self):
        return "tester"

    def is_admin(self):
        return self.role == "admin"

    def plain_result(self, text):
        return _Result("plain", text)

    def image_result(self, path):
        return _Result("image", path)

    def chain_result(self, chain):
        return _Result("chain", chain)


class MessageChain:
    def __init__(self, chain: List[Any] = None):
        self.chain = list(chain or [])

    def __repr__(self):
        return "<MessageChain {}>".format(self.chain)


class _Filter:
    class CustomFilter:
        pass

    @staticmethod
    def custom_filter(*args, **kwargs):
        return lambda func: func

    class EventMessageType:
        ALL = "all"

    @staticmethod
    def command(name, *args, **kwargs):
        def deco(func):
            func.__command__ = name
            return func

        return deco

    @staticmethod
    def command_group(name, *args, **kwargs):
        def deco(func):
            func.command = _Filter.command
            func.group = _Filter.command_group
            return func

        return deco

    @staticmethod
    def llm_tool(name=None, *args, **kwargs):
        def deco(func):
            func.__llm_tool__ = name or func.__name__
            return func

        return deco

    @staticmethod
    def regex(pattern, *args, **kwargs):
        def deco(func):
            func.__regex__ = pattern
            return func

        return deco

    @staticmethod
    def permission_type(*args, **kwargs):
        def deco(func):
            return func

        return deco

    @staticmethod
    def on_llm_request(*args, **kwargs):
        def deco(func):
            func.__on_llm_request__ = True
            return func

        return deco

    @staticmethod
    def event_message_type(*args, **kwargs):
        def deco(func):
            return func

        return deco


filter = _Filter()

__all__ = ["AstrMessageEvent", "MessageChain", "filter"]