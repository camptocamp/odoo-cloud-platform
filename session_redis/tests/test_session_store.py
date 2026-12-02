# Copyright 2026 Camptocamp SA
# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl.html)

from datetime import timedelta
from fnmatch import fnmatchcase

import odoo.http
from odoo import fields
from odoo.http import Session
from odoo.tests import BaseCase

from odoo.addons.base.tests.common import BaseCommon
from odoo.addons.session_redis.session import RedisSessionStore

# res.device.log identifier of a session from odoo.http.FilesystemSessionStore,
# e.g. written before switching to this store
FILESYSTEM_IDENTIFIER = "Ab-_" * 10 + "Zz"
# user of the sessions saved by the store-only tests, which have no database
SESSION_UID = 2


class FakeRedis:
    """In-memory stand-in for the redis client, glob patterns via fnmatch.

    Like the real client, it returns the keys as bytes.
    """

    def __init__(self):
        self.data = {}
        self.scans = 0

    def set(self, key, value):
        self.data[key] = value
        return True

    def expire(self, key, seconds):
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


class TestRedisSessionStore(BaseCase):
    """Session store methods used by the devices, on a fake redis."""

    def setUp(self):
        super().setUp()
        self.redis = FakeRedis()
        self.store = RedisSessionStore(
            redis=self.redis, prefix="test", session_class=Session
        )

    def _saved_session(self, store=None):
        store = store or self.store
        session = store.new()
        session.uid = SESSION_UID
        store.save(session)
        return session

    def test_get_missing_session_identifiers(self):
        """Only the devices whose session is gone are reported as missing.

        Scenario:
            1. Save a session in the store.
            2. Ask which of these devices have lost their session: the one of
               the saved session, one whose session never existed, and one of
               a session kept on the filesystem before switching to redis.
        Expected:
            - The device of the saved session is not reported.
            - The two other devices are reported as missing.
        """
        alive = self._saved_session()
        gone = self.store.generate_key()
        missing = self.store.get_missing_session_identifiers(
            [alive.sid[:42], gone[:42], FILESYSTEM_IDENTIFIER]
        )
        self.assertEqual(missing, {gone[:42], FILESYSTEM_IDENTIFIER})

    def test_delete_from_identifiers(self):
        """Revoking devices only deletes their own session.

        Scenario:
            1. Save two sessions in the store, and a session with the same id
               as the first one in a store of another database (another
               prefix in the same redis).
            2. Revoke the device of the first session, along with malformed
               identifiers: a truncated one, wildcards and a filesystem one.
        Expected:
            - Only the first session is deleted.
            - The second session and the one of the other database are kept.
        """
        victim = self._saved_session()
        bystander = self._saved_session()
        other_store = RedisSessionStore(
            redis=self.redis, prefix="other", session_class=Session
        )
        other = other_store.new()
        other.sid = victim.sid
        other_store.save(other)

        self.store.delete_from_identifiers(
            [
                victim.sid[:42],
                # invalid identifiers, must never be used as a pattern
                bystander.sid[:39],
                "*",
                "?" * 40,
                "[0-9a-f]" * 5,
                FILESYSTEM_IDENTIFIER,
            ]
        )

        self.assertEqual(
            set(self.redis.data),
            {
                self.store.build_key(bystander.sid),
                other_store.build_key(victim.sid),
            },
        )

    def test_identifier_methods_walk_the_keys_once(self):
        """Checking or revoking many devices walks the session keys once.

        Scenario:
            1. Save three sessions in the store.
            2. Ask which of fifty devices have lost their session.
            3. Revoke twenty devices.
            4. Revoke devices with malformed identifiers only.
        Expected:
            - Checking the devices walks the keys of redis once.
            - Revoking them walks the keys once more.
            - Malformed identifiers alone do not walk the keys at all.
        """
        sessions = [self._saved_session() for __ in range(3)]
        identifiers = [session.sid for session in sessions] + [
            self.store.generate_key() for __ in range(47)
        ]
        self.store.get_missing_session_identifiers(identifiers)
        self.assertEqual(self.redis.scans, 1)
        self.store.delete_from_identifiers(identifiers[:20])
        self.assertEqual(self.redis.scans, 2)
        self.assertFalse(self.redis.data)
        self.store.delete_from_identifiers(["*", FILESYSTEM_IDENTIFIER])
        self.assertEqual(self.redis.scans, 2)

    def test_store_without_prefix_ignores_other_prefixes(self):
        """A store without prefix never touches the sessions of other stores.

        Scenario:
            1. Save a session in a store with a prefix.
            2. With a store without prefix in the same redis, whose keys are
               a prefix of the other ones, check and revoke that device.
        Expected:
            - The store without prefix reports the device as missing.
            - The session of the store with a prefix is kept.
        """
        session = self._saved_session()
        unprefixed_store = RedisSessionStore(redis=self.redis, session_class=Session)
        self.assertEqual(
            unprefixed_store.get_missing_session_identifiers([session.sid]),
            {session.sid},
        )
        unprefixed_store.delete_from_identifiers([session.sid])
        self.assertEqual(set(self.redis.data), {self.store.build_key(session.sid)})

    def test_rotate_clears_should_rotate(self):
        """Rotating a session replaces it and is not asked again.

        Scenario:
            1. Save a session in the store and flag it to be rotated.
            2. Rotate it.
        Expected:
            - The session gets a new id, saved in the store.
            - The session under the old id is deleted.
            - The session is no longer flagged to be rotated.
        """
        session = self._saved_session()
        old_sid = session.sid
        session.should_rotate = True
        self.store.rotate(session, None)
        self.assertFalse(session.should_rotate)
        self.assertNotEqual(session.sid, old_sid)
        self.assertNotIn(self.store.build_key(old_sid), self.redis.data)
        self.assertIn(self.store.build_key(session.sid), self.redis.data)


