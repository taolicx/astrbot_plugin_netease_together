class Context:
    def __init__(self):
        self.sent = []

    async def send_message(self, session, chain):
        self.sent.append((session, chain))
        return True


class Star:
    def __init__(self, context=None):
        self.context = context or Context()
        self.name = "astrbot_plugin_netease_together"
        self._kv = {}

    async def get_kv_data(self, key, default=None):
        return self._kv.get(key, default)

    async def put_kv_data(self, key, value):
        self._kv[key] = value
        return True

    async def delete_kv_data(self, key):
        self._kv.pop(key, None)
        return True