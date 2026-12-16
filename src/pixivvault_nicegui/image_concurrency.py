"""Live capacity for display image work."""

from threading import Condition


DISPLAY_IMAGE_CONCURRENCY = (8, 9, 10)
DEFAULT_DISPLAY_IMAGE_CONCURRENCY = DISPLAY_IMAGE_CONCURRENCY[0]
CDN_PREPARATION_SLOTS = 4


class DisplayImageConcurrency:
    def __init__(self):
        self.changed = Condition()
        self.limit = DEFAULT_DISPLAY_IMAGE_CONCURRENCY
        self.sending = 0  # Count claimed wire slots under changed.

    def resize(self, limit):
        if type(limit) is not int or limit not in DISPLAY_IMAGE_CONCURRENCY:
            raise ValueError("invalid display image concurrency")
        with self.changed:
            if self.limit != limit:
                self.limit = limit
                self.changed.notify_all()
