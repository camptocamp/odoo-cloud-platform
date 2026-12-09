# Copyright 2016-2024 Camptocamp SA
# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl.html)

import builtins
import json
import logging
import math
import time
from typing import TypeAlias

from odoo.http.session import (
    SESSION_LIFETIME,
    STORED_SESSION_BYTES,
    Session,
    SessionStore,
    _session_identifier_re,
)
from odoo.tools import split_every

from . import json_encoding

# this was equal to the duration of the session garbage collector in
# odoo.http.session_gc()
DEFAULT_SESSION_TIMEOUT_ANONYMOUS = 60 * 60 * 3  # 3 hours in seconds
# number of keys walked by redis per SCAN round trip, and of keys per DEL
SCAN_COUNT = 5000

_logger = logging.getLogger(__name__)


# Many parts of the session store API operate not on full session keys, but only
# the first n characters of them (see odoo.http.session.STORED_SESSION_BYTES).
# In particular used by Devices, but Odoo in general seems to promise that this
# partial sid will be safe to store in the database, and can be used to later
# find sessions, even if those sessions are actually longer.
PartialSid: TypeAlias = str


class RedisSessionStore(SessionStore):
    """SessionStore that saves session to redis"""

    def __init__(
        self,
        path=None,
        session_cls=Session,
        *,
        redis,
        prefix="",
        expiration=None,
        anon_expiration=None,
    ):
        super().__init__(path=path, session_cls=session_cls)
        self.redis = redis
        if expiration is None:
            self.expiration = SESSION_LIFETIME
        else:
            self.expiration = expiration
        if anon_expiration is None:
            self.anon_expiration = DEFAULT_SESSION_TIMEOUT_ANONYMOUS
        else:
            self.anon_expiration = anon_expiration
        self.prefix = "session:"
        if prefix:
            self.prefix = f"{self.prefix}:{prefix}:"

    def build_key(self, sid):
        return f"{self.prefix}{sid}"

    def get_session_expiration(self, session):
        """Return the number of seconds the session must be kept in redis."""
        if "deletion_time" in session:
            # The session was replaced by a soft rotation (see
            # odoo.http.session.SessionStore.rotate): deletion_time is the
            # timestamp after which it is no longer valid, so keep it only for
            # the time left. Redis needs a TTL of at least 1 second.
            return max(math.ceil(session["deletion_time"] - time.time()), 1)
        # Allow to set a custom expiration for a session, in seconds, such as
        # a very short one for monitoring requests. Any other value falls back
        # to the expiration of the store.
        expiration = session.get("expiration")
        if expiration and isinstance(expiration, int):
            return expiration
        return self.expiration if session.uid else self.anon_expiration

    def save(self, session):
        key = self.build_key(session.sid)
        expiration = self.get_session_expiration(session)
        if _logger.isEnabledFor(logging.DEBUG):
            if session.uid:
                user_msg = f"user '{session.login}' (id: {session.uid})"
            else:
                user_msg = "anonymous user"
            _logger.debug(
                f"saving session with key '{key}' and "
                f"expiration of {expiration} seconds for {user_msg}"
            )

        data = json.dumps(dict(session), cls=json_encoding.SessionEncoder).encode(
            "utf-8"
        )
        if self.redis.set(key, data):
            return self.redis.expire(key, expiration)

    def delete(self, session):
        key = self.build_key(session.sid)
        _logger.debug(f"deleting session with key {key}")
        return self.redis.delete(key)

    def get(self, sid, *, keep_sid=False):
        if not self.is_valid_session_id(sid):
            _logger.debug(
                f"session with invalid sid '{sid}' has been asked, returning a new one"
            )
            return self.new()

        key = self.build_key(sid)
        saved = self.redis.get(key)
        if not saved:
            if keep_sid:
                _logger.debug(
                    f"session with non-existent key '{key}' has been asked, "
                    "returning an empty one"
                )
                return self.session_cls({}, sid, new=False)
            _logger.debug(
                f"session with non-existent key '{key}' has been asked, "
                "returning a new one"
            )
            return self.new()
        try:
            data = json.loads(saved.decode("utf-8"), cls=json_encoding.SessionDecoder)
        except ValueError:
            _logger.debug(
                f"session for key '{key}' has been asked but its json "
                "content could not be read, it has been reset"
            )
            data = {}
        return self.session_cls(data, sid, new=False)

    def list(self):
        keys = self.redis.keys(f"{self.prefix}*")
        _logger.debug("a listing redis keys has been called")
        return [key[len(self.prefix) :] for key in keys]

    def vacuum(self, *args, **kwargs):
        """Do not garbage collect the sessions

        Redis keys are automatically cleaned at the end of their
        expiration.
        """
        return

    def delete_old_sessions(self, session):
        """
        # Deletion of rotated sessions is handled by updating the sessions'
        # expiry based on deletion_time in save(), so this method is redundant
        # when using a redis store.

        # While this method is not part of the generic SessionStore API, it is
        # defined on the file session store, and is used by the Session itself
        # as part of the session rotation (see odoo.http.session.check).
        """
        return

    def get_missing_session_identifiers(
        self, identifiers: builtins.list[PartialSid]
    ) -> set[PartialSid]:
        """
        Given a list of partial session ids, return a set of those session ids
        which no longer exist in the keystore.

        While this method is not part of the generic SessionStore API, it is
        defined on the file session store, and is used by Odoo's devices to
        figure out what needs to be revoked
        (see odoo.addons.base.models.res_device.ResDeviceLog.__update_revoked).
        """
        # Walk the keys once, whatever the number of identifiers: KEYS (or a
        # SCAN) per identifier walks the whole keyspace each time, which
        # blocks a redis shared by many databases.
        return set(identifiers) - {
            self._session_identifier(key) for key in self._scan_session_keys()
        }

    def delete_from_identifiers(self, identifiers: builtins.list[PartialSid]):
        """
        Given a list of partial session ids, remove any that are in the session store.

        While this method is not part of the generic SessionStore API, it is
        defined on the file session store, and is used by devices when revoking
        device sessions (see odoo.addons.base.models.res_device.ResDevice._revoke).
        """
        valid_identifiers = set()
        for identifier in identifiers:
            # Avoid removing a session if it does not match an identifier. See this same
            # comment in odoo.http.session.SessionStore.delete_from_identifiers.
            if not _session_identifier_re.match(identifier):
                continue
            valid_identifiers.add(identifier)
        if not valid_identifiers:
            return
        # Walk the keys once, and compare their identifier part: identifiers
        # are never used to build a search pattern.
        keys_to_unlink = [
            key
            for key in self._scan_session_keys()
            if self._session_identifier(key) in valid_identifiers
        ]
        for keys in split_every(SCAN_COUNT, keys_to_unlink):
            self.redis.delete(*keys)

    def _scan_session_keys(self):
        """Iterate over the keys of the sessions of this store."""
        return self.redis.scan_iter(match=f"{self.prefix}*", count=SCAN_COUNT)

    def _session_identifier(self, key):
        """Return the identifier stored by res.device.log of a session key."""
        sid = key.decode()[len(self.prefix) :]
        return sid[:STORED_SESSION_BYTES]
