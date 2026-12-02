# Copyright 2026 Camptocamp SA
# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl.html)

from datetime import timedelta
from fnmatch import fnmatchcase

import odoo.http
from odoo import fields
from odoo.http import STORED_SESSION_BYTES, Session
from odoo.tests import BaseCase

from odoo.addons.base.tests.common import BaseCommon
from odoo.addons.session_redis.session import RedisSessionStore

# res.device.log identifier of a session that never was in redis, e.g. kept by
# odoo.http.FilesystemSessionStore before switching to this store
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


def device_identifier(session):
    """Return the part of the session id stored in res.device.log."""
    return session.sid[:STORED_SESSION_BYTES]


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

    def _saved_successor(self, session):
        """Save the session that a soft rotation of ``session`` would create."""
        successor = self.store.new()
        successor.update(session)
        successor.sid = (
            device_identifier(session)
            + self.store.generate_key()[STORED_SESSION_BYTES:]
        )
        self.store.save(successor)
        return successor

    def test_get_missing_session_identifiers(self):
        """Only the devices whose session is gone are reported as missing.

        Scenario:
            1. Save a session in the store.
            2. Rotate another session softly, and delete the session it was
               rotated from, so only the new one remains.
            3. Ask which of these devices have lost their session: the two
               above, one whose session never existed, and one of a session
               that was never stored in redis.
        Expected:
            - The two devices with a session in the store are not reported.
            - The two other devices are reported as missing.
        """
        alive = self._saved_session()
        rotated = self._saved_session()
        self._saved_successor(rotated)
        self.store.delete(rotated)
        gone = self.store.generate_key()
        missing = self.store.get_missing_session_identifiers(
            [
                device_identifier(alive),
                device_identifier(rotated),
                gone[:STORED_SESSION_BYTES],
                FILESYSTEM_IDENTIFIER,
            ]
        )
        self.assertEqual(missing, {gone[:STORED_SESSION_BYTES], FILESYSTEM_IDENTIFIER})

    def test_delete_from_identifiers(self):
        """Revoking a device deletes its sessions and only them.

        Scenario:
            1. Save two sessions in the store, rotate the first one softly
               (both its old and its new session are still in the store), and
               save a session with the same id as the first one in the store
               of another database (another prefix in the same redis).
            2. Revoke the device of the first session.
        Expected:
            - The old and the new session of the first device are deleted.
            - The second session and the one of the other database are kept.
        """
        victim = self._saved_session()
        successor = self._saved_successor(victim)
        bystander = self._saved_session()
        other_store = RedisSessionStore(
            redis=self.redis, prefix="other", session_class=Session
        )
        other = other_store.new()
        other.sid = victim.sid
        other_store.save(other)
        self.assertIn(self.store.build_key(successor.sid), self.redis.data)

        self.store.delete_from_identifiers([device_identifier(victim)])

        self.assertEqual(
            set(self.redis.data),
            {
                self.store.build_key(bystander.sid),
                other_store.build_key(victim.sid),
            },
        )

    def test_delete_from_identifiers_rejects_invalid_identifiers(self):
        """Malformed identifiers are refused instead of deleting sessions.

        Scenario:
            1. Save a session in the store.
            2. Try to revoke devices with malformed identifiers, one at a
               time: a truncated one, wildcards and a character range that
               would match the session if used as a search pattern.
        Expected:
            - Each attempt is refused with an error.
            - The session is still in the store.
        """
        session = self._saved_session()
        for invalid in (
            device_identifier(session)[:-1],
            "*",
            "*" * STORED_SESSION_BYTES,
            "?" * STORED_SESSION_BYTES,
            f"[{device_identifier(session)[0]}]{device_identifier(session)[1:-3]}",
        ):
            with self.subTest(identifier=invalid):
                with self.assertRaisesRegex(ValueError, "Identifier format incorrect"):
                    self.store.delete_from_identifiers([invalid])
        self.assertEqual(set(self.redis.data), {self.store.build_key(session.sid)})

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
            - Malformed identifiers are refused without walking the keys.
        """
        sessions = [self._saved_session() for __ in range(3)]
        identifiers = [device_identifier(session) for session in sessions] + [
            self.store.generate_key()[:STORED_SESSION_BYTES] for __ in range(47)
        ]
        self.store.get_missing_session_identifiers(identifiers)
        self.assertEqual(self.redis.scans, 1)
        self.store.delete_from_identifiers(identifiers[:20])
        self.assertEqual(self.redis.scans, 2)
        self.assertFalse(self.redis.data)
        with self.assertRaisesRegex(ValueError, "Identifier format incorrect"):
            self.store.delete_from_identifiers(["*"])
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
            unprefixed_store.get_missing_session_identifiers(
                [device_identifier(session)]
            ),
            {device_identifier(session)},
        )
        unprefixed_store.delete_from_identifiers([device_identifier(session)])
        self.assertEqual(set(self.redis.data), {self.store.build_key(session.sid)})


class TestSessionRotation(BaseCommon):
    """Session rotation in the redis store."""

    def setUp(self):
        super().setUp()
        self.redis = FakeRedis()
        self.store = RedisSessionStore(
            redis=self.redis, prefix="test", session_class=Session
        )

    def _saved_session(self):
        session = self.store.new()
        session.uid = self.env.uid
        self.store.save(session)
        return session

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
        self.store.rotate(session, self.env)
        self.assertFalse(session.should_rotate)
        self.assertNotEqual(session.sid, old_sid)
        self.assertNotIn(self.store.build_key(old_sid), self.redis.data)
        self.assertIn(self.store.build_key(session.sid), self.redis.data)

    def test_soft_rotation_keeps_the_device(self):
        """A soft rotation keeps the session found by its device.

        Scenario:
            1. Save a session in the store.
            2. Rotate it softly, as done periodically for logged in users.
        Expected:
            - The new session id starts like the old one, so the device stays
              the same.
            - Both sessions are in the store until the old one expires.
            - The device is not reported as missing.
        """
        session = self._saved_session()
        old_sid = session.sid
        self.store.rotate(session, self.env, soft=True)
        self.assertNotEqual(session.sid, old_sid)
        self.assertEqual(device_identifier(session), old_sid[:STORED_SESSION_BYTES])
        self.assertEqual(
            set(self.redis.data),
            {self.store.build_key(old_sid), self.store.build_key(session.sid)},
        )
        self.assertFalse(
            self.store.get_missing_session_identifiers([device_identifier(session)])
        )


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
               session that was never stored in redis.
            3. Run the autovacuum.
        Expected:
            - The device of the saved session is not revoked.
            - The two other devices are revoked.
        """
        alive = self._saved_session()
        logs = self._logs(
            [
                device_identifier(alive),
                self.store.generate_key()[:STORED_SESSION_BYTES],
                FILESYSTEM_IDENTIFIER,
            ],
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
        logs = self._logs(
            [device_identifier(victim), device_identifier(bystander)],
            fields.Datetime.now(),
        )
        self.env.flush_all()
        device = self.env["res.device"].search(
            [("session_identifier", "=", device_identifier(victim))]
        )
        device._revoke()
        self.assertEqual(set(self.redis.data), {self.store.build_key(bystander.sid)})
        self.assertEqual(logs.mapped("revoked"), [True, False])
