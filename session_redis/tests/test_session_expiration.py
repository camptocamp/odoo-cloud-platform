# Copyright 2026 Camptocamp SA (https://www.camptocamp.com).
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

from datetime import datetime, timedelta

from odoo.http import SESSION_DELETION_TIMER, Session
from odoo.tests import freeze_time

from odoo.addons.base.tests.common import BaseCommon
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
