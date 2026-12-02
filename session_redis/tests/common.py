# Copyright 2026 Camptocamp SA (https://www.camptocamp.com).
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

from fnmatch import fnmatchcase


class FakeRedis:
    """In-memory stand-in for the redis client, glob patterns via fnmatch.

    Like the real client, it returns the keys as bytes. It also records the
    TTL given to each key, and how many times the keys were scanned.
    """

    def __init__(self):
        self.data = {}
        self.ttls = {}
        self.scans = 0

    def set(self, key, value):
        self.data[key] = value
        return True

    def expire(self, key, seconds):
        self.ttls[key] = seconds
        return key in self.data

    def get(self, key):
        return self.data.get(key)

    def delete(self, *keys):
        return sum(
            self.data.pop(key.decode() if isinstance(key, bytes) else key, None)
            is not None
            for key in keys
        )

    def keys(self, pattern="*"):
        return [key.encode() for key in self.data if fnmatchcase(key, pattern)]

    def scan_iter(self, match=None, count=None):
        self.scans += 1
        yield from self.keys(match or "*")
