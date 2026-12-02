# Copyright 2026 Camptocamp SA (https://www.camptocamp.com).
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

import importlib
import os
from datetime import datetime, timedelta
from unittest.mock import patch

from odoo.http import SESSION_DELETION_TIMER, Session
from odoo.tests import freeze_time

from odoo.addons.base.tests.common import BaseCommon
from odoo.addons.session_redis import http as session_redis_http
from odoo.addons.session_redis.session import RedisSessionStore

from .common import FakeRedis

EXPIRATION = 3600
ANON_EXPIRATION = 600


@freeze_time("2026-01-01 12:00:00")
class TestSessionExpiration(BaseCommon):
    """Expiration given to the sessions saved in redis."""

    def setUp(self):
        super().setUp()
        self.redis = FakeRedis()
        self.store = RedisSessionStore(
            redis=self.redis,
            prefix="test",
            session_class=Session,
            expiration=EXPIRATION,
            anon_expiration=ANON_EXPIRATION,
        )

    def _new_session(self, uid=None):
        session = self.store.new()
        session.uid = uid
        return session

    def _ttl(self, session):
        return self.redis.ttls[self.store.build_key(session.sid)]

    def _soft_rotate(self, session):
        """Rotate the session the way Odoo does, return the old one."""
        old_sid = session.sid
        self.store.rotate(session, self.env, soft=True)
        return self.store.get(old_sid)

    def test_expiration(self):
        """Sessions expire after the expiration of the store."""
        user_session = self._new_session(uid=self.env.uid)
        anonymous_session = self._new_session()
        self.store.save(user_session)
        self.store.save(anonymous_session)
        self.assertEqual(self._ttl(user_session), EXPIRATION)
        self.assertEqual(self._ttl(anonymous_session), ANON_EXPIRATION)

    def test_soft_rotation(self):
        """The rotated session is only kept for the deletion timer.

        Scenario:
            1. Save the session of a logged in user.
            2. Rotate it, as done when it is older than the rotation interval.
        Expected:
            - The old session expires after the deletion timer (2 minutes).
            - The new session gets the usual expiration of the store.
        """
        session = self._new_session(uid=self.env.uid)
        self.store.save(session)
        old_session = self._soft_rotate(session)
        self.assertNotEqual(old_session.sid, session.sid)
        self.assertEqual(self._ttl(old_session), SESSION_DELETION_TIMER)
        self.assertEqual(self._ttl(session), EXPIRATION)

    def test_soft_rotation_anonymous(self):
        """The rotated anonymous session is only kept for the deletion timer."""
        session = self._new_session()
        self.store.save(session)
        old_session = self._soft_rotate(session)
        self.assertEqual(self._ttl(old_session), SESSION_DELETION_TIMER)
        self.assertEqual(self._ttl(session), ANON_EXPIRATION)

    def test_rotated_session_saved_again(self):
        """A rotated session saved again keeps the time left before its deletion.

        Scenario:
            1. Rotate the session of a logged in user.
            2. A minute later, a concurrent request saves the old session again.
            3. Five minutes later, it is saved once more.
        Expected:
            - The old session expires one minute after the second save.
            - Past its deletion time, it expires after 1 second.
        """
        session = self._new_session(uid=self.env.uid)
        self.store.save(session)
        old_session = self._soft_rotate(session)
        with freeze_time(datetime(2026, 1, 1, 12) + timedelta(minutes=1)):
            self.store.save(old_session)
            self.assertEqual(self._ttl(old_session), SESSION_DELETION_TIMER - 60)
        with freeze_time(datetime(2026, 1, 1, 12) + timedelta(minutes=5)):
            self.store.save(old_session)
            self.assertEqual(self._ttl(old_session), 1)

    def test_custom_expiration(self):
        """A session can have its own expiration, in seconds."""
        for uid in (self.env.uid, None):
            with self.subTest(uid=uid):
                session = self._new_session(uid=uid)
                session["expiration"] = 1
                self.store.save(session)
                self.assertEqual(self._ttl(session), 1)

    def test_invalid_custom_expiration(self):
        """A session's own expiration that is not a number of seconds is ignored.

        The session gets the expiration of the store instead, the one of the
        logged in users or the one of the anonymous sessions.
        """
        for uid, expected in ((self.env.uid, EXPIRATION), (None, ANON_EXPIRATION)):
            for value in ("1", 1.5):
                with self.subTest(uid=uid, value=value):
                    session = self._new_session(uid=uid)
                    session["expiration"] = value
                    self.store.save(session)
                    self.assertEqual(self._ttl(session), expected)

    def _reload_http(self, **environ):
        """Read the configuration of the module again, with these variables."""
        self.addCleanup(importlib.reload, session_redis_http)
        with patch.dict(os.environ, environ):
            importlib.reload(session_redis_http)

    def test_configured_expirations(self):
        """The expirations configured in the environment are numbers of seconds."""
        self._reload_http(
            ODOO_SESSION_REDIS_EXPIRATION="3600",
            ODOO_SESSION_REDIS_EXPIRATION_ANONYMOUS="600",
        )
        self.assertEqual(session_redis_http.expiration, 3600)
        self.assertEqual(session_redis_http.anon_expiration, 600)

    def test_invalid_configured_expiration(self):
        """An expiration configured with something else than seconds is refused."""
        for variable in (
            "ODOO_SESSION_REDIS_EXPIRATION",
            "ODOO_SESSION_REDIS_EXPIRATION_ANONYMOUS",
        ):
            with self.subTest(variable=variable), self.assertRaises(ValueError):
                self._reload_http(**{variable: "3h"})
