import asyncio
import os
import sys
import types
import unittest
from unittest.mock import AsyncMock, MagicMock, patch


telegram = types.ModuleType("telegram")
telegram.Update = object
telegram_ext = types.ModuleType("telegram.ext")
for name in ["ApplicationBuilder", "CommandHandler", "MessageHandler", "ContextTypes", "filters"]:
    setattr(telegram_ext, name, object())
openai = types.ModuleType("openai")
openai.OpenAI = MagicMock
sys.modules.setdefault("telegram", telegram)
sys.modules.setdefault("telegram.ext", telegram_ext)
sys.modules.setdefault("openai", openai)

import bot
from client_identity import ClientIdentity, ClientIdentityError


class FakeMessage:
    def __init__(self, text=""):
        self.text = text
        self.replies = []

    async def reply_text(self, text):
        self.replies.append(text)


class FakeUpdate:
    def __init__(self, text="", user_id=123):
        self.message = FakeMessage(text)
        self.effective_user = types.SimpleNamespace(id=user_id, is_bot=False)
        self.effective_chat = types.SimpleNamespace(id=user_id)


class BotSafeClientActionsTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict("os.environ", {
            "APP_ENV": "testing", "TELEGRAM_OWNER_IDS": "7", "TELEGRAM_ALLOWED_CHAT_IDS": "7",
        }, clear=True))
        self.enterContext(patch.dict(bot.pending_client_actions, clear=True))
        self.enterContext(patch.dict(bot.pending_deletions, clear=True))
        self.client = {
            "name": "Alex Chen",
            "status": "active",
            "email": "alex@example.com",
            "phone": "555-0100",
        }

    async def test_voice_delete_creates_preview_without_deleting(self):
        update = FakeUpdate(user_id=7)
        fake_crm = MagicMock()
        fake_crm.resolve_client_identity.return_value = ClientIdentity("synthetic-id", "snapshot", "Alex Chen")
        with patch("bot.crm", fake_crm):
            handled = await bot.route_voice_intent(
                update,
                {"intent": "delete_client", "client_name": "Alex Chen", "fields": {}},
            )

        self.assertTrue(handled)
        fake_crm.delete_client_if_unchanged.assert_not_called()
        self.assertEqual(bot.pending_deletions[(7, 7)].display_name, "Alex Chen")
        self.assertIn("Permanently delete", update.message.replies[0])
        self.assertNotIn("synthetic-id", update.message.replies[0])
        self.assertNotIn("snapshot", update.message.replies[0])

    async def test_confirm_deletes_only_pending_resolved_client(self):
        bot.pending_deletions[(7, 7)] = bot.PendingDeletion(
            "token", 7, 7, "synthetic-id", "snapshot", "Alex Chen", 0, float("inf"), armed=True)
        update = FakeUpdate("/confirm_delete_client token", user_id=7)
        fake_crm = MagicMock()
        with patch("bot.crm", fake_crm):
            await bot.confirm_delete_client_command(update, None)

        fake_crm.delete_client_if_unchanged.assert_called_once()
        self.assertEqual(fake_crm.delete_client_if_unchanged.call_args.args, ("synthetic-id", "snapshot"))
        self.assertNotIn((7, 7), bot.pending_deletions)

    async def test_cancel_never_deletes(self):
        bot.pending_deletions[(7, 7)] = bot.PendingDeletion(
            "token", 7, 7, "synthetic-id", "snapshot", "Alex Chen", 0, float("inf"))
        update = FakeUpdate("/cancel_delete_client token", user_id=7)
        fake_crm = MagicMock()
        with patch("bot.crm", fake_crm):
            await bot.cancel_delete_client_command(update, None)

        fake_crm.delete_client_if_unchanged.assert_not_called()
        self.assertNotIn((7, 7), bot.pending_deletions)

    async def test_preview_races_do_not_arm_or_clear_newer_requests(self):
        crm = MagicMock()
        crm.resolve_client_identity.return_value = ClientIdentity("id", "snapshot", "Alex Chen")
        for old_delivery_fails in (False, True):
            with self.subTest(old_delivery_fails=old_delivery_fails), patch("bot.crm", crm):
                entered, release = asyncio.Event(), asyncio.Event()
                old = FakeUpdate(user_id=7)
                replies = []

                async def delay_preview(text):
                    replies.append(text)
                    if text.startswith("永久删除"):
                        entered.set()
                        await release.wait()
                        if old_delivery_fails:
                            raise RuntimeError("Synthetic delivery failure")

                old.message.reply_text = delay_preview
                task = asyncio.create_task(bot.prepare_delete_client(old, "Alex Chen"))
                try:
                    await asyncio.wait_for(entered.wait(), 2)
                    delivering = bot.pending_deletions[(7, 7)]
                    early = FakeUpdate(f"/confirm_delete_client {delivering.request_id}", user_id=7)
                    await bot.confirm_delete_client_command(early, None)
                    self.assertIn("Wait for", early.message.replies[0])
                    self.assertIs(bot.pending_deletions[(7, 7)], delivering)
                    if not old_delivery_fails:
                        correct = FakeUpdate(f"/cancel_delete_client {delivering.request_id}", user_id=7)
                        await bot.cancel_delete_client_command(correct, None)
                        self.assertFalse(bot.pending_deletions)
                    await bot.prepare_delete_client(FakeUpdate(user_id=7), "Alex Chen")
                    newest = bot.pending_deletions[(7, 7)]
                    self.assertNotEqual(newest.request_id, delivering.request_id)
                finally:
                    release.set()
                    await asyncio.wait_for(task, 2)
                self.assertIs(bot.pending_deletions[(7, 7)], newest)
                self.assertTrue(newest.armed)
                self.assertEqual(len(replies), 1)
        crm.delete_client_if_unchanged.assert_not_called()

    async def test_pending_preview_cannot_arm_after_expiry_or_observed_revocation(self):
        crm = MagicMock()
        crm.resolve_client_identity.return_value = ClientIdentity("id", "snapshot", "Alex Chen")
        for scenario in ("expiry", "revoked", "help", "tour"):
            with (self.subTest(scenario=scenario), patch("bot.crm", crm),
                  patch.dict(os.environ, {"TELEGRAM_ALLOWED_USER_IDS": "8",
                                           "TELEGRAM_ALLOWED_CHAT_IDS": "7,8",
                                           "TELEGRAM_CLIENT_DELETE_USER_IDS": "8"}),
                  patch("bot.monotonic", return_value=100) as clock,
                  patch("bot.pending_tours", {(8, 8)})):
                entered, release = asyncio.Event(), asyncio.Event()

                async def deliver(text):
                    entered.set()
                    await release.wait()

                update = FakeUpdate(user_id=8)
                update.message.reply_text = deliver
                task = asyncio.create_task(bot.prepare_delete_client(update, "Alex Chen"))
                try:
                    await asyncio.wait_for(entered.wait(), 2)
                    request = bot.pending_deletions[(8, 8)]
                    if scenario == "expiry":
                        clock.return_value = request.expires_at
                    else:
                        os.environ["TELEGRAM_CLIENT_DELETE_USER_IDS"] = ""
                        if scenario in ("help", "tour"):
                            other = FakeUpdate(user_id=8)
                            if scenario == "help":
                                await bot.help_command(other, None)
                            else:
                                await bot.handle_tour_reply(other, "2")
                            self.assertNotIn("/delete_client", other.message.replies[0])
                            self.assertFalse(bot.pending_deletions)
                            os.environ["TELEGRAM_CLIENT_DELETE_USER_IDS"] = "8"
                finally:
                    release.set()
                    await asyncio.wait_for(task, 2)
                self.assertFalse(bot.pending_deletions)
                os.environ["TELEGRAM_CLIENT_DELETE_USER_IDS"] = "8"
                await bot.confirm_delete_client_command(
                    FakeUpdate(f"/confirm_delete_client {request.request_id}", user_id=8), None)
        crm.delete_client_if_unchanged.assert_not_called()
        crm.delete_client.assert_not_called()

    async def test_failed_preview_and_invalid_replacement_leave_no_request(self):
        crm = MagicMock()
        crm.resolve_client_identity.return_value = ClientIdentity("id", "snapshot", "Alex Chen")
        with patch("bot.crm", crm):
            update = FakeUpdate(user_id=7)
            await bot.prepare_delete_client(update, "Alex Chen")
            await bot.prepare_delete_client(update, "")
            self.assertFalse(bot.pending_deletions)
            update.message.reply_text = AsyncMock(side_effect=[RuntimeError("Synthetic failure"), None])
            await bot.prepare_delete_client(update, "Alex Chen")
            self.assertFalse(bot.pending_deletions)
        crm.delete_client_if_unchanged.assert_not_called()

    async def test_likely_voice_update_waits_for_confirmation(self):
        update = FakeUpdate(user_id=7)
        fake_crm = MagicMock()
        fake_crm.get_client.return_value = None
        fake_crm.list_clients.return_value = [self.client]
        with patch("bot.crm", fake_crm):
            await bot.route_voice_intent(
                update,
                {
                    "intent": "update_client",
                    "client_name": "Alex Chan",
                    "fields": {"status": "touring"},
                },
            )

        fake_crm.update_client_from_text.assert_not_called()
        self.assertEqual(bot.pending_client_actions[(7, 7)]["kind"], "update_client")
        self.assertIn("No client information has been changed yet", update.message.replies[0])

    async def test_ambiguous_delete_does_not_create_pending_action(self):
        update = FakeUpdate(user_id=7)
        fake_crm = MagicMock()
        fake_crm.resolve_client_identity.side_effect = ClientIdentityError("ambiguous")
        with patch("bot.crm", fake_crm):
            await bot.prepare_delete_client(update, "Alex Chan")

        self.assertFalse(bot.pending_deletions)
        fake_crm.delete_client_if_unchanged.assert_not_called()
        self.assertIn("Cannot identify a unique client", update.message.replies[0])

    def test_deterministic_remove_parser(self):
        self.assertEqual(
            bot.parse_voice_delete_intent("remove Alex Chen")["client_name"],
            "Alex Chen",
        )