class TestDeviceRevocation(BaseCommon):
    """Device revocation and autovacuum, with the sessions in a fake redis."""

    def setUp(self):
        super().setUp()
        self.redis = FakeRedis()
        self.store = RedisSessionStore(redis=self.redis, session_class=Session)
        self.patch(odoo.http.root, "session_store", self.store)

    def _logs(self, identifiers, last_activity):
        return self.env["res.device.log"].create(
            [
                {
                    "session_identifier": identifier,
                    "user_id": self.env.uid,
                    "platform": "linux",
                    "browser": "firefox",
                    "ip_address": "127.0.0.1",
                    "first_activity": last_activity,
                    "last_activity": last_activity,
                    "revoked": False,
                }
                for identifier in identifiers
            ]
        )

    def _saved_session(self):
        session = self.store.new()
        session.uid = self.env.uid
        self.store.save(session)
        return session

    def test_autovacuum_revokes_logs_of_gone_sessions(self):
        """The autovacuum flags as revoked the devices whose session is gone.

        Scenario:
            1. Save a session in the store.
            2. Log three devices inactive for a month: the one of the saved
               session, one whose session no longer exists, and one of a
               session kept on the filesystem before switching to redis.
            3. Run the autovacuum.
        Expected:
            - The device of the saved session is not revoked.
            - The two other devices are revoked.
        """
        alive = self._saved_session()
        logs = self._logs(
            [alive.sid[:42], self.store.generate_key()[:42], FILESYSTEM_IDENTIFIER],
            fields.Datetime.now() - timedelta(days=30),
        )
        # the autovacuum commits after each batch
        self.patch(self.env.cr, "commit", lambda: None)
        self.env["res.device.log"]._ResDeviceLog__update_revoked()
        self.assertEqual(logs.mapped("revoked"), [False, True, True])

    def test_revoke_device_deletes_its_session_only(self):
        """Revoking a device logs it out and leaves the other devices alone.

        Scenario:
            1. Save two sessions in the store and log a device for each.
            2. Revoke the device of the first session.
        Expected:
            - The first session is deleted, the second one is kept.
            - Only the first device is flagged as revoked.
        """
        victim = self._saved_session()
        bystander = self._saved_session()
        logs = self._logs([victim.sid[:42], bystander.sid[:42]], fields.Datetime.now())
        self.env.flush_all()
        device = self.env["res.device"].search(
            [("session_identifier", "=", victim.sid[:42])]
        )
        device._revoke()
        self.assertEqual(set(self.redis.data), {self.store.build_key(bystander.sid)})
        self.assertEqual(logs.mapped("revoked"), [True, False])
