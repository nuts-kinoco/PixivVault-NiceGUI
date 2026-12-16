"""Drive just the product read deadline from fixture synchronization points."""
from threading import Timer
import time
from types import SimpleNamespace

from pixivvault_nicegui import pixiv_read_client, request_policy


class ReadClock:
    def __init__(self, monkeypatch, *modules):
        self.now = time.monotonic()
        clock = SimpleNamespace(monotonic=self.monotonic, time=time.time, sleep=time.sleep)
        for module in (pixiv_read_client, request_policy, *modules):
            monkeypatch.setattr(module, 'time', clock)

    def monotonic(self):
        return self.now

    def advance_to(self, instant):
        assert instant >= self.now
        self.now = instant


class LogicalTimer(Timer):
    def start(self):
        """The fixture drives logical deadlines, leaving wall-clock socket timeouts intact."""
