"""最小 AstrBot API 桩，用来在本地跑插件逻辑（不是真实框架）。"""


class AstrBotConfig(dict):
    def save_config(self):
        return True


class _Logger:
    def _emit(self, level, msg, *args):
        try:
            text = str(msg)
            if args:
                text = text.format(*args)
            print("[{}] {}".format(level, text))
        except Exception:
            print("[{}] {}".format(level, msg))

    def debug(self, msg, *args):
        self._emit("debug", msg, *args)

    def info(self, msg, *args):
        self._emit("info", msg, *args)

    def warning(self, msg, *args):
        self._emit("warn", msg, *args)

    def error(self, msg, *args):
        self._emit("error", msg, *args)

    def exception(self, msg, *args):
        self._emit("error", msg, *args)


logger = _Logger()


def __getattr__(name):
    if name == "logger":
        return logger
    raise AttributeError(name)


__all__ = ["AstrBotConfig", "logger"]