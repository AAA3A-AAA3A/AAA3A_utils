"""Exercise `SentryHelper` against whatever `sentry-sdk` is installed.

Nothing here can reach the network: the helper's DSN is replaced and every client gets a transport
that only records the envelopes it is given.

Run with: python -m unittest discover -s tests -v
"""

import copy
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import sentry_sdk
from sentry_sdk.transport import Transport

from AAA3A_utils import sentry as sentry_module
from AAA3A_utils.sentry import SentryHelper
from redbot.core import commands

# Shaped like a bot token, assembled here so that no token-looking literal sits in the source.
TOKEN = ".".join(("NzkyMjY5NTY5MDc0NjQzMDc5", "GAbCdE", "abcdefghijklmnopqrstuvwxyz012345678"))


class RecordingTransport(Transport):
    """Keeps the envelopes it is given instead of sending them."""

    def __init__(self):
        super().__init__()
        self.envelopes = []

    def capture_envelope(self, envelope):
        self.envelopes.append(envelope)

    def flush(self, timeout, callback=None):
        pass

    def kill(self):
        pass

    def items(self, kind):
        return [item for envelope in self.envelopes for item in envelope.items if item.type == kind]

    def events(self):
        return [item.payload.json for item in self.items("event")]


class _Call:
    """What `config.group.value` returns when called: awaitable, and an async context manager."""

    def __init__(self, store, key):
        self.store, self.key = store, key

    def __await__(self):
        async def get():
            return self.store[self.key]

        return get().__await__()

    async def __aenter__(self):
        return self.store[self.key]

    async def __aexit__(self, *exc):
        return False


class _Node:
    """A group of settings: attribute access gives a sub-group or a value."""

    def __init__(self, data):
        self._data = data

    def __getattr__(self, name):
        value = self._data[name]
        return _Node(value) if isinstance(value, dict) else _Value(self._data, name)


class _Value:
    def __init__(self, data, key):
        self._data, self._key = data, key

    def __call__(self):
        return _Call(self._data, self._key)

    async def set(self, value):
        self._data[self._key] = value


class FakeConfig(_Node):
    """Just enough of Red's `Config` for the helper: nested globals that can be read and set."""

    def __init__(self):
        super().__init__({})

    def register_global(self, **defaults):
        self._data.update(copy.deepcopy(defaults))


def make_cog(name):
    return SimpleNamespace(qualified_name=name, __version__="1.2.3", __commit__="abc123")


def make_context(cog):
    return SimpleNamespace(
        cog=cog,
        command=SimpleNamespace(qualified_name="do-thing"),
        permissions=discord.Permissions(8),
        bot_permissions=discord.Permissions(1),
    )


class SentryHelperTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.transport = RecordingTransport()
        real_client = sentry_sdk.Client
        for patcher in (
            patch.object(sentry_module, "SENTRY_DSN", "https://public@sentry.invalid/1"),
            patch.object(sentry_module, "Loop", MagicMock()),
            patch.object(
                sentry_sdk,
                "Client",
                lambda **kwargs: real_client(transport=self.transport, **kwargs),
            ),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

        owner = SimpleNamespace(
            qualified_name="AAA3A_utils",
            config=FakeConfig(),
            loops=[],
            logger=MagicMock(),
        )
        self.bot = SimpleNamespace(http=SimpleNamespace(token=TOKEN), send_to_owners=AsyncMock())
        owner.bot = self.bot
        self.helper = SentryHelper(self.bot, owner)
        await self.helper.ready.wait()
        self.cog = make_cog("MyCog")

    async def capture(self, error, cog=None, **kwargs):
        cog = cog or self.cog
        return await self.helper.send_command_error(
            make_context(cog),
            commands.CommandInvokeError(error),
            **kwargs,
        )


class ScopeTests(SentryHelperTestCase):
    async def test_each_cog_gets_its_own_scope_and_it_is_reused(self):
        mine = await self.helper.get_sentry_scope(self.cog)
        other = await self.helper.get_sentry_scope(make_cog("OtherCog"))
        self.assertIs(await self.helper.get_sentry_scope(self.cog), mine)
        self.assertIsNot(mine, other)
        self.assertIsNot(mine.client, other.client)

    async def test_unloading_a_cog_closes_and_forgets_its_scope(self):
        scope = await self.helper.get_sentry_scope(self.cog)
        self.assertIs(await self.helper.cog_unload(self.cog), scope)
        self.assertNotIn("MyCog", self.helper.scopes)
        self.assertIsNone(scope.client.transport)  # Closed: nothing more can be sent.
        self.assertIsNone(await self.helper.cog_unload(self.cog))


class CaptureTests(SentryHelperTestCase):
    async def test_errors_are_not_sent_unless_enabled(self):
        self.assertIs(await self.capture(ValueError("boom")), False)
        self.assertEqual(self.transport.events(), [])

    async def test_enabled_errors_are_captured_with_context(self):
        await self.helper.enable_sentry()
        event_id = await self.capture(ValueError("boom"))
        self.assertIsInstance(event_id, str)
        (event,) = self.transport.events()
        self.assertEqual(event["event_id"], event_id)
        self.assertEqual(event["exception"]["values"][0]["type"], "ValueError")
        self.assertEqual(event["release"], "AAA3A-cogs|MyCog@1.2.3|abc123")
        self.assertEqual(event["tags"]["cog_name"], "MyCog")
        self.assertEqual(event["tags"]["cog_version"], "1.2.3")
        self.assertEqual(event["user"], {"id": self.helper.uuid})
        self.assertEqual(event["extra"]["user_permissions_dict"]["administrator"], True)
        self.assertEqual(event["extra"]["bot_permissions_dict"]["create_instant_invite"], True)
        self.assertIn(
            "Error in [text] command 'do-thing'.",
            [crumb["message"] for crumb in event["breadcrumbs"]["values"]],
        )

    async def test_the_bot_token_never_leaves_the_machine(self):
        await self.helper.enable_sentry()
        await self.capture(RuntimeError(f"Login failed with {TOKEN}"))
        (event,) = self.transport.events()
        self.assertNotIn(TOKEN, str(event))
        self.assertIn("[BOT_TOKEN]", str(event))

    async def test_manual_sending_works_while_disabled(self):
        event_id = await self.capture(ValueError("boom"), manually=True)
        self.assertIsInstance(event_id, str)
        self.assertEqual(len(self.transport.events()), 1)

    async def test_extras_do_not_leak_into_the_next_error(self):
        await self.helper.enable_sentry()
        await self.capture(ValueError("first"))
        scope = await self.helper.get_sentry_scope(self.cog)
        self.assertEqual(scope._extras, {})

    async def test_cogs_do_not_share_clients_or_tags(self):
        await self.helper.enable_sentry()
        await self.capture(ValueError("a"))
        await self.capture(ValueError("b"), cog=make_cog("OtherCog"))
        tags = sorted(event["tags"]["cog_name"] for event in self.transport.events())
        self.assertEqual(tags, ["MyCog", "OtherCog"])

    async def test_capturing_leaves_the_applications_own_sentry_untouched(self):
        before = sentry_sdk.Scope.get_current_scope()
        await self.helper.enable_sentry()
        await self.capture(ValueError("boom"))
        self.assertIs(sentry_sdk.Scope.get_current_scope(), before)
        self.assertFalse(sentry_sdk.get_client().is_active())

    async def test_non_command_errors_are_ignored(self):
        await self.helper.enable_sentry()
        ctx = make_context(self.cog)
        self.assertIs(
            await self.helper.send_command_error(ctx, commands.CommandError("nope")),
            False,
        )
        self.assertEqual(self.transport.events(), [])


class SessionTests(SentryHelperTestCase):
    async def test_sessions_are_reported_when_enabled(self):
        await self.helper.enable_sentry()
        await self.helper.get_sentry_scope(self.cog)
        await self.helper.periodic_session_restart()
        await self.helper.cog_unload(self.cog)
        self.assertTrue(self.transport.items("session") or self.transport.items("sessions"))

    async def test_nothing_is_reported_when_disabled(self):
        await self.helper.get_sentry_scope(self.cog)
        await self.helper.periodic_session_restart()  # Does nothing while disabled.
        await self.helper.disable_sentry()
        await self.helper.cog_unload(self.cog)
        self.assertEqual(self.transport.items("event"), [])


class RemoveSensitiveDataTests(SentryHelperTestCase):
    async def test_ids_ips_and_invites_are_scrubbed(self):
        event = {
            "message": "user 123456789012345678 from 192.168.1.20 via discord.gg/abcdef",
            TOKEN: [f"token={TOKEN}"],
        }
        cleaned = self.helper.remove_sensitive_data(event)
        text = str(cleaned)
        self.assertNotIn("123456789012345678", text)
        self.assertNotIn("192.168.1.20", text)
        self.assertNotIn("abcdef", text)
        self.assertNotIn(TOKEN, text)


if __name__ == "__main__":
    unittest.main()
