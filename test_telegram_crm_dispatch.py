"""Exercise real PTB filters/Application.process_update offline, with temporary CRM."""
import asyncio
from io import BytesIO
from contextlib import contextmanager
from copy import deepcopy
from datetime import date, datetime, timezone
from pathlib import Path
import os
import subprocess
import sys
from types import SimpleNamespace
import tempfile
import json
import unittest
import httpx
from openpyxl import load_workbook
from xml.etree import ElementTree
from unittest.mock import AsyncMock, patch

from telegram import CallbackQuery, Chat, Document, Message, MessageEntity, Update, User, Voice
from telegram.error import NetworkError
from telegram.ext import Application, ApplicationBuilder, CommandHandler, ExtBot, filters

from client_manager import ClientManager
from natural_crm import NaturalCRM, parse_request, draft_name_matches
from voice_draft_diagnostics import VoiceDraftDiagnostics, analyze_synthetic_transcript
from voice_transcription import Outcome, TranscriptionRejected

TODAY = date(2026, 11, 14)
ENV = {'APP_ENV': 'testing', 'TELEGRAM_OWNER_IDS': '7', 'TELEGRAM_ALLOWED_CHAT_IDS': '70'}
OVERDUE_VARIANTS = ['哪些客户过期了', '哪些客户已经过期', '哪些客户逾期了',
                    '哪些客户需要补跟进', '哪些客户错过了跟进日期',
                    '哪些客戶已經過期', '哪些客戶需要補跟進', '哪些客戶錯過了跟進日期']


class TelegramCRMDispatchTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import bot
        self.initialize_runtime = bot.initialize_runtime
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'memory.xml'
        self.crm = ClientManager(str(self.path))
        self.crm.add_client(name='Dispatch Test Client', status='active', next_followup=TODAY.isoformat())
        self.crm.add_client(name='Voice Tomorrow Test', status='touring', next_followup='2026-11-15')
        self.crm.add_client(name='Voice Overdue Test', status='paused', next_followup='2026-11-13')
        self.crm.add_client(name='John Smith', email='john@example.com', status='touring')
        self.crm.add_client(name='John Lee', email='lee@example.com', status='active')
        self.crm.add_client(name='No Email Test', status='active')
        self.crm.add_client(name='MVP Test Client', email='mvp@example.com', status='touring')
        self.before = self.path.read_bytes()
        self.handler = NaturalCRM(clock=lambda: 100, today_provider=lambda: TODAY)
        self.probe_time = 100
        self.probe = VoiceDraftDiagnostics(clock=lambda: self.probe_time)
        async def download_fixture(bot_instance, telegram_file, path):
            await telegram_file.download_to_drive(path)
            path.write_bytes(b'synthetic audio')

        self.patches = [patch.dict('os.environ', ENV, clear=True), patch('bot.initialize_runtime'),
                        patch('app_config._excel_sync_startup', None),
                        patch('app_config._excel_grants_startup', (frozenset(), frozenset())),
                        patch('bot.TOKEN', '123456:synthetic-token'), patch('bot.crm', self.crm),
                        patch('bot.natural_crm', self.handler), patch('bot.voice_draft_diagnostics', self.probe),
                        patch('bot.pending_tours', set()), patch('bot.download_voice_file', new=download_fixture),
                        patch('bot.pending_email_drafts', {}), patch('bot.pending_deletions', {}),
                        patch('bot.pending_client_lookups', {}),
                        patch('bot.register_automatic_daily_brief'),
                        patch('daily_brief.application_today', return_value=TODAY)]
        for patcher in self.patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        self.forbidden = []
        for target in ['email_sender.send_email', 'email_sender.smtplib.SMTP', 'bot.send_email', 'bot.get_openai_client', 'bot.handle_ai_debug',
                       'bot.handle_memory_commands', 'bot.handle_property_analysis',
                       'bot.handle_property_queries', 'bot.handle_property_management',
                       'bot.handle_town_commands', 'bot.revise_email_draft_with_openai']:
            patcher = patch(target, side_effect=AssertionError('Unexpected fallback or external operation'))
            self.forbidden.append(patcher.start())
            self.addCleanup(patcher.stop)
        for method in ['_save_tree', 'update_client', 'delete_client', 'delete_client_if_unchanged', 'add_client']:
            patcher = patch.object(self.crm, method, side_effect=AssertionError('Read-only dispatch wrote CRM'))
            self.forbidden.append(patcher.start())
            self.addCleanup(patcher.stop)
        reply = patch.object(Message, 'reply_text', new_callable=AsyncMock)
        self.reply = reply.start()
        self.addCleanup(reply.stop)
        initialize = patch.object(ExtBot, 'initialize', new_callable=AsyncMock)
        initialize.start()
        self.addCleanup(initialize.stop)
        # main() registers the actual handlers onto an actual Application. Polling is mocked.
        builder = ApplicationBuilder().updater(None)
        with (patch('bot.ApplicationBuilder', return_value=builder),
              patch.object(Application, 'run_polling', autospec=True) as run_polling):
            bot.main()
            self.app = run_polling.call_args.args[0]
        object.__setattr__(self.app.bot, '_bot_user', User(999, 'Test Bot', True, username='crm_dispatch_test'))
        await self.app.initialize()
        self.addAsyncCleanup(self.app.shutdown)
        self.number = 0

    async def asyncTearDown(self):
        self.assertEqual(self.before, self.path.read_bytes())
        for mocked in self.forbidden:
            mocked.assert_not_called()

    async def dispatch(self, text, user=7, chat=70, voice=False, edited=False, is_bot=False,
                       chat_type=Chat.PRIVATE, document=None):
        self.number += 1
        self.reply.reset_mock()
        entities = [MessageEntity(MessageEntity.BOT_COMMAND, 0, len(text.split()[0]))] if text and text.startswith('/') else None
        message = Message(message_id=self.number, date=datetime(2026, 11, 14, tzinfo=timezone.utc),
                          chat=Chat(chat, chat_type),
                          from_user=User(user, 'Synthetic User', is_bot) if user is not None else None,
                          text=text, entities=entities, document=document,
                          voice=(voice if isinstance(voice, Voice) else
                                 Voice('synthetic-audio', 'synthetic-unique', 1, file_size=15) if voice else None))
        message.set_bot(self.app.bot)
        update = Update(self.number, edited_message=message) if edited else Update(self.number, message=message)
        update.set_bot(self.app.bot)
        await self.app.process_update(update)
        return ''.join(call.args[0] for call in self.reply.await_args_list)

    async def test_voice_lookup_preserves_full_transcript_name_span(self):
        cases = (
            ('请查一下测试林明华的资料', '林明华', '测试林明华'),
            ('請查一下測試林明華的資料', '林明華', '測試林明華'),
            ('请查一下客户测试林明华', '测试林明华', '测试林明华'),
            ('请查一下林明华的资料', '测试林明华', '林明华'),
            ('Please look up customer Synthetic Alex Chen.', 'Alex Chen', 'Synthetic Alex Chen'),
            ('請查看客戶測試 Alex Chen 的資料', 'Alex Chen', '測試 Alex Chen'),
            ('Get client Test Alex Chen', None, 'Test Alex Chen'),
            ('Please show me the information for STT Alex Chen.', 'Alex Chen', 'STT Alex Chen'),
            ('请查找客户，完整姓名是测试林明华。', '林明华', '测试林明华'),
            ('請查找客戶，完整姓名是測試林明華。', '林明華', '測試林明華'),
            ('请帮我查一下林小禾的资料', '林小河', '林小禾'),
            ('請幫我查一下林小禾的資料', '林小河', '林小禾'),
        )
        audio = SimpleNamespace(download_to_drive=AsyncMock())
        for transcript, extracted, expected in cases:
            intent = {'intent': 'get_client', 'client_name': extracted} if extracted else {'intent': 'unknown'}
            with (self.subTest(transcript=transcript),
                  patch.object(ExtBot, 'get_file', new=AsyncMock(return_value=audio)),
                  patch('bot.transcribe_voice_file', return_value=transcript),
                  patch('bot.extract_voice_intent_with_openai', return_value=intent),
                  patch.object(self.crm, 'read_voice_lookup', return_value=(None, [])) as lookup):
                self.assertEqual(f'Client not found: {expected}', await self.dispatch(None, voice=True))
                if any(ord(char) > 127 for char in expected):
                    lookup.assert_called_once_with(expected, include_candidates=True)
                else:
                    lookup.assert_called_once_with(expected)

    async def test_voice_lookup_uncertain_boundaries_require_typed_name(self):
        audio = SimpleNamespace(download_to_drive=AsyncMock())
        for transcript in ('I need something about Alex Chen', 'Get client',
                           'Get client Alex Chen and Mary Lee', '请查一下测试林明华和林小禾的资料',
                           '请查一下客户林小河 禾苗的禾', 'Get client Alex Chen, then update the record'):
            with (self.subTest(transcript=transcript),
                  patch.object(ExtBot, 'get_file', new=AsyncMock(return_value=audio)),
                  patch('bot.transcribe_voice_file', return_value=transcript),
                  patch('bot.extract_voice_intent_with_openai',
                        return_value={'intent': 'get_client', 'client_name': 'Alex Chen'}),
                  patch.object(self.crm, 'read_voice_lookup') as lookup,
                  patch.object(self.crm, 'list_clients') as candidates):
                self.assertIn('Please type the full name of one client', await self.dispatch(None, voice=True))
                lookup.assert_not_called()
                candidates.assert_not_called()

    async def test_voice_lookup_compounds_and_spaced_han_names_stop_before_intent_routing(self):
        audio = SimpleNamespace(download_to_drive=AsyncMock())
        for transcript in ('请查一下客户王小禾然后删除', '請查一下客戶王小禾然後刪除',
                           '请查一下客户张三 李四', '請查一下客戶張三 李四'):
            with (self.subTest(transcript=transcript),
                  patch.object(ExtBot, 'get_file', new=AsyncMock(return_value=audio)),
                  patch('bot.transcribe_voice_file', return_value=transcript),
                  patch('bot.extract_voice_intent_with_openai') as extract,
                  patch.object(self.crm, 'read_voice_lookup') as lookup,
                  patch.object(self.crm, 'list_clients') as candidates,
                  patch.object(self.crm, 'resolve_client_identity') as identity):
                self.assertIn('Please type the full name of one client', await self.dispatch(None, voice=True))
                for operation in (extract, lookup, candidates, identity):
                    operation.assert_not_called()

    async def voice_lookup(self, name, **kwargs):
        audio = SimpleNamespace(download_to_drive=AsyncMock())
        with (patch.object(ExtBot, 'get_file', new=AsyncMock(return_value=audio)),
              patch('bot.transcribe_voice_file', return_value=f'Get client {name}'),
              patch('bot.extract_voice_intent_with_openai', return_value={'intent': 'get_client'})):
            return await self.dispatch(None, voice=True, **kwargs)

    def edit_sync_export(self, data, changes):
        workbook = load_workbook(BytesIO(data))
        try:
            self.assertEqual('Clients', workbook.active.title)
            for cell, value in changes.items():
                workbook['Clients'][cell] = value
            result = BytesIO()
            workbook.save(result)
            return result.getvalue()
        finally:
            workbook.close()

    def sync_document(self, size=None):
        return Document('synthetic-file', 'synthetic-unique', file_name='edited.xlsx', file_size=size)

    @contextmanager
    def delegated_excel_fixture(self):
        import bot

        path = self.path.with_name('delegated-synthetic.xml')
        ClientManager(path).add_client('Synthetic Client', notes='Original')
        env = {
            'APP_ENV': 'production', 'CRM_MEMORY_PATH': str(path), 'PRODUCTION_EXCEL_SYNC_ENABLED': 'true',
            'TELEGRAM_ALLOWED_USER_IDS': '8,9', 'TELEGRAM_ALLOWED_CHAT_IDS': '70,71,100',
            'TELEGRAM_EXCEL_EXPORT_USER_IDS': '8,9', 'TELEGRAM_EXCEL_SYNC_USER_IDS': '8,9',
        }
        grants = frozenset({8, 9})
        with (patch.dict(os.environ, env), patch('app_config._excel_sync_startup', ('production', True)),
              patch('app_config._excel_grants_startup', (grants, grants)),
              patch.dict(bot.excel_sync_ui.exports, {}, clear=True),
              patch.object(CallbackQuery, 'answer', new_callable=AsyncMock),
              patch.object(ExtBot, 'edit_message_reply_markup', new_callable=AsyncMock)):
            manager = ClientManager(path)
            with patch('bot.crm', manager):
                yield manager, path

    async def test_delegated_excel_grants_are_independent_and_startup_bound(self):
        import bot

        export, sync = 'TELEGRAM_EXCEL_EXPORT_USER_IDS', 'TELEGRAM_EXCEL_SYNC_USER_IDS'
        with self.delegated_excel_fixture(), patch.object(Message, 'reply_document', new_callable=AsyncMock) as deliver:
            for exports, syncs, permitted in (('', '', False), ('', '8', False), ('8', '', True), ('8', '8', True)):
                with self.subTest(exports=exports, syncs=syncs):
                    bot.excel_sync_ui.exports.clear()
                    deliver.reset_mock()
                    with patch.dict(os.environ, {export: exports, sync: syncs}):
                        await self.dispatch('/export_clients', user=8)
                        self.assertEqual(deliver.await_count, int(permitted))
                        reply = await self.dispatch('/sync_clients', user=8)
                        if exports and syncs:
                            self.assertIn('Upload your edited', reply)
                        elif syncs:
                            self.assertIn('active Excel workbook first', reply)
                        else:
                            self.assertEqual('', reply)
            bot.excel_sync_ui.exports.clear()
            deliver.reset_mock()
            for denied in ({'user': 99}, {'user': 8, 'chat': 99}, {'user': 8, 'chat_type': Chat.GROUP}):
                self.assertEqual('', await self.dispatch('/export_clients', **denied))
            with patch('app_config._excel_grants_startup', (frozenset(), frozenset())):
                self.assertEqual('', await self.dispatch('/export_clients', user=8))
            with patch.dict(os.environ, {'PRODUCTION_EXCEL_SYNC_ENABLED': 'false'}):
                self.assertEqual('', await self.dispatch('/export_clients', user=8))
            with (patch('app_config._excel_sync_startup', None),
                  patch.dict(os.environ, {'APP_ENV': 'testing'})):
                self.assertEqual('', await self.dispatch('/export_clients', user=8))
            self.assertFalse(bot.excel_sync_ui.exports)
            deliver.assert_not_awaited()

    async def test_delegated_excel_round_trip_rejects_other_workbooks_and_preserves_owner_routes(self):
        import bot

        with self.delegated_excel_fixture() as (manager, path):
            with (patch.object(Message, 'reply_document', new_callable=AsyncMock) as deliver,
                  patch.object(ExtBot, 'get_file', new_callable=AsyncMock)):
                await self.dispatch('/export_clients', user=8)
                other_export = deliver.await_args.kwargs['document'].getvalue()
                await self.dispatch('/export_clients', user=9, chat=71)
                await self.dispatch('/sync_clients', user=9, chat=71)

                async def download(bot_instance, telegram_file, local_path, **kwargs):
                    local_path.write_bytes(other_export)

                with (patch.object(bot.excel_sync_ui, 'download_telegram_file', new=download),
                      patch.object(manager, 'read_excel_sync_snapshot') as read):
                    self.assertIn('Could not preview', await self.dispatch(
                        None, user=9, chat=71, document=self.sync_document()))
                    read.assert_not_called()
            for command in ('/import_clients', '/client_import_template', '/diagnose_voice_draft', '/send_last_email'):
                self.assertEqual('', await self.dispatch(command, user=8))
            self.assertEqual(bot.DELETE_CLIENT_DENIAL, await self.dispatch('/delete_client Synthetic Client', user=8))
            with patch('bot.handle_client_import_document', new_callable=AsyncMock) as legacy:
                self.assertEqual('', await self.dispatch(None, user=8, document=self.sync_document()))
                legacy.assert_not_awaited()
            before = path.read_bytes()
            preview, pending = await self.prepare_excel_confirmation({'L2': 'Delegate reviewed'}, user=8)
            data = f'xls1:{pending.token}:confirm'
            self.assertEqual('', await self.dispatch_lookup_callback(data, preview, user=9))
            self.assertIn('No active Excel sync', await self.dispatch(f'/confirm_excel_sync {pending.token}', user=9, chat=71))
            self.assertEqual(path.read_bytes(), before)
            self.assertIn('Excel sync applied', await self.dispatch_lookup_callback(data, preview, user=8))
            self.assertEqual(manager.get_client('Synthetic Client')['notes'], 'Delegate reviewed')
            committed = path.read_bytes()
            self.assertEqual('', await self.dispatch_lookup_callback(data, preview, user=8))
            self.assertEqual(committed, path.read_bytes())

    async def test_delegated_excel_observed_revocation_invalidates_conflict_review(self):
        import bot

        with self.delegated_excel_fixture() as (manager, path):
            preview, _ = await self.prepare_excel_confirmation(
                {'L2': 'Workbook edit'}, user=8,
                after_export=lambda: manager.update_client('Synthetic Client', notes='Concurrent edit'),
            )
            review = bot.excel_sync_ui.exports[(8, 70)].review
            before = path.read_bytes()
            with (patch.object(manager, 'apply_excel_merge_plan') as apply,
                  patch.dict(os.environ, {'TELEGRAM_EXCEL_SYNC_USER_IDS': '9'})):
                self.assertEqual('', await self.dispatch_lookup_callback(f'xlc1:{review.token}:use', preview, user=8))
                apply.assert_not_called()
            self.assertNotIn((8, 70), bot.excel_sync_ui.exports)
            self.assertEqual('', await self.dispatch_lookup_callback(f'xlc1:{review.token}:use', preview, user=8))
            self.assertEqual(before, path.read_bytes())

    async def test_delegated_excel_revalidates_both_grants_and_feature_flag_under_lock(self):
        import bot
        import client_manager
        import crm_storage

        transaction = client_manager.memory_write_transaction
        with self.delegated_excel_fixture() as (_, path):
            for field, revoked in (
                ('TELEGRAM_EXCEL_EXPORT_USER_IDS', '9'), ('TELEGRAM_EXCEL_SYNC_USER_IDS', '9'),
                ('PRODUCTION_EXCEL_SYNC_ENABLED', 'false'),
            ):
                with self.subTest(field=field):
                    _, pending = await self.prepare_excel_confirmation({'L2': 'Delegate reviewed'}, user=8)
                    before = path.read_bytes()

                    @contextmanager
                    def revoke_under_lock(memory_path):
                        with transaction(memory_path), patch.dict(os.environ, {field: revoked}):
                            yield

                    command = f'/confirm_excel_sync {pending.token}'
                    with (patch('client_manager.memory_write_transaction', side_effect=revoke_under_lock),
                          patch.object(crm_storage.os, 'replace') as replace):
                        self.assertIn('was not applied', await self.dispatch(command, user=8))
                        replace.assert_not_called()
                    self.assertEqual(before, path.read_bytes())
                    self.assertNotIn((8, 70), bot.excel_sync_ui.exports)
                    self.assertIn('No active Excel sync', await self.dispatch(command, user=8))

    async def test_production_excel_requires_both_gates_and_an_allowed_private_owner(self):
        import bot

        flag = 'PRODUCTION_EXCEL_SYNC_ENABLED'
        with (patch.dict(bot.excel_sync_ui.exports, {}, clear=True),
              patch.dict(os.environ, {'APP_ENV': 'production', 'TELEGRAM_ALLOWED_USER_IDS': '8',
                                      'TELEGRAM_ALLOWED_CHAT_IDS': '70,71', flag: 'true'}),
              patch.object(Message, 'reply_document', new_callable=AsyncMock) as deliver,
              patch.object(self.crm, 'read_excel_sync_snapshot', return_value=()) as snapshot):
            for startup in (None, ('testing', True), ('production', False)):
                with patch('app_config._excel_sync_startup', startup):
                    self.assertEqual('', await self.dispatch('/export_clients'))
            with patch('app_config._excel_sync_startup', ('production', True)):
                for caller in ({'user': 8}, {'user': 99}, {'chat': 99},
                               {'chat_type': Chat.GROUP}, {'chat_type': Chat.SUPERGROUP}):
                    self.assertEqual('', await self.dispatch('/export_clients', **caller))
                for disabled in ('false', 'malformed'):
                    with patch.dict(os.environ, {flag: disabled}):
                        self.assertEqual('', await self.dispatch('/export_clients'))
                snapshot.assert_not_called()
                deliver.assert_not_awaited()
                await self.dispatch('/export_clients')
                self.assertIn('Upload your edited', await self.dispatch('/sync_clients'))
                snapshot.assert_called_once()
                deliver.assert_awaited_once()

    async def test_production_feature_disablement_retires_all_production_exports(self):
        import bot

        path = self.path.with_name('synthetic-production-disable.xml')
        ClientManager(path).add_client('Synthetic Client')
        flag = 'PRODUCTION_EXCEL_SYNC_ENABLED'
        with (patch.dict(bot.excel_sync_ui.exports, {}, clear=True),
              patch.dict(os.environ, {'APP_ENV': 'production', 'CRM_MEMORY_PATH': str(path), flag: 'true',
                                      'TELEGRAM_OWNER_IDS': '7,10', 'TELEGRAM_ALLOWED_CHAT_IDS': '70,100'}),
              patch('app_config._excel_sync_startup', ('production', True))):
            manager = ClientManager(path)
            with (patch('bot.crm', manager), patch.object(Message, 'reply_document', new_callable=AsyncMock),
                  patch.object(manager, 'apply_excel_merge_plan', wraps=manager.apply_excel_merge_plan) as apply):
                _, pending = await self.prepare_excel_confirmation({'L2': 'Reviewed'})
                await self.dispatch('/export_clients', user=10, chat=100)
                original = path.read_bytes()
                self.assertEqual(len(bot.excel_sync_ui.exports), 2)
                with patch.dict(os.environ, {flag: 'false'}):
                    self.assertEqual('', await self.dispatch('/sync_clients', user=99))
                self.assertFalse(bot.excel_sync_ui.exports)
                self.assertIn('No active Excel sync', await self.dispatch(f'/confirm_excel_sync {pending.token}'))
                self.assertEqual(path.read_bytes(), original)
                apply.assert_not_called()

    async def test_production_excel_rechecks_flag_and_owner_under_lock_and_replaces_once(self):
        import bot
        import client_manager
        import crm_storage

        path = self.path.with_name('synthetic-production-apply.xml')
        ClientManager(path).add_client('Synthetic Client', notes='Existing')
        flag = 'PRODUCTION_EXCEL_SYNC_ENABLED'
        transaction = client_manager.memory_write_transaction
        env = {'APP_ENV': 'production', 'CRM_MEMORY_PATH': str(path), flag: 'true',
               'TELEGRAM_OWNER_IDS': '7,10'}
        with (patch.dict(bot.excel_sync_ui.exports, {}, clear=True), patch.dict(os.environ, env),
              patch('app_config._excel_sync_startup', ('production', True)),
              patch.object(ExtBot, 'edit_message_reply_markup', new_callable=AsyncMock)):
            manager = ClientManager(path)
            with patch('bot.crm', manager):
                for field, disabled in ((flag, 'false'), ('TELEGRAM_OWNER_IDS', '10')):
                    _, pending = await self.prepare_excel_confirmation({'L2': 'Reviewed'})
                    before = path.read_bytes()

                    @contextmanager
                    def revoke_under_lock(memory_path):
                        with transaction(memory_path), patch.dict(os.environ, {field: disabled}):
                            yield

                    with (patch('client_manager.memory_write_transaction', side_effect=revoke_under_lock),
                          patch.object(crm_storage.os, 'replace') as replace):
                        command = f'/confirm_excel_sync {pending.token}'
                        self.assertIn('was not applied', await self.dispatch(command))
                        replace.assert_not_called()
                    self.assertEqual(path.read_bytes(), before)
                    self.assertIn('No active Excel sync', await self.dispatch(command))
                _, pending = await self.prepare_excel_confirmation({'L2': 'Reviewed', 'A3': 'NEW',
                                                                     'D3': 'Synthetic New Client'})
                with (patch.object(crm_storage.os, 'replace', wraps=crm_storage.os.replace) as replace,
                      patch.object(crm_storage, 'validate_production_memory',
                                   wraps=crm_storage.validate_production_memory) as validate):
                    self.assertIn('Updated: 1. Added: 1.', await self.dispatch(f'/confirm_excel_sync {pending.token}'))
                    validate.assert_called_once_with(path.resolve())
                    replace.assert_called_once()
                self.assertEqual(manager.get_client('Synthetic Client')['notes'], 'Reviewed')
                self.assertIsNotNone(manager.get_client('Synthetic New Client'))

    async def prepare_excel_confirmation(self, changes, *, deliver_confirmation=True, after_export=None, user=7, chat=70):
        import bot

        confirmation = self.lookup_preview_message(502, chat=chat)
        preview = self.lookup_preview_message(501, chat=chat)
        with patch.object(Message, 'reply_document', new=AsyncMock(return_value=preview)) as deliver:
            await self.dispatch('/export_clients', user=user, chat=chat)
            data = self.edit_sync_export(deliver.await_args.kwargs['document'].getvalue(), changes)
            if after_export is not None:
                after_export()
            await self.dispatch('/sync_clients', user=user, chat=chat)

            async def download(bot_instance, telegram_file, path, **kwargs):
                path.write_bytes(data)

            effect = None if deliver_confirmation else NetworkError('Synthetic confirmation delivery failure')
            with (patch.object(bot.excel_sync_ui, 'download_telegram_file', new=download),
                  patch.object(ExtBot, 'get_file', new_callable=AsyncMock)):
                old_return, old_effect = self.reply.return_value, self.reply.side_effect
                self.reply.return_value, self.reply.side_effect = confirmation, effect
                try:
                    await self.dispatch(None, user=user, chat=chat, document=self.sync_document(len(data)))
                finally:
                    self.reply.return_value, self.reply.side_effect = old_return, old_effect
        return confirmation, bot.excel_sync_ui.exports[(user, chat)].pending

    async def test_excel_conflict_choices_are_one_use_and_final_apply_is_separate(self):
        import bot

        path = self.path.with_name('multi-conflict.xml')
        manager = ClientManager(path)
        manager.add_client('Synthetic Client', email='old@example.test', notes='Old note')
        long_excel_value = 'Reviewed ' + 'x' * 500
        with (patch('bot.crm', manager), patch.dict(bot.excel_sync_ui.exports, {}, clear=True),
              patch.dict(os.environ, {'TELEGRAM_OWNER_IDS': '7,10'}),
              patch.object(CallbackQuery, 'answer', new_callable=AsyncMock),
              patch.object(ExtBot, 'edit_message_reply_markup', new_callable=AsyncMock),
              patch.object(manager, 'apply_excel_merge_plan', wraps=manager.apply_excel_merge_plan) as apply):
            first, pending = await self.prepare_excel_confirmation(
                {'E2': 'excel@example.test', 'L2': long_excel_value},
                after_export=lambda: manager.update_client('Synthetic Client', email='crm@example.test', notes='CRM note'),
            )
            self.assertIsNone(pending)
            session = bot.excel_sync_ui.exports[(7, 70)]
            review = session.review
            self.assertEqual([conflict.field for conflict in review.conflicts], ['email', 'notes'])
            self.assertIn('old@example.test', self.reply.await_args.args[0])
            self.assertIn('crm@example.test', self.reply.await_args.args[0])
            self.assertIn('excel@example.test', self.reply.await_args.args[0])
            self.assertEqual(
                [button.text for button in self.reply.await_args.kwargs['reply_markup'].inline_keyboard[0]],
                ['Keep CRM', 'Use Excel', 'Cancel'],
            )
            before = path.read_bytes()
            keep = f'xlc1:{review.token}:keep'
            self.assertEqual('', await self.dispatch_lookup_callback(keep, first, user=10))
            self.assertEqual('', await self.dispatch_lookup_callback(keep, self.lookup_preview_message(999)))
            self.assertIs(review, session.review)
            second = self.lookup_preview_message(503)
            self.reply.return_value = second
            self.assertIn('Conflict 2 of 2', await self.dispatch_lookup_callback(keep, first))
            self.assertEqual(session.review.decisions[0].choice, 'keep_crm')
            self.assertNotEqual(review.token, session.review.token)
            self.assertEqual('', await self.dispatch_lookup_callback(keep, first))
            self.assertEqual(path.read_bytes(), before)
            apply.assert_not_called()

            final_prompt = self.lookup_preview_message(505)
            self.reply.return_value = final_prompt
            with patch.object(Message, 'reply_document', new=AsyncMock(return_value=self.lookup_preview_message(504))) as deliver:
                await self.dispatch_lookup_callback(f'xlc1:{session.review.token}:use', second)
            final_text = deliver.await_args.kwargs['document'].getvalue().decode()
            self.assertIn('Decision: Keep CRM', final_text)
            self.assertIn('Decision: Use Excel', final_text)
            self.assertIn(long_excel_value, final_text)
            self.assertIsNone(session.review)
            self.assertEqual(session.pending.message_id, final_prompt.message_id)
            self.assertEqual(path.read_bytes(), before)
            apply.assert_not_called()

            manager.update_client('Synthetic Client', email='later@example.test')
            command = f'/confirm_excel_sync {session.pending.token}'
            self.assertIn('Excel sync applied', await self.dispatch(command))
            apply.assert_called_once()
            record = manager.get_client('Synthetic Client')
            self.assertEqual(record['email'], 'later@example.test')
            self.assertEqual(record['notes'], long_excel_value)
            self.assertIn('No active Excel sync', await self.dispatch(command))

    async def test_excel_conflict_review_stale_revoked_and_canceled_choices_do_not_apply(self):
        import bot

        manager = ClientManager(self.path.with_name('stale-conflict-review.xml'))
        manager.add_client('Synthetic Client')
        now = [100]
        with (patch('bot.crm', manager), patch.dict(bot.excel_sync_ui.exports, {}, clear=True),
              patch.dict(os.environ, {'TELEGRAM_OWNER_IDS': '7,10'}),
              patch.object(bot.excel_sync_ui, 'monotonic', side_effect=lambda: now[0]),
              patch.object(CallbackQuery, 'answer', new_callable=AsyncMock),
              patch.object(ExtBot, 'edit_message_reply_markup', new_callable=AsyncMock),
              patch.object(manager, 'apply_excel_merge_plan') as apply):
            for scenario in ('stale', 'revoked', 'canceled', 'expired', 'superseded'):
                with self.subTest(scenario=scenario):
                    manager.update_client('Synthetic Client', notes='Original')
                    prompt, _ = await self.prepare_excel_confirmation(
                        {'L2': 'Proposed'}, after_export=lambda: manager.update_client('Synthetic Client', notes='Current'),
                    )
                    request = bot.excel_sync_ui.exports[(7, 70)].review
                    data = f'xlc1:{request.token}:' + ('cancel' if scenario == 'canceled' else 'use')
                    if scenario == 'stale':
                        manager.update_client('Synthetic Client', notes='Changed again')
                    elif scenario == 'expired':
                        now[0] += bot.excel_sync_ui.CONFIRM_TTL_SECONDS
                    elif scenario == 'superseded':
                        await self.dispatch('/sync_clients')
                    before = Path(manager.xml_path).read_bytes()
                    if scenario == 'revoked':
                        with patch.dict(os.environ, {'TELEGRAM_OWNER_IDS': '10'}):
                            self.assertEqual('', await self.dispatch_lookup_callback(data, prompt))
                    elif scenario in ('stale', 'canceled'):
                        reply = await self.dispatch_lookup_callback(data, prompt)
                        self.assertIn('changed' if scenario == 'stale' else 'canceled', reply)
                    else:
                        self.assertEqual('', await self.dispatch_lookup_callback(data, prompt))
                    self.assertEqual('', await self.dispatch_lookup_callback(data, prompt))
                    session = bot.excel_sync_ui.exports.get((7, 70))
                    self.assertIsNone(session.review if session else None)
                    self.assertIsNone(session.pending if session else None)
                    self.assertEqual(Path(manager.xml_path).read_bytes(), before)
            apply.assert_not_called()

    async def test_excel_noop_conflict_and_invalid_workbook_never_offer_apply(self):
        import bot

        manager = ClientManager(self.path.with_name('noop-conflict-review.xml'))
        manager.add_client('Synthetic Client')
        with (patch('bot.crm', manager), patch.dict(bot.excel_sync_ui.exports, {}, clear=True),
              patch.object(CallbackQuery, 'answer', new_callable=AsyncMock),
              patch.object(ExtBot, 'edit_message_reply_markup', new_callable=AsyncMock),
              patch.object(manager, 'apply_excel_merge_plan') as apply):
            prompt, _ = await self.prepare_excel_confirmation(
                {'L2': 'Excel'}, after_export=lambda: manager.update_client('Synthetic Client', notes='CRM'),
            )
            before = Path(manager.xml_path).read_bytes()
            session = bot.excel_sync_ui.exports[(7, 70)]
            with patch.object(Message, 'reply_document', new=AsyncMock(return_value=self.lookup_preview_message(504))) as deliver:
                self.assertEqual('', await self.dispatch_lookup_callback(f'xlc1:{session.review.token}:keep', prompt))
            self.assertIn('Decision: Keep CRM', deliver.await_args.kwargs['document'].getvalue().decode())
            self.assertIsNone(session.pending)
            self.assertEqual(Path(manager.xml_path).read_bytes(), before)

            await self.prepare_excel_confirmation(
                {'L2': 'Excel', 'K2': 'invalid'}, after_export=lambda: manager.update_client('Synthetic Client', notes='New CRM'),
            )
            session = bot.excel_sync_ui.exports[(7, 70)]
            self.assertIsNone(session.review)
            self.assertIsNone(session.pending)
            apply.assert_not_called()

    async def test_excel_confirmation_buttons_and_slash_share_single_use_apply(self):
        import bot

        manager = ClientManager(self.path.with_name('sync-confirmation.xml'))
        manager.add_client('Synthetic Client', notes='Old note')
        entered, resume = asyncio.Event(), asyncio.Event()

        async def acknowledge(*args, **kwargs):
            entered.set()
            await resume.wait()

        with (patch('bot.crm', manager), patch.dict(bot.excel_sync_ui.exports, {}, clear=True),
              patch.object(CallbackQuery, 'answer', new=AsyncMock(side_effect=acknowledge)),
              patch.object(ExtBot, 'edit_message_reply_markup', new_callable=AsyncMock) as edit,
              patch.object(manager, 'apply_excel_merge_plan', wraps=manager.apply_excel_merge_plan) as apply):
            message, pending = await self.prepare_excel_confirmation(
                {'L2': 'Reviewed note', 'A3': 'NEW', 'D3': 'Synthetic Addition'})
            keyboard = self.reply.await_args.kwargs['reply_markup'].inline_keyboard
            self.assertEqual(self.reply.await_args.kwargs['reply_parameters'].message_id, 501)
            confirm, cancel = keyboard[0]
            self.assertEqual((confirm.text, cancel.text), ('Confirm Sync', 'Cancel'))
            self.assertEqual(pending.message_id, message.message_id)
            self.assertEqual(manager.get_client('Synthetic Client')['notes'], 'Old note')

            button = asyncio.create_task(self.dispatch_lookup_callback(confirm.callback_data, message))
            try:
                await asyncio.wait_for(entered.wait(), 2)
                self.assertEqual(manager.get_client('Synthetic Client')['notes'], 'Reviewed note')
                self.assertIsNotNone(manager.get_client('Synthetic Addition'))
                self.assertIn('No active Excel sync', await self.dispatch(f'/confirm_excel_sync {pending.token}'))
            finally:
                resume.set()
                await asyncio.wait_for(button, 2)
            self.assertEqual('', await self.dispatch_lookup_callback(confirm.callback_data, message))
            apply.assert_called_once()
            edit.assert_awaited_once()
            self.assertFalse(bot.excel_sync_ui.exports)

            message, pending = await self.prepare_excel_confirmation({'L2': 'Changed again'})
            self.assertIn('Excel sync applied', await self.dispatch(f'/confirm_excel_sync {pending.token}'))
            self.assertEqual('', await self.dispatch_lookup_callback(f'xls1:{pending.token}:confirm', message))
            self.assertEqual(2, apply.call_count)

    async def test_excel_confirmation_rejects_wrong_origins_and_retires_on_cancel(self):
        import bot

        with (patch.dict(bot.excel_sync_ui.exports, {}, clear=True),
              patch.dict(os.environ, {'TELEGRAM_OWNER_IDS': '7,10', 'TELEGRAM_ALLOWED_CHAT_IDS': '70,71'}),
              patch.object(CallbackQuery, 'answer', new_callable=AsyncMock),
              patch.object(ExtBot, 'edit_message_reply_markup', new_callable=AsyncMock),
              patch.object(self.crm, 'apply_excel_merge_plan') as apply):
            message, pending = await self.prepare_excel_confirmation({'L2': 'Reviewed'})
            data = f'xls1:{pending.token}:confirm'
            for payload, origin, user in (
                (data, message, 10), (data, message, 99),
                (data, self.lookup_preview_message(501), 7),
                (data, self.lookup_preview_message(502, chat=71), 7),
                (data, self.lookup_preview_message(502, chat_type=Chat.GROUP), 7),
                (data, self.lookup_preview_message(502, author=User(9999, 'Other bot', True)), 7),
                (f'xls1:{"Z" * 32}:confirm', message, 7),
                (f'xls1:{pending.token}:other', message, 7),
            ):
                self.assertEqual('', await self.dispatch_lookup_callback(payload, origin, user=user))
                self.assertIs(pending, bot.excel_sync_ui.exports[(7, 70)].pending)
            self.assertIn('Excel sync canceled', await self.dispatch_lookup_callback(
                f'xls1:{pending.token}:cancel', message))
            self.assertIn('No active Excel sync', await self.dispatch(f'/confirm_excel_sync {pending.token}'))
            self.assertFalse(bot.excel_sync_ui.exports)
            apply.assert_not_called()

    async def test_excel_confirmation_expiry_supersession_revocation_and_failed_delivery(self):
        import bot

        now = [100]
        with (patch.dict(bot.excel_sync_ui.exports, {}, clear=True),
              patch.dict(os.environ, {'TELEGRAM_OWNER_IDS': '7,10'}),
              patch.object(bot.excel_sync_ui, 'monotonic', side_effect=lambda: now[0]),
              patch.object(Message, 'reply_document', new_callable=AsyncMock),
              patch.object(CallbackQuery, 'answer', new_callable=AsyncMock),
              patch.object(self.crm, 'apply_excel_merge_plan') as apply):
            for scenario in ('expiry', 'new upload', 'new export', 'revocation'):
                with self.subTest(scenario=scenario):
                    message, pending = await self.prepare_excel_confirmation({'L2': 'Reviewed'})
                    if scenario == 'expiry':
                        now[0] += 300
                    elif scenario == 'new upload':
                        await self.dispatch('/sync_clients')
                    elif scenario == 'new export':
                        await self.dispatch('/export_clients')
                    else:
                        with patch.dict(os.environ, {'TELEGRAM_OWNER_IDS': '10'}):
                            self.assertEqual('', await self.dispatch('/confirm_excel_sync ' + pending.token))
                    self.assertEqual('', await self.dispatch_lookup_callback(f'xls1:{pending.token}:confirm', message))
                    self.assertIn('No active Excel sync', await self.dispatch('/confirm_excel_sync ' + pending.token))
            _, no_op = await self.prepare_excel_confirmation({})
            self.assertIsNone(no_op)
            _, failed = await self.prepare_excel_confirmation({'L2': 'Reviewed'}, deliver_confirmation=False)
            self.assertIsNone(failed)
            apply.assert_not_called()

    async def test_excel_confirmation_cannot_be_claimed_while_its_message_is_in_flight(self):
        import bot

        entered, resume = asyncio.Event(), asyncio.Event()
        tokens = []
        preview, confirmation = self.lookup_preview_message(501), self.lookup_preview_message(502)

        async def send_text(text, **kwargs):
            if 'reply_markup' in kwargs:
                tokens.append(kwargs['reply_markup'].inline_keyboard[0][0].callback_data.split(':')[1])
                entered.set()
                await resume.wait()
            return confirmation

        with (patch.dict(bot.excel_sync_ui.exports, {}, clear=True),
              patch.object(Message, 'reply_document', new=AsyncMock(return_value=preview)) as deliver,
              patch.object(ExtBot, 'get_file', new_callable=AsyncMock),
              patch.object(self.crm, 'apply_excel_merge_plan') as apply):
            await self.dispatch('/export_clients')
            data = self.edit_sync_export(deliver.await_args.kwargs['document'].getvalue(), {'L2': 'Reviewed'})
            await self.dispatch('/sync_clients')

            async def download(bot_instance, telegram_file, path, **kwargs):
                path.write_bytes(data)

            with patch.object(bot.excel_sync_ui, 'download_telegram_file', new=download):
                deliver.side_effect = NetworkError('Synthetic preview delivery failure')
                await self.dispatch(None, document=self.sync_document())
                self.assertIsNone(bot.excel_sync_ui.exports[(7, 70)].pending)
                deliver.side_effect = None
                self.reply.side_effect = send_text
                uploading = asyncio.create_task(self.dispatch(None, document=self.sync_document()))
                try:
                    await asyncio.wait_for(entered.wait(), 2)
                    self.assertIn('No active Excel sync', await self.dispatch(f'/confirm_excel_sync {tokens[0]}'))
                    self.assertIn('Excel sync canceled', await self.dispatch('/cancel_excel_sync'))
                finally:
                    resume.set()
                    await asyncio.wait_for(uploading, 2)
                self.assertFalse(bot.excel_sync_ui.exports)
                apply.assert_not_called()

    async def test_excel_confirmation_rechecks_lock_authorization_staleness_and_uncertainty(self):
        import bot
        import client_manager
        import crm_storage

        path = self.path.with_name('confirmed-sync-lock.xml')
        manager = ClientManager(path)
        manager.add_client('Synthetic Client', notes='Original')
        lock = client_manager.memory_write_transaction
        now = [100]
        with (patch('bot.crm', manager), patch.dict(bot.excel_sync_ui.exports, {}, clear=True),
              patch.dict(os.environ, {'TELEGRAM_OWNER_IDS': '7,10'}),
              patch.object(bot.excel_sync_ui, 'monotonic', side_effect=lambda: now[0]),
              patch.object(ExtBot, 'edit_message_reply_markup', new_callable=AsyncMock)):
            for outcome in ('revoked', 'expired', 'stale', 'uncertain'):
                with self.subTest(outcome=outcome):
                    _, pending = await self.prepare_excel_confirmation({'L2': 'Reviewed'})
                    command = f'/confirm_excel_sync {pending.token}'
                    if outcome == 'stale':
                        manager.update_client('Synthetic Client', notes='Concurrent edit')
                    before = path.read_bytes()

                    @contextmanager
                    def change_under_lock(memory_path):
                        with lock(memory_path):
                            if outcome == 'revoked':
                                os.environ['TELEGRAM_OWNER_IDS'] = '10'
                            elif outcome == 'expired':
                                now[0] += 300
                            yield

                    with patch('client_manager.memory_write_transaction', side_effect=change_under_lock):
                        if outcome == 'uncertain':
                            real_replace = crm_storage.os.replace

                            def replace_then_fail(*args):
                                real_replace(*args)
                                raise OSError('Synthetic uncertainty')

                            with patch.object(crm_storage.os, 'replace', side_effect=replace_then_fail) as replace:
                                self.assertIn('may have been written', await self.dispatch(command))
                                replace.assert_called_once()
                        else:
                            self.assertIn('was not applied', await self.dispatch(command))
                            self.assertEqual(before, path.read_bytes())
                    os.environ['TELEGRAM_OWNER_IDS'] = '7,10'
                    self.assertFalse(bot.excel_sync_ui.exports)
                    self.assertIn('No active Excel sync', await self.dispatch(command))
            self.assertEqual(manager.get_client('Synthetic Client')['notes'], 'Reviewed')

    async def test_excel_round_trip_delivers_complete_preview_without_writing(self):
        import bot
        from excel_sync import FIELDS

        path = self.path.with_name('telegram-sync.xml')
        manager = ClientManager(path)
        manager.add_client('Synthetic Client', email='old@example.test', notes='Old note')
        with (patch('bot.crm', manager), patch.dict(bot.excel_sync_ui.exports, {}, clear=True),
              patch.object(Message, 'reply_document', new_callable=AsyncMock) as deliver,
              patch.object(ExtBot, 'get_file', new_callable=AsyncMock),
              patch.object(manager, 'apply_excel_merge_plan') as apply):
            await self.dispatch('/export_clients')
            exported = deliver.await_args.kwargs
            self.assertIn('NEW', exported['caption'])
            self.assertIn('clear_fields', exported['caption'])
            changes = {'E2': 'excel@example.test', 'L2': 'New note'}
            for number in range(3, 30):
                changes[f'A{number}'] = 'NEW'
                changes[f'D{number}'] = f'Synthetic Addition {number}'
                changes[f'L{number}'] = 'x' * 250
            uploaded = self.edit_sync_export(exported['document'].getvalue(), changes)
            manager.update_client('Synthetic Client', email='crm@example.test')
            before = path.read_bytes()

            async def download(bot_instance, telegram_file, local_path, *, max_bytes):
                self.assertEqual(bot.excel_sync_ui.MAX_BYTES, max_bytes)
                local_path.write_bytes(uploaded)

            self.assertIn('Upload your edited', await self.dispatch('/sync_clients'))
            with patch.object(bot.excel_sync_ui, 'download_telegram_file', new=download):
                await self.dispatch(None, document=self.sync_document(len(uploaded)))
            preview = deliver.await_args.kwargs['document'].getvalue().decode()
            self.assertIn('Additions: 27 | Updates: 1 | Conflicts: 1', preview)
            self.assertIn('Synthetic Addition 29', preview)
            self.assertIsNone(bot.excel_sync_ui.exports[(7, 70)].pending)
            self.assertIn('"Old note" -> "New note"', preview)
            for value in ('old@example.test', 'crm@example.test', 'excel@example.test'):
                self.assertIn(value, preview)
            self.assertGreater(len(preview), 4096)
            self.assertTrue(all(f'  {field}:' in preview for field in FIELDS))
            self.assertIn('Excel sync canceled', await self.dispatch('/cancel_excel_sync'))
            self.assertFalse(bot.excel_sync_ui.exports)
            self.assertEqual(before, path.read_bytes())
            apply.assert_not_called()

    async def test_excel_sync_authorization_and_export_delivery_gate(self):
        import bot

        with (patch.dict(bot.excel_sync_ui.exports, {}, clear=True),
              patch.dict(os.environ, {'TELEGRAM_ALLOWED_USER_IDS': '8'}),
              patch.object(Message, 'reply_document', new_callable=AsyncMock) as deliver,
              patch.object(self.crm, 'read_excel_sync_snapshot', wraps=self.crm.read_excel_sync_snapshot) as snapshot):
            for kwargs in ({'user': 8}, {'user': 99}, {'chat': 71},
                           {'chat_type': Chat.GROUP}, {'edited': True}):
                self.assertEqual('', await self.dispatch('/export_clients', **kwargs))
            with patch.dict(os.environ, {'APP_ENV': 'production'}):
                self.assertEqual('', await self.dispatch('/export_clients'))
                self.assertEqual('', await self.dispatch('/sync_clients'))
            snapshot.assert_not_called()
            deliver.assert_not_awaited()
            deliver.side_effect = NetworkError('Synthetic export failure')
            self.assertIn('could not be delivered', await self.dispatch('/export_clients'))
            self.assertFalse(bot.excel_sync_ui.exports)
            self.assertIn('active Excel workbook first', await self.dispatch('/sync_clients'))
            deliver.side_effect = None
            await self.dispatch('/export_clients')
            self.assertIn('Upload your edited', await self.dispatch('/sync_clients'))
            with patch.object(ExtBot, 'get_file', new_callable=AsyncMock) as get_file:
                self.assertEqual('', await self.dispatch(None, user=8, document=self.sync_document()))
                get_file.assert_not_awaited()

    async def test_excel_upload_rejects_stale_export_environment_and_expiry(self):
        import bot

        now = [100]
        with (patch.dict(bot.excel_sync_ui.exports, {}, clear=True),
              patch.object(bot.excel_sync_ui, 'monotonic', side_effect=lambda: now[0]),
              patch.object(Message, 'reply_document', new_callable=AsyncMock) as deliver,
              patch.object(ExtBot, 'get_file', new_callable=AsyncMock) as get_file):
            await self.dispatch('/export_clients')
            old = deliver.await_args.kwargs['document'].getvalue()
            await self.dispatch('/export_clients')
            await self.dispatch('/sync_clients')

            async def download(bot_instance, telegram_file, path, **kwargs):
                path.write_bytes(old)

            with (patch.object(bot.excel_sync_ui, 'download_telegram_file', new=download),
                  patch.object(self.crm, 'read_excel_sync_snapshot') as snapshot):
                self.assertIn('Could not preview', await self.dispatch(None, document=self.sync_document()))
                snapshot.assert_not_called()
            get_file.reset_mock()
            with patch.dict(os.environ, {'APP_ENV': 'development'}):
                await self.dispatch(None, document=self.sync_document())
            self.assertFalse(bot.excel_sync_ui.exports)
            get_file.assert_not_awaited()

            await self.dispatch('/export_clients')
            await self.dispatch('/sync_clients')
            now[0] += bot.excel_sync_ui.EXPORT_TTL_SECONDS
            self.assertIn('expired', await self.dispatch(None, document=self.sync_document()))
            get_file.assert_not_awaited()
            self.assertFalse(bot.excel_sync_ui.exports)

    async def test_excel_export_supersession_and_cross_owner_workbooks(self):
        import bot

        entered, resume = asyncio.Event(), asyncio.Event()
        sent = []

        async def deliver(**kwargs):
            sent.append(kwargs['document'].getvalue())
            if len(sent) == 1:
                entered.set()
                await resume.wait()

        with (patch.dict(bot.excel_sync_ui.exports, {}, clear=True),
              patch.dict(os.environ, {'TELEGRAM_OWNER_IDS': '7,10', 'TELEGRAM_ALLOWED_CHAT_IDS': '70,100'}),
              patch.object(Message, 'reply_document', new=AsyncMock(side_effect=deliver)),
              patch.object(ExtBot, 'get_file', new_callable=AsyncMock)):
            export = asyncio.create_task(self.dispatch('/export_clients'))
            try:
                await asyncio.wait_for(entered.wait(), 2)
                self.assertIsNone(bot.excel_sync_ui.exports[(7, 70)].baseline)
                self.assertIn('active Excel workbook first', await self.dispatch('/sync_clients'))
                await self.dispatch('/export_clients')
                replacement = bot.excel_sync_ui.exports[(7, 70)]
            finally:
                resume.set()
                await asyncio.wait_for(export, 2)
            self.assertIs(bot.excel_sync_ui.exports[(7, 70)], replacement)
            self.assertIsNotNone(replacement.baseline)
            await self.dispatch('/export_clients', user=10, chat=100)
            await self.dispatch('/sync_clients', user=10, chat=100)

            async def download(bot_instance, telegram_file, path, **kwargs):
                path.write_bytes(sent[1])

            with (patch.object(bot.excel_sync_ui, 'download_telegram_file', new=download),
                  patch.object(self.crm, 'read_excel_sync_snapshot') as snapshot):
                self.assertIn('Could not preview', await self.dispatch(
                    None, user=10, chat=100, document=self.sync_document()))
                snapshot.assert_not_called()
            self.assertEqual(len(sent), 3)

    async def test_excel_download_caps_actual_bytes_and_preserves_legacy_route(self):
        import bot

        class OversizedStream(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b'x' * 65536
                yield b'y'

        transport = httpx.MockTransport(lambda _: httpx.Response(200, stream=OversizedStream()))
        client = httpx.AsyncClient(transport=transport)
        remote = SimpleNamespace(file_size=None, file_path=self.app.bot.base_file_url + '/documents/synthetic')
        with (patch.dict(bot.excel_sync_ui.exports, {}, clear=True),
              patch.object(Message, 'reply_document', new_callable=AsyncMock),
              patch.object(ExtBot, 'get_file', new=AsyncMock(return_value=remote)) as get_file,
              patch('httpx.AsyncClient', return_value=client),
              patch.object(bot.excel_sync_ui, 'MAX_BYTES', 65536),
              patch.object(bot.excel_sync_ui, 'read_workbook') as parse,
              patch('bot.handle_client_import_document', new_callable=AsyncMock) as legacy):
            await self.dispatch(None, document=self.sync_document())
            legacy.assert_awaited_once()
            await self.dispatch('/export_clients')
            await self.dispatch('/sync_clients')
            self.assertIn('Could not preview', await self.dispatch(None, document=self.sync_document(65537)))
            get_file.assert_not_awaited()
            self.assertIn('Could not preview', await self.dispatch(None, document=self.sync_document()))
            self.assertTrue(client.is_closed)
            get_file.assert_awaited_once()
            parse.assert_not_called()
            legacy.assert_awaited_once()

    async def test_rejected_updates_retire_only_affected_excel_sessions(self):
        import bot

        with (patch.dict(bot.excel_sync_ui.exports, {}, clear=True),
              patch.dict(os.environ, {'TELEGRAM_OWNER_IDS': '7,10', 'TELEGRAM_ALLOWED_CHAT_IDS': '70,71,100'}),
              patch.object(Message, 'reply_document', new_callable=AsyncMock),
              patch.object(ExtBot, 'get_file', new_callable=AsyncMock) as get_file):
            await self.dispatch('/export_clients', user=10, chat=100)
            unrelated = bot.excel_sync_ui.exports[(10, 100)]
            for revoked, request in (
                ({'TELEGRAM_OWNER_IDS': '10'}, {'text': '/sync_clients'}),
                ({'TELEGRAM_OWNER_IDS': '10'}, {'text': None, 'document': self.sync_document()}),
                ({'TELEGRAM_ALLOWED_CHAT_IDS': '71,100'}, {'text': None, 'document': self.sync_document()}),
            ):
                with self.subTest(revoked=revoked, command=request['text']):
                    await self.dispatch('/export_clients')
                    await self.dispatch('/sync_clients')
                    with patch.dict(os.environ, revoked):
                        self.assertEqual('', await self.dispatch(**request))
                    self.assertNotIn((7, 70), bot.excel_sync_ui.exports)
                    self.assertIs(unrelated, bot.excel_sync_ui.exports[(10, 100)])
                    self.assertIn('active Excel workbook first', await self.dispatch('/sync_clients'))
            get_file.assert_not_awaited()

    async def test_overlapping_uploads_request_explicit_routing_without_consuming_state(self):
        import bot

        unrelated = {'status': 'ready_for_confirmation', 'preview': {'ready': []}}
        with (patch.dict(bot.excel_sync_ui.exports, {}, clear=True),
              patch.dict(bot.pending_client_imports, {(10, 100): unrelated}, clear=True),
              patch.object(Message, 'reply_document', new_callable=AsyncMock),
              patch.object(ExtBot, 'get_file', new_callable=AsyncMock) as get_file,
              patch.object(bot.excel_sync_ui, 'handle_document', new_callable=AsyncMock) as sync,
              patch('bot.handle_client_import_document', new_callable=AsyncMock) as legacy):
            await self.dispatch('/export_clients')
            await self.dispatch('/sync_clients')
            await self.dispatch('/import_clients')
            session = bot.excel_sync_ui.exports[(7, 70)]
            ticket = session.upload
            waiting = bot.pending_client_imports[(7, 70)]
            guidance = await self.dispatch(None, document=self.sync_document())
            self.assertIn('/cancel_excel_sync', guidance)
            self.assertIn('/cancel_import_clients', guidance)
            self.assertIs(ticket, session.upload)
            self.assertIs(waiting, bot.pending_client_imports[(7, 70)])
            self.assertIs(unrelated, bot.pending_client_imports[(10, 100)])
            sync.assert_not_awaited()
            legacy.assert_not_awaited()
            get_file.assert_not_awaited()

            await self.dispatch('/cancel_import_clients')
            await self.dispatch(None, document=self.sync_document())
            sync.assert_awaited_once()
            legacy.assert_not_awaited()

            await self.dispatch('/import_clients')
            await self.dispatch('/cancel_excel_sync')
            sync.return_value = False
            await self.dispatch(None, document=self.sync_document())
            legacy.assert_awaited_once()
            self.assertIs(unrelated, bot.pending_client_imports[(10, 100)])

    async def test_excel_upload_revocation_and_supersession_during_download(self):
        import bot

        with (patch.dict(bot.excel_sync_ui.exports, {}, clear=True),
              patch.dict(os.environ, {'TELEGRAM_OWNER_IDS': '7,10'}),
              patch.object(Message, 'reply_document', new_callable=AsyncMock) as deliver,
              patch.object(ExtBot, 'get_file', new_callable=AsyncMock)):
            for scenario in ('revoked', 'superseded', 'canceled'):
                with self.subTest(scenario=scenario):
                    await self.dispatch('/export_clients')
                    data = deliver.await_args.kwargs['document'].getvalue()
                    first = bot.excel_sync_ui.exports[(7, 70)]
                    await self.dispatch('/sync_clients')
                    entered, resume = asyncio.Event(), asyncio.Event()
                    paths = []

                    async def download(bot_instance, telegram_file, path, **kwargs):
                        paths.append(path)
                        entered.set()
                        await resume.wait()
                        path.write_bytes(data)

                    with (patch.object(bot.excel_sync_ui, 'download_telegram_file', new=download),
                          patch.object(bot.excel_sync_ui, 'read_workbook') as parse):
                        task = asyncio.create_task(self.dispatch(None, document=self.sync_document()))
                        try:
                            await asyncio.wait_for(entered.wait(), 2)
                            if scenario == 'revoked':
                                os.environ['TELEGRAM_OWNER_IDS'] = '10'
                            elif scenario == 'superseded':
                                await self.dispatch('/export_clients')
                            else:
                                await self.dispatch('/cancel_excel_sync')
                            sent = deliver.await_count
                        finally:
                            resume.set()
                            await asyncio.wait_for(task, 2)
                        parse.assert_not_called()
                    self.assertEqual(sent, deliver.await_count)
                    self.assertFalse(paths[0].parent.exists())
                    self.assertIsNot(first, bot.excel_sync_ui.exports.get((7, 70)))
                    os.environ['TELEGRAM_OWNER_IDS'] = '7,10'

    def lookup_preview_message(self, message_id=500, chat=70, chat_type=Chat.PRIVATE, author=None):
        message = Message(message_id, datetime(2026, 11, 14, tzinfo=timezone.utc),
                          Chat(chat, chat_type), from_user=author or self.app.bot.bot)
        message.set_bot(self.app.bot)
        return message

    async def dispatch_lookup_callback(self, data, message, *, user=7, inline_message_id=None):
        self.number += 1
        self.reply.reset_mock()
        query = CallbackQuery(str(self.number), User(user, 'Synthetic User', False), 'synthetic-chat',
                              message=message, inline_message_id=inline_message_id, data=data)
        query.set_bot(self.app.bot)
        update = Update(self.number, callback_query=query)
        update.set_bot(self.app.bot)
        await self.app.process_update(update)
        return ''.join(call.args[0] for call in self.reply.await_args_list)

    async def test_lookup_buttons_and_slash_share_one_claim(self):
        import bot

        preview = self.lookup_preview_message()
        self.reply.return_value = preview
        entered = asyncio.Event()
        resume = asyncio.Event()

        async def acknowledge(*args, **kwargs):
            entered.set()
            await resume.wait()

        with (patch.object(CallbackQuery, 'answer', new=AsyncMock(side_effect=acknowledge)),
              patch.object(ExtBot, 'edit_message_reply_markup', new_callable=AsyncMock) as edit,
              patch.object(self.crm, 'read_selected_client', wraps=self.crm.read_selected_client) as read):
            text = await self.voice_lookup('John Smyth')
            request = bot.pending_client_lookups[(7, 70)]
            keyboard = self.reply.await_args.kwargs['reply_markup'].inline_keyboard
            select, cancel = (row[0] for row in keyboard)
            self.assertEqual(select.text, 'John Smith')
            self.assertIn('Cancel', cancel.text)
            self.assertLessEqual(len(select.callback_data.encode()), 64)
            self.assertNotIn(request.choices[0][0], select.callback_data)
            self.assertNotIn('john@example.com', text)
            self.assertEqual(request.preview_message_id, preview.message_id)

            press = asyncio.create_task(self.dispatch_lookup_callback(select.callback_data, preview))
            try:
                await asyncio.wait_for(entered.wait(), 2)
                self.assertIn('john@example.com', self.reply.await_args.args[0])
                self.assertIn('No active client lookup', await self.dispatch(f'/select_client {request.token} 1'))
                read.assert_called_once_with(*request.choices[0])
            finally:
                resume.set()
                await asyncio.wait_for(press, 2)
            read.assert_called_once_with(*request.choices[0])
            edit.assert_awaited_once_with(chat_id=70, message_id=preview.message_id, reply_markup=None)
            self.assertEqual('', await self.dispatch_lookup_callback(select.callback_data, preview))

            await self.voice_lookup('John Smyth')
            request = bot.pending_client_lookups[(7, 70)]
            select = self.reply.await_args.kwargs['reply_markup'].inline_keyboard[0][0]
            self.assertIn('john@example.com', await self.dispatch(f'/select_client {request.token} 1'))
            self.assertEqual('', await self.dispatch_lookup_callback(select.callback_data, preview))
            self.assertEqual(2, read.call_count)

    async def test_delayed_lookup_ack_cannot_defer_disclosure_past_observed_revocation(self):
        import bot

        preview = self.lookup_preview_message()
        entered = asyncio.Event()
        resume = asyncio.Event()
        replies = []

        async def acknowledge(*args, **kwargs):
            entered.set()
            await resume.wait()

        async def reply(text, **kwargs):
            replies.append(text)
            return preview

        self.reply.side_effect = reply
        with (patch.dict(os.environ, {'TELEGRAM_ALLOWED_USER_IDS': '8'}),
              patch.object(CallbackQuery, 'answer', new=AsyncMock(side_effect=acknowledge)) as ack,
              patch.object(ExtBot, 'edit_message_reply_markup', new_callable=AsyncMock) as edit,
              patch.object(self.crm, 'read_selected_client', wraps=self.crm.read_selected_client) as read):
            await self.voice_lookup('John Smyth', user=8)
            request = bot.pending_client_lookups[(8, 70)]
            data = f'lk1:{request.token}:s:1'
            press = asyncio.create_task(self.dispatch_lookup_callback(data, preview, user=8))
            try:
                await asyncio.wait_for(entered.wait(), 2)
                submitted = list(replies)
                os.environ['TELEGRAM_ALLOWED_USER_IDS'] = ''
                self.assertEqual('', await self.dispatch('/list_clients', user=8))
                os.environ['TELEGRAM_ALLOWED_USER_IDS'] = '8'
            finally:
                resume.set()
                await asyncio.wait_for(press, 2)
            self.assertIn('john@example.com', submitted[-1])
            self.assertEqual(replies, submitted)
            read.assert_called_once_with(*request.choices[0])
            ack.assert_awaited_once()
            edit.assert_awaited_once()
            self.assertIn('No active client lookup', await self.dispatch(f'/select_client {request.token} 1', user=8))

    async def test_lookup_callbacks_validate_origin_action_and_supersession(self):
        import bot

        preview = self.lookup_preview_message()
        self.reply.return_value = preview
        with (patch.dict(os.environ, {'TELEGRAM_ALLOWED_USER_IDS': '8', 'TELEGRAM_ALLOWED_CHAT_IDS': '70,71'}),
              patch.object(CallbackQuery, 'answer', new_callable=AsyncMock),
              patch.object(ExtBot, 'edit_message_reply_markup', new_callable=AsyncMock),
              patch.object(self.crm, 'read_selected_client') as read):
            await self.voice_lookup('John Smyth')
            old = bot.pending_client_lookups[(7, 70)]
            self.reply.return_value = self.lookup_preview_message(501)
            await self.voice_lookup('John Smyth')
            current = bot.pending_client_lookups[(7, 70)]
            new_preview = self.reply.return_value
            valid = f'lk1:{current.token}:s:1'
            for data, message, user in (
                (valid, new_preview, 8),
                (valid, new_preview, 96),
                (valid, self.lookup_preview_message(501, chat=71), 7),
                (valid, self.lookup_preview_message(501, chat_type=Chat.GROUP), 7),
                (valid, preview, 7),
                (valid, self.lookup_preview_message(501, author=User(1000, 'Other bot', True)), 7),
                (f'lk1:{old.token}:s:1', preview, 7),
                (f'lk1:{"Z" * 32}:s:1', new_preview, 7),
                (f'lk1:{current.token}:delete', new_preview, 7),
                (f'lk1:{current.token}:s:3', new_preview, 7),
                (f'lk1:{current.token}:c:1', new_preview, 7),
            ):
                with self.subTest(message_id=message.message_id, user=user, action=data[-8:]):
                    self.assertEqual('', await self.dispatch_lookup_callback(data, message, user=user))
                    self.assertIs(bot.pending_client_lookups[(7, 70)], current)
            self.assertEqual('', await self.dispatch_lookup_callback(valid, new_preview, inline_message_id='fake'))
            self.assertIs(bot.pending_client_lookups[(7, 70)], current)
            self.assertIn('lookup canceled', await self.dispatch_lookup_callback(f'lk1:{current.token}:c', new_preview))
            self.assertIn('No active client lookup', await self.dispatch(f'/select_client {current.token} 1'))
            read.assert_not_called()

    async def test_lookup_callback_expiry_revocation_and_ui_failures(self):
        import bot

        preview = self.lookup_preview_message()
        self.reply.return_value = preview
        now = [100]
        with (patch.dict(os.environ, {'TELEGRAM_ALLOWED_USER_IDS': '8'}),
              patch('bot.monotonic', side_effect=lambda: now[0]),
              patch.object(CallbackQuery, 'answer', new=AsyncMock(side_effect=NetworkError('synthetic'))) as ack,
              patch.object(ExtBot, 'edit_message_reply_markup', new=AsyncMock(side_effect=NetworkError('synthetic'))) as edit,
              patch.object(self.crm, 'read_selected_client', wraps=self.crm.read_selected_client) as read):
            for scenario in ('expiry', 'revocation', 'successful selection'):
                with self.subTest(scenario=scenario):
                    await self.voice_lookup('John Smyth', user=8)
                    request = bot.pending_client_lookups[(8, 70)]
                    data = f'lk1:{request.token}:s:1'
                    if scenario == 'expiry':
                        now[0] += 300
                    elif scenario == 'revocation':
                        os.environ['TELEGRAM_ALLOWED_USER_IDS'] = ''
                    result = await self.dispatch_lookup_callback(data, preview, user=8)
                    self.assertEqual('john@example.com' in result, scenario == 'successful selection')
                    self.assertNotIn((8, 70), bot.pending_client_lookups)
                    os.environ['TELEGRAM_ALLOWED_USER_IDS'] = '8'
                    self.assertIn('No active client lookup', await self.dispatch(f'/select_client {request.token} 1', user=8))
            ack.assert_awaited()
            edit.assert_awaited_once()
            read.assert_called_once()

    async def test_lookup_callback_reloads_selected_uuid_and_rejects_renamed_record(self):
        import bot

        manager, path = self.chinese_lookup_store('林小禾')
        preview = self.lookup_preview_message()
        self.reply.return_value = preview
        with (patch('bot.crm', manager),
              patch.object(CallbackQuery, 'answer', new_callable=AsyncMock),
              patch.object(ExtBot, 'edit_message_reply_markup', new_callable=AsyncMock)):
            await self.voice_lookup('林小河')
            request = bot.pending_client_lookups[(7, 70)]
            root = ElementTree.fromstring(path.read_bytes())
            root.find('clients/client/name').text = '林小何'
            path.write_bytes(ElementTree.tostring(root))
            before = path.read_bytes()
            reply = await self.dispatch_lookup_callback(f'lk1:{request.token}:s:1', preview)
            self.assertIn('record is unavailable or changed', reply)
            self.assertNotIn('@example.test', reply)
            self.assertFalse(bot.pending_client_lookups)
            self.assertEqual(path.read_bytes(), before)

    async def test_deletion_buttons_and_commands_share_claim_before_acknowledgment(self):
        import bot

        manager = ClientManager(self.path.with_name('button-deletion.xml'))
        manager.add_client('Synthetic Voice')
        manager.add_client('Synthetic Slash')
        preview = self.lookup_preview_message()
        self.reply.return_value = preview
        entered = asyncio.Event()
        finish = asyncio.Event()

        async def acknowledge(*args, **kwargs):
            entered.set()
            await finish.wait()

        with (patch('bot.crm', manager),
              patch.object(CallbackQuery, 'answer', new=AsyncMock(side_effect=acknowledge)),
              patch.object(ExtBot, 'edit_message_reply_markup', new_callable=AsyncMock) as edit,
              patch.object(manager, 'delete_client_if_unchanged', wraps=manager.delete_client_if_unchanged) as delete,
              patch.object(ExtBot, 'get_file', new=AsyncMock(return_value=SimpleNamespace(download_to_drive=AsyncMock()))),
              patch('bot.transcribe_voice_file', return_value='Delete client Synthetic Voice'),
              patch('bot.extract_voice_intent_with_openai',
                    return_value={'intent': 'delete_client', 'client_name': 'Synthetic Voice'})):
            self.assertIn('/confirm_delete_client', await self.dispatch(None, voice=True))
            request = bot.pending_deletions[(7, 70)]
            confirm, cancel = self.reply.await_args.kwargs['reply_markup'].inline_keyboard[0]
            self.assertIn('Confirm Delete', confirm.text)
            self.assertIn('Cancel', cancel.text)
            self.assertNotIn(request.client_id, confirm.callback_data)
            callback = asyncio.create_task(self.dispatch_lookup_callback(confirm.callback_data, preview))
            try:
                await asyncio.wait_for(entered.wait(), 2)
                self.assertIsNone(manager.get_client('Synthetic Voice'))
                self.assertIn('Client deleted', self.reply.await_args.args[0])
                self.assertIn('No client deletion', await self.dispatch(f'/confirm_delete_client {request.request_id}'))
                delete.assert_called_once()
            finally:
                finish.set()
                await asyncio.wait_for(callback, 2)
            self.assertEqual('', await self.dispatch_lookup_callback(confirm.callback_data, preview))
            edit.assert_awaited_once_with(chat_id=70, message_id=preview.message_id, reply_markup=None)

            self.reply.return_value = self.lookup_preview_message(501)
            await self.dispatch('/delete_client Synthetic Slash')
            request = bot.pending_deletions[(7, 70)]
            confirm = self.reply.await_args.kwargs['reply_markup'].inline_keyboard[0][0]
            self.assertIn('Client deleted', await self.dispatch(f'/confirm_delete_client {request.request_id}'))
            self.assertEqual('', await self.dispatch_lookup_callback(confirm.callback_data, self.reply.return_value))
            self.assertEqual(2, delete.call_count)

    async def test_deletion_callback_origin_revocation_and_cancellation(self):
        import bot

        field = 'TELEGRAM_CLIENT_DELETE_USER_IDS'
        env = {'APP_ENV': 'production', 'TELEGRAM_ALLOWED_USER_IDS': '8,9', field: '8',
               'TELEGRAM_ALLOWED_CHAT_IDS': '70,71'}
        preview = self.lookup_preview_message()
        self.reply.return_value = preview
        with (patch.dict(os.environ, env),
              patch('authorization._startup_authorization', ('production', frozenset({8}))),
              patch.object(CallbackQuery, 'answer', new_callable=AsyncMock),
              patch.object(ExtBot, 'edit_message_reply_markup', new_callable=AsyncMock) as edit,
              patch.object(self.crm, 'delete_client_if_unchanged') as delete):
            await self.dispatch('/delete_client John Smith', user=8)
            request = bot.pending_deletions[(8, 70)]
            data = f'del1:{request.request_id}:confirm'
            for callback_data, message, user in (
                (data, preview, 9),
                (data, preview, 99),
                (data, self.lookup_preview_message(501), 8),
                (data, self.lookup_preview_message(chat=71), 8),
                (data, self.lookup_preview_message(chat_type=Chat.GROUP), 8),
                (data, self.lookup_preview_message(author=User(1000, 'Other bot', True)), 8),
                (f'del1:{"Z" * 22}:confirm', preview, 8),
                (f'del1:{request.request_id}:select', preview, 8),
                (f'lk1:{request.request_id}:c', preview, 8),
            ):
                self.assertEqual('', await self.dispatch_lookup_callback(callback_data, message, user=user))
                self.assertIs(bot.pending_deletions[(8, 70)], request)
            os.environ[field] = ''
            self.assertEqual('', await self.dispatch_lookup_callback(data, preview, user=8))
            self.assertNotIn((8, 70), bot.pending_deletions)
            os.environ[field] = '8'
            self.assertEqual('', await self.dispatch_lookup_callback(data, preview, user=8))
            await self.dispatch('/delete_client John Smith', user=8)
            current = bot.pending_deletions[(8, 70)]
            self.assertIn('Client deletion canceled', await self.dispatch_lookup_callback(
                f'del1:{current.request_id}:cancel', preview, user=8))
            self.assertIn('No client deletion', await self.dispatch(f'/confirm_delete_client {current.request_id}', user=8))
            edit.assert_awaited_once()
            delete.assert_not_called()

    async def test_deletion_callback_expiry_stale_fingerprint_and_failed_delivery(self):
        import bot

        manager = ClientManager(self.path.with_name('failed-button-deletion.xml'))
        manager.add_client('Synthetic Client')
        path = Path(manager.xml_path)
        preview = self.lookup_preview_message()
        self.reply.return_value = preview
        now = [100]
        with (patch('bot.crm', manager), patch('bot.monotonic', side_effect=lambda: now[0]),
              patch.object(CallbackQuery, 'answer', new=AsyncMock(side_effect=NetworkError('synthetic'))),
              patch.object(ExtBot, 'edit_message_reply_markup', new=AsyncMock(side_effect=NetworkError('synthetic'))) as edit,
              patch.object(manager, 'delete_client_if_unchanged', wraps=manager.delete_client_if_unchanged) as delete):
            self.reply.side_effect = [NetworkError('synthetic preview failure'), None]
            self.assertIn('Preview delivery failed', await self.dispatch('/delete_client Synthetic Client'))
            self.assertFalse(bot.pending_deletions)
            self.reply.side_effect = None
            for scenario in ('expired', 'stale', 'deleted'):
                await self.dispatch('/delete_client Synthetic Client')
                request = bot.pending_deletions[(7, 70)]
                data = f'del1:{request.request_id}:confirm'
                if scenario == 'expired':
                    now[0] += bot.DELETE_TTL_SECONDS
                elif scenario == 'stale':
                    manager.update_client('Synthetic Client', notes='Synthetic concurrent change')
                else:
                    self.reply.side_effect = [NetworkError('synthetic result failure'), None]
                before = path.read_bytes()
                reply = await self.dispatch_lookup_callback(data, preview)
                if scenario == 'expired':
                    self.assertEqual('', reply)
                elif scenario == 'stale':
                    self.assertIn('record changed', reply)
                else:
                    self.assertIn('Verify the current client list', reply)
                    self.assertIsNone(manager.get_client('Synthetic Client'))
                if scenario != 'deleted':
                    self.assertEqual(path.read_bytes(), before)
                self.assertFalse(bot.pending_deletions)
                self.reply.side_effect = None
                self.assertEqual('', await self.dispatch_lookup_callback(data, preview))
            self.assertEqual(2, edit.await_count)
            self.assertEqual(2, delete.call_count)

    async def test_deletion_button_rechecks_delegate_grant_inside_storage_lock(self):
        import bot
        import client_manager

        manager = ClientManager(self.path.with_name('locked-button-deletion.xml'))
        manager.add_client('Synthetic Client')
        path = Path(manager.xml_path)
        before = path.read_bytes()
        preview = self.lookup_preview_message()
        self.reply.return_value = preview
        transaction = client_manager.memory_write_transaction
        field = 'TELEGRAM_CLIENT_DELETE_USER_IDS'

        @contextmanager
        def revoke_inside_lock(memory_path):
            with transaction(memory_path) as locked:
                os.environ[field] = ''
                yield locked

        with (patch('bot.crm', manager),
              patch.dict(os.environ, {'APP_ENV': 'production', 'TELEGRAM_ALLOWED_USER_IDS': '8', field: '8'}),
              patch('authorization._startup_authorization', ('production', frozenset({8}))),
              patch.object(CallbackQuery, 'answer', new_callable=AsyncMock),
              patch.object(ExtBot, 'edit_message_reply_markup', new_callable=AsyncMock)):
            await self.dispatch('/delete_client Synthetic Client', user=8)
            request = bot.pending_deletions[(8, 70)]
            data = f'del1:{request.request_id}:confirm'
            with patch('client_manager.memory_write_transaction', side_effect=revoke_inside_lock) as lock:
                reply = await self.dispatch_lookup_callback(data, preview, user=8)
                self.assertIn('Request invalid or record changed', reply)
                lock.assert_called_once()
            self.assertEqual(path.read_bytes(), before)
            self.assertFalse(bot.pending_deletions)
            os.environ[field] = '8'
            self.assertEqual('', await self.dispatch_lookup_callback(data, preview, user=8))
            self.assertEqual(path.read_bytes(), before)

    def chinese_lookup_store(self, *names):
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'lookup.xml'
        manager = ClientManager(str(path))
        for index, name in enumerate(names):
            manager.add_client(name, email=f'client{index}@example.test')
        return manager, path

    async def test_chinese_voice_exact_and_single_homophone_share_one_snapshot_policy(self):
        import bot

        manager, path = self.chinese_lookup_store('林小禾')
        original = path.read_bytes()
        with patch('bot.crm', manager):
            with patch.object(manager, '_load_root', wraps=manager._load_root) as load:
                self.assertIn('client0@example.test', await self.voice_lookup('林小禾'))
                load.assert_called_once()
            self.assertFalse(bot.pending_client_lookups)
            preview = await self.voice_lookup('林小河')
            request = bot.pending_client_lookups[(7, 70)]
            self.assertEqual([name for _, name in request.choices], ['林小禾'])
            self.assertIn('1. 林小禾', preview)
            self.assertNotIn('@example.test', preview)
            self.assertNotIn(request.choices[0][0], preview)
            command = f'/select_client {request.token} 1'
            self.assertIn('client0@example.test', await self.dispatch(command))
            self.assertIn('No active client lookup', await self.dispatch(command))
        self.assertEqual(path.read_bytes(), original)

    async def test_chinese_voice_primary_collisions_and_ranking(self):
        import bot

        for names, spoken, expected in (
            (('林小禾', '林小河'), '林小禾', ['林小禾', '林小河']),
            (('林小禾', '林小河'), '林小河', ['林小河', '林小禾']),
            (('測試林明華',), '测试林明华', ['測試林明華']),
            (('測試林明華', '测试林明华'), '测试林明华', ['测试林明华', '測試林明華']),
            (('周崇',), '周重', ['周崇']),
            (('林小禾 Alex Chen',), '林小河 alex chen', ['林小禾 Alex Chen']),
            (('林小禾 Alex Chen',), '林小禾', ['林小禾 Alex Chen']),
        ):
            with self.subTest(spoken=spoken, names=names):
                manager, path = self.chinese_lookup_store(*names)
                original = path.read_bytes()
                with patch('bot.crm', manager):
                    reply = await self.voice_lookup(spoken)
                    request = bot.pending_client_lookups[(7, 70)]
                    self.assertEqual([name for _, name in request.choices], expected)
                    self.assertNotIn('@example.test', reply)
                    self.assertIn('lookup canceled', await self.dispatch(f'/cancel_client_lookup {request.token}'))
                self.assertEqual(path.read_bytes(), original)

    async def test_chinese_voice_different_tones_and_unmatched_latin_do_not_promote(self):
        import bot

        manager, _ = self.chinese_lookup_store('王', '汪', '林小禾 Alex Carter')
        with patch('bot.crm', manager):
            self.assertIn('client0@example.test', await self.voice_lookup('王'))
            self.assertIn('client1@example.test', await self.voice_lookup('汪'))
            self.assertIn('Client not found', await self.voice_lookup('林小河 Bob Stone'))
            self.assertFalse(bot.pending_client_lookups)

    async def test_chinese_voice_rejects_unsafe_collision_sets(self):
        import bot

        for scenario, names in (
            ('overflow', ('林小禾', '林小河', '林小何', '林小荷')),
            ('duplicate', ('林小禾', '林小河')),
            ('invalid inferred', ('林小禾', '林小河')),
            ('invalid exact', ('林小禾',)),
            ('unknown', ('林小禾', '林小𠮷')),
        ):
            with self.subTest(scenario=scenario):
                manager, path = self.chinese_lookup_store(*names)
                root = ElementTree.fromstring(path.read_bytes())
                rows = root.findall('clients/client')
                if scenario == 'duplicate':
                    rows[-1].find('name').text = names[0]
                if scenario.startswith('invalid'):
                    del rows[-1].attrib['id']
                path.write_bytes(ElementTree.tostring(root))
                original = path.read_bytes()
                with patch('bot.crm', manager):
                    reply = await self.voice_lookup('林小禾')
                    self.assertIn('full name of one client', reply)
                    self.assertNotIn('@example.test', reply)
                    self.assertFalse(bot.pending_client_lookups)
                self.assertEqual(path.read_bytes(), original)

    async def test_chinese_voice_exact_fails_closed_on_dependency_or_scan_limits(self):
        import bot
        from chinese_name_matcher import _load_dependencies

        manager, _ = self.chinese_lookup_store('林小禾')
        convert, read = _load_dependencies()
        with patch('bot.crm', manager):
            for loader in (
                {'side_effect': ImportError('synthetic dependency load')},
                {'return_value': (lambda name: name, read)},
                {'return_value': (convert, lambda _: [['<unknown>5']])},
            ):
                with (patch('chinese_name_matcher._load_dependencies', **loader),
                      patch.object(manager, 'read_voice_lookup') as read_lookup):
                    self.assertIn('full name of one client', await self.voice_lookup('林小禾'))
                    read_lookup.assert_not_called()
            with patch('chinese_name_matcher.MAX_CANDIDATES', 0):
                self.assertIn('full name of one client', await self.voice_lookup('林小禾'))
            self.assertFalse(bot.pending_client_lookups)

    async def test_chinese_voice_selection_expiry_revocation_and_stale_identity(self):
        import bot

        manager, path = self.chinese_lookup_store('林小禾')
        now = [100]
        with (patch('bot.crm', manager), patch('bot.monotonic', side_effect=lambda: now[0]),
              patch.dict(os.environ, {'TELEGRAM_ALLOWED_USER_IDS': '8'})):
            for scenario in ('expiry', 'revocation', 'stale'):
                with self.subTest(scenario=scenario):
                    await self.voice_lookup('林小河', user=8)
                    request = bot.pending_client_lookups[(8, 70)]
                    command = f'/select_client {request.token} 1'
                    if scenario == 'expiry':
                        now[0] += bot.CLIENT_LOOKUP_TTL_SECONDS
                    elif scenario == 'revocation':
                        os.environ['TELEGRAM_ALLOWED_USER_IDS'] = ''
                        self.assertEqual('', await self.dispatch(command, user=8))
                        os.environ['TELEGRAM_ALLOWED_USER_IDS'] = '8'
                    else:
                        root = ElementTree.fromstring(path.read_bytes())
                        root.find('clients/client/name').text = '林小何'
                        path.write_bytes(ElementTree.tostring(root))
                    original = path.read_bytes()
                    reply = await self.dispatch(command, user=8)
                    self.assertIn('record is unavailable or changed' if scenario == 'stale'
                                  else 'No active client lookup', reply)
                    self.assertNotIn('@example.test', reply)
                    self.assertEqual(path.read_bytes(), original)

    async def test_voice_lookup_exact_prefix_and_fuzzy_require_correct_disclosure(self):
        import bot

        self.assertIn('john@example.com', await self.voice_lookup('John Smith'))
        self.assertFalse(bot.pending_client_lookups)
        for name, count in (('John', 2), ('John Smyth', 1), ('John Smith', 1)):
            with self.subTest(name=name, count=count):
                # Changing only case still requires explicit selection.
                spoken = name.lower() if name == 'John Smith' else name
                preview = await self.voice_lookup(spoken)
                request = bot.pending_client_lookups[(7, 70)]
                self.assertTrue(request.armed)
                self.assertEqual(len(request.choices), count)
                self.assertIn('1. John Smith' if count == 1 else 'John Smith', preview)
                self.assertNotIn('@example.com', preview)
                self.assertIn(request.token, preview)
                client_id, _ = next(choice for choice in request.choices if choice[1] == 'John Smith')
                self.assertNotIn(client_id, preview)
                choice = next(i for i, item in enumerate(request.choices, 1) if item[0] == client_id)
                command = f'/select_client {request.token} {choice}'
                self.assertIn('john@example.com', await self.dispatch(command))
                self.assertIn('No active client lookup', await self.dispatch(command))
        self.assertIn('john@example.com', await self.dispatch('/get_client John Smith'))

    async def test_voice_lookup_session_scope_cancellation_and_revocation(self):
        import bot

        with patch.dict(os.environ, {'TELEGRAM_ALLOWED_USER_IDS': '8,9', 'TELEGRAM_ALLOWED_CHAT_IDS': '70,71'}):
            await self.voice_lookup('John Smyth', user=8)
            original = bot.pending_client_lookups[(8, 70)]
            select = f'/select_client {original.token} 1'
            cancel = f'/cancel_client_lookup {original.token}'
            with patch.object(self.crm, 'read_selected_client', wraps=self.crm.read_selected_client) as read:
                for command in (select, cancel):
                    for context in ({'user': 9}, {'user': 8, 'chat': 71}, {'user': 99},
                                    {'user': 8, 'chat_type': Chat.GROUP}, {'user': 8, 'edited': True},
                                    {'user': 8, 'is_bot': True}):
                        self.assertNotIn('john@example.com', await self.dispatch(command, **context))
                        self.assertIs(bot.pending_client_lookups[(8, 70)], original)
                read.assert_not_called()
                self.assertIn('lookup canceled', await self.dispatch(cancel, user=8))
                self.assertIn('No active client lookup', await self.dispatch(select, user=8))
                read.assert_not_called()

            await self.voice_lookup('John Smyth', user=8)
            request = bot.pending_client_lookups[(8, 70)]
            os.environ['TELEGRAM_ALLOWED_USER_IDS'] = '9'
            self.assertEqual('', await self.dispatch('/list_clients', user=8, chat=71))
            os.environ['TELEGRAM_ALLOWED_USER_IDS'] = '8,9'
            self.assertIn('No active client lookup', await self.dispatch(f'/select_client {request.token} 1', user=8))
            preview = await self.voice_lookup('John Smyth', user=8, chat_type=Chat.GROUP)
            self.assertIn('private chat', preview)
            self.assertNotIn('John Smith', preview)
            self.assertFalse(bot.pending_client_lookups)

    async def test_voice_lookup_duplicate_names_and_stale_uuid_rejected(self):
        import bot

        tree = ElementTree.fromstring(self.before)
        clients = tree.find('clients')
        john = next(row for row in clients if row.findtext('name') == 'John Smith')
        other = next(row for row in clients if row.findtext('name') == 'John Lee')
        path = self.path.with_name('lookup.xml')
        for change in ('rename', 'duplicate id', 'noncanonical alias', 'deleted'):
            with self.subTest(change=change), patch('bot.crm', ClientManager(str(path))):
                path.write_bytes(self.before)
                await self.voice_lookup('John Smyth')
                request = bot.pending_client_lookups[(7, 70)]
                after = deepcopy(tree)
                rows = after.find('clients')
                selected = rows[list(clients).index(john)]
                peer = rows[list(clients).index(other)]
                if change == 'rename':
                    selected.find('name').text = 'New Synthetic Name'
                elif change == 'deleted':
                    rows.remove(selected)
                else:
                    peer.set('id', selected.get('id').upper() if change == 'noncanonical alias' else selected.get('id'))
                path.write_bytes(ElementTree.tostring(after))
                before_select = path.read_bytes()
                self.assertIn('record is unavailable or changed',
                              await self.dispatch(f'/select_client {request.token} 1'))
                self.assertEqual(path.read_bytes(), before_select)
                self.assertFalse(bot.pending_client_lookups)

        other.find('name').text = 'John Smith'
        path.write_bytes(ElementTree.tostring(tree))
        with patch('bot.crm', ClientManager(str(path))):
            reply = await self.voice_lookup('John Smith')
            self.assertIn('full name of one client', reply)
            self.assertNotIn('john@example.com', reply)
            self.assertFalse(bot.pending_client_lookups)

    async def test_voice_lookup_preview_arming_expiry_and_supersession(self):
        import bot

        now = [100]
        entered = asyncio.Event()
        finish = asyncio.Event()

        async def deliver(message, **kwargs):
            if 'Select a client.' in message and not entered.is_set():
                entered.set()
                await finish.wait()
                raise RuntimeError('Synthetic delivery failure')

        self.reply.side_effect = deliver
        with patch('bot.monotonic', side_effect=lambda: now[0]):
            sending = asyncio.create_task(self.voice_lookup('John Smyth'))
            try:
                await asyncio.wait_for(entered.wait(), 2)
                old = bot.pending_client_lookups[(7, 70)]
                self.assertFalse(old.armed)
                self.assertIn('No active client lookup', await self.dispatch(f'/select_client {old.token} 1'))
                self.assertIn('Select a client', await self.voice_lookup('John'))
                latest = bot.pending_client_lookups[(7, 70)]
                self.assertTrue(latest.armed)
            finally:
                finish.set()
                await asyncio.wait_for(sending, 2)
            self.assertIs(bot.pending_client_lookups[(7, 70)], latest)
            self.assertIn('No active client lookup', await self.dispatch(f'/select_client {old.token} 1'))
            now[0] += 300
            self.assertIn('No active client lookup', await self.dispatch(f'/select_client {latest.token} 1'))
            self.assertFalse(bot.pending_client_lookups)

        self.reply.side_effect = [RuntimeError('Synthetic delivery failure'), None]
        await self.voice_lookup('John Smyth')
        self.assertFalse(bot.pending_client_lookups)

        entered.clear()
        finish.clear()
        self.reply.side_effect = deliver
        sending = asyncio.create_task(self.voice_lookup('John Smyth'))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            request = bot.pending_client_lookups[(7, 70)]
            self.assertIn('lookup canceled', await self.dispatch(f'/cancel_client_lookup {request.token}'))
        finally:
            finish.set()
            await asyncio.wait_for(sending, 2)
        self.assertFalse(bot.pending_client_lookups)

    async def test_voice_lookup_ambiguous_fuzzy_preview_caps_candidates(self):
        import bot

        path = self.path.with_name('ambiguous-lookup.xml')
        manager = ClientManager(str(path))
        for name in ('Alex Chen', 'Alex Chon', 'Alex Chun', 'Alex Chin'):
            manager.add_client(name, email='hidden@example.com')
        before = path.read_bytes()
        with patch('bot.crm', manager):
            preview = await self.voice_lookup('Alex Chan')
            request = bot.pending_client_lookups[(7, 70)]
            self.assertEqual(len(request.choices), 3)
            for _, name in request.choices:
                self.assertIn(name, preview)
            self.assertNotIn('hidden@example.com', preview)
            self.assertEqual(path.read_bytes(), before)

    async def test_voice_lookup_revocation_while_delivering_preserves_other_sessions(self):
        import bot

        entered = asyncio.Event()
        finish = asyncio.Event()
        marker = object()
        key = (8, 70)

        async def deliver(message, **kwargs):
            if 'Select a client.' in message:
                entered.set()
                await finish.wait()

        self.reply.side_effect = deliver
        with (patch.dict(os.environ, {'TELEGRAM_ALLOWED_USER_IDS': '8'}),
              patch('bot.pending_client_actions', {key: marker}),
              patch('bot.pending_client_imports', {key: marker})):
            for observe_by_update in (False, True):
                entered.clear()
                finish.clear()
                pending = asyncio.create_task(self.voice_lookup('John Smyth', user=8))
                try:
                    await asyncio.wait_for(entered.wait(), 2)
                    request = bot.pending_client_lookups[key]
                    os.environ['TELEGRAM_ALLOWED_USER_IDS'] = ''
                    if observe_by_update:
                        self.assertEqual('', await self.dispatch('/list_clients', user=8))
                        os.environ['TELEGRAM_ALLOWED_USER_IDS'] = '8'
                finally:
                    finish.set()
                    await asyncio.wait_for(pending, 2)
                self.assertNotIn(key, bot.pending_client_lookups)
                os.environ['TELEGRAM_ALLOWED_USER_IDS'] = '8'
                self.assertIn('No active client lookup', await self.dispatch(f'/select_client {request.token} 1', user=8))
                self.assertIs(bot.pending_client_actions[key], marker)
                self.assertIs(bot.pending_client_imports[key], marker)

    async def test_voice_lookup_checks_authorization_after_storage_reads(self):
        import bot

        with patch.dict(os.environ, {'TELEGRAM_ALLOWED_USER_IDS': '8'}):
            read_lookup = self.crm.read_voice_lookup
            read_selected = self.crm.read_selected_client

            def revoke_after_read(read, *args):
                result = read(*args)
                os.environ['TELEGRAM_ALLOWED_USER_IDS'] = ''
                return result

            for name in ('John Smith', 'John Smyth'):
                with patch.object(self.crm, 'read_voice_lookup', side_effect=lambda name: revoke_after_read(read_lookup, name)):
                    self.assertEqual('', await self.voice_lookup(name, user=8))
                self.assertFalse(bot.pending_client_lookups)
                os.environ['TELEGRAM_ALLOWED_USER_IDS'] = '8'

            await self.voice_lookup('John Smyth', user=8)
            original = bot.pending_client_lookups[(8, 70)]
            command = f'/select_client {original.token} 1'
            with patch.object(self.crm, 'read_selected_client', side_effect=lambda *args: revoke_after_read(read_selected, *args)):
                self.assertEqual('', await self.dispatch(command, user=8))
            os.environ['TELEGRAM_ALLOWED_USER_IDS'] = '8'
            self.assertIn('No active client lookup', await self.dispatch(command, user=8))

    async def test_voice_lookup_expiry_during_selected_record_read(self):
        import bot

        read_selected = self.crm.read_selected_client
        now = [100]

        def read_and_expire(*args):
            report = read_selected(*args)
            now[0] += 300
            return report

        with patch('bot.monotonic', side_effect=lambda: now[0]):
            await self.voice_lookup('John Smyth')
            original = bot.pending_client_lookups[(7, 70)]
            command = f'/select_client {original.token} 1'
            with patch.object(self.crm, 'read_selected_client', side_effect=read_and_expire):
                reply = await self.dispatch(command)
            self.assertIn('Client lookup expired', reply)
            self.assertNotIn('john@example.com', reply)
            self.assertIn('No active client lookup', await self.dispatch(command))

    async def test_diagnostic_eligibility_loss_preserves_armed_client_lookup(self):
        import bot

        await self.voice_lookup('John Smyth')
        original = bot.pending_client_lookups[(7, 70)]
        audio = SimpleNamespace(download_to_drive=AsyncMock())
        with (patch.object(self.probe, 'consume', return_value='active'),
              patch.object(self.probe, 'permitted', side_effect=[True, False]),
              patch.object(ExtBot, 'get_file', new=AsyncMock(return_value=audio)),
              patch('bot.transcribe_voice_file', return_value='Get client John Smith'),
              patch('bot.analyze_synthetic_transcript') as analyze):
            self.assertEqual('', await self.dispatch(None, voice=True))
            analyze.assert_not_called()
        self.assertIs(bot.pending_client_lookups[(7, 70)], original)
        self.assertIn('john@example.com', await self.dispatch(f'/select_client {original.token} 1'))

    async def test_voice_lookup_never_offers_candidates_with_invalid_ids(self):
        import bot

        path = self.path.with_name('invalid-candidate-ids.xml')
        path.write_bytes(self.before)
        manager = ClientManager(str(path))
        with patch('bot.crm', manager):
            for failure in ('missing', 'malformed', 'duplicate'):
                with self.subTest(failure=failure):
                    root = ElementTree.fromstring(self.before)
                    records = {row.findtext('name'): row for row in root.findall('clients/client')}
                    candidate = records['John Smith']
                    if failure == 'missing':
                        del candidate.attrib['id']
                    else:
                        candidate.set('id', 'invalid' if failure == 'malformed' else records['John Lee'].get('id'))
                    path.write_bytes(ElementTree.tostring(root))
                    before = path.read_bytes()
                    reply = await self.voice_lookup('John Smyth')
                    self.assertIn('full name of one client', reply)
                    self.assertNotIn('/select_client', reply)
                    self.assertFalse(bot.pending_client_lookups)
                    self.assertEqual(path.read_bytes(), before)

    async def test_disabled_voice_keeps_text_available_and_unknown_users_silent(self):
        with (patch('bot.VOICE_ENABLED', False),
              patch.object(ExtBot, 'get_file', new_callable=AsyncMock) as download,
              patch('bot.transcribe_voice_file') as transcribe):
            self.assertIn('Voice is disabled', await self.dispatch(None, voice=True))
            self.assertEqual('', await self.dispatch(None, user=98, voice=True))
            self.assertIn('Dispatch Test Client', await self.dispatch('/list_clients'))
        download.assert_not_awaited()
        transcribe.assert_not_awaited()

    async def test_voice_bounds_rejection_before_provider_or_routing(self):
        with (patch.object(ExtBot, 'get_file', new_callable=AsyncMock) as download,
              patch('bot.transcribe_voice_file') as transcribe,
              patch('bot.parse_crm_request') as route):
            oversized = Voice('synthetic', 'unique', 121, file_size=1)
            self.assertIn('120 seconds', await self.dispatch(None, voice=oversized))
            download.assert_not_awaited()

            async def mismatched_download(bot_instance, telegram_file, path):
                with path.open('wb') as audio:
                    audio.truncate(10 * 1024 * 1024 + 1)
                self.audio_path = path

            with patch('bot.download_voice_file', new=mismatched_download):
                self.assertIn('10 MiB', await self.dispatch(None, voice=True))
            self.assertFalse(self.audio_path.parent.exists())
        transcribe.assert_not_awaited()
        route.assert_not_called()

    async def test_voice_rejection_never_routes_and_cleans_up(self):
        for outcome in (Outcome.UNSUPPORTED, Outcome.INDETERMINATE, Outcome.MALFORMED, Outcome.UNAVAILABLE):
            with (self.subTest(outcome=outcome),
                  patch.object(ExtBot, 'get_file', new=AsyncMock(return_value=SimpleNamespace(download_to_drive=AsyncMock()))),
                  patch('bot.transcribe_voice_file', side_effect=TranscriptionRejected(outcome)) as transcribe,
                  patch('bot.parse_crm_request') as parse,
                  patch('bot.extract_voice_intent_with_openai') as intent,
                  patch('bot.analyze_synthetic_transcript') as diagnostic,
                  patch.object(self.crm, 'list_clients') as lookup):
                self.assertTrue(await self.dispatch(None, voice=True))
                path = transcribe.await_args.args[0]
                self.assertFalse(path.parent.exists())
                for mock in (parse, intent, diagnostic, lookup):
                    mock.assert_not_called()

    async def test_voice_admission_cancellation_and_post_stt_revocation(self):
        import bot

        entered = asyncio.Event()
        complete = asyncio.Event()
        paths = []

        async def transcribe(path, **kwargs):
            paths.append(path)
            entered.set()
            await complete.wait()
            return 'Who should I follow up with today?'

        audio = SimpleNamespace(download_to_drive=AsyncMock())
        with patch.dict(os.environ, {'TELEGRAM_ALLOWED_USER_IDS': '8'}):
            await self.voice_lookup('John Smyth', user=8)
            original = bot.pending_client_lookups[(8, 70)]
            await self.assert_post_stt_revocation(entered, complete, paths, transcribe, audio)
            self.assertNotIn((8, 70), bot.pending_client_lookups)
            os.environ['TELEGRAM_ALLOWED_USER_IDS'] = '8'
            self.assertIn('No active client lookup', await self.dispatch(f'/select_client {original.token} 1', user=8))

    async def assert_post_stt_revocation(self, entered, complete, paths, transcribe, audio):
        with (
              patch.object(ExtBot, 'get_file', new=AsyncMock(return_value=audio)) as download,
              patch('bot.transcribe_voice_file', side_effect=transcribe),
              patch('bot.parse_crm_request') as route):
            first = asyncio.create_task(self.dispatch(None, user=8, voice=True))
            await asyncio.wait_for(entered.wait(), 2)
            self.assertTrue(paths[0].is_file())
            self.assertIn('Another voice message', await self.dispatch(None, voice=True))
            download.assert_awaited_once()
            first.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await first
            self.assertFalse(paths[0].parent.exists())

            entered.clear()
            second = asyncio.create_task(self.dispatch(None, user=8, voice=True))
            await asyncio.wait_for(entered.wait(), 2)
            os.environ['TELEGRAM_ALLOWED_USER_IDS'] = ''
            complete.set()
            self.assertEqual('', await asyncio.wait_for(second, 2))
            self.assertFalse(paths[1].parent.exists())
            route.assert_not_called()

    async def test_voice_revocation_during_download_or_before_retry(self):
        import bot

        for during_download in (True, False):
            entered = asyncio.Event()
            complete = asyncio.Event()
            paths = []

            async def download(bot_instance, telegram_file, path):
                paths.append(path)
                path.write_bytes(b'synthetic audio')
                if during_download:
                    entered.set()
                    await complete.wait()

            async def provider(**kwargs):
                entered.set()
                await complete.wait()
                return SimpleNamespace(text='List clients', model_extra={})

            create = AsyncMock(side_effect=provider)
            sdk = SimpleNamespace(audio=SimpleNamespace(transcriptions=SimpleNamespace(create=create)),
                                  close=AsyncMock())
            sdk.__aenter__ = AsyncMock(return_value=sdk)
            with (self.subTest(during_download=during_download),
                  patch.dict(os.environ, {'TELEGRAM_ALLOWED_USER_IDS': '8', 'OPENAI_API_KEY': 'synthetic'})):
                await self.voice_lookup('John Smyth', user=8)
                original = bot.pending_client_lookups[(8, 70)]
                await self.voice_lookup('John Smyth')
                other = bot.pending_client_lookups[(7, 70)]
                await self.assert_voice_revocation_before_submission(during_download, entered, complete, paths, download, create, sdk)
                self.assertNotIn((8, 70), bot.pending_client_lookups)
                self.assertIs(bot.pending_client_lookups[(7, 70)], other)
                os.environ['TELEGRAM_ALLOWED_USER_IDS'] = '8'
                self.assertIn('No active client lookup', await self.dispatch(f'/select_client {original.token} 1', user=8))

    async def assert_voice_revocation_before_submission(self, during_download, entered, complete, paths, download, create, sdk):
        import bot

        with (
                  patch.object(ExtBot, 'get_file', new_callable=AsyncMock),
                  patch('bot.download_voice_file', new=download),
                  patch('voice_transcription.AsyncOpenAI', return_value=sdk) as factory,
                  patch('bot.parse_crm_request') as route,
                  patch.object(self.crm, 'list_clients') as lookup):
            request = asyncio.create_task(self.dispatch(None, user=8, voice=True))
            await asyncio.wait_for(entered.wait(), 2)
            os.environ['TELEGRAM_ALLOWED_USER_IDS'] = ''
            complete.set()
            self.assertEqual('', await asyncio.wait_for(request, 2))
            if during_download:
                factory.assert_not_called()
                create.assert_not_awaited()
            else:
                create.assert_awaited_once()
                sdk.close.assert_awaited_once()
            route.assert_not_called()
            lookup.assert_not_called()
            self.assertFalse(bot.voice_slot.locked())
            self.assertFalse(paths[0].parent.exists())

    async def test_daily_user_can_use_onboarding_crm_and_bilingual_voice(self):
        with patch.dict('os.environ', {'TELEGRAM_ALLOWED_USER_IDS': '8'}):
            for command in ('/start', '/help', '/tour', '1', '/cancel_tour'):
                self.assertTrue(await self.dispatch(command, user=8))
            for command in ('/list_clients', '/get_client Dispatch Test Client', '/daily_brief',
                            '今天哪些客户需要跟进', 'Who should I follow up with today?'):
                self.assertIn('Dispatch Test Client', await self.dispatch(command, user=8))
            audio = SimpleNamespace(download_to_drive=AsyncMock())
            with (patch.object(ExtBot, 'get_file', new=AsyncMock(return_value=audio)),
                  patch('bot.transcribe_voice_file', side_effect=['今天哪些客户需要跟进',
                                                                 'Who should I follow up with today?'])):
                for _ in range(2):
                    self.assertIn('Dispatch Test Client', await self.dispatch(None, user=8, voice=True))
            self.assertEqual(await self.dispatch('/tour', user=8, chat=80), '')

    async def test_daily_user_can_add_a_client_and_generate_and_cancel_a_draft(self):
        import bot
        with (patch.dict('os.environ', {'TELEGRAM_ALLOWED_USER_IDS': '8'}),
              patch.object(self.crm, 'add_client_from_text', return_value={'name': 'Synthetic Client'}) as add,
              patch('bot.generate_birthday_email', return_value={'subject': 'Draft subject', 'body': 'Draft body'})):
            self.assertIn('Client added', await self.dispatch('/add_client name=Synthetic Client', user=8))
            add.assert_called_once_with('name=Synthetic Client')
            self.assertIn('Draft subject',
                          await self.dispatch('/generate_birthday_email Dispatch Test Client', user=8))
            self.assertIn((8, 70), bot.pending_email_drafts)
            self.assertIn('No pending email draft', await self.dispatch('/cancel_email'))
            self.assertIn('Email draft canceled', await self.dispatch('/cancel_email', user=8))
            self.assertFalse(bot.pending_email_drafts)

    async def test_edited_email_confirmation_preserves_preview_for_new_command(self):
        import bot

        key = (7, 70)
        draft = {'subject': 'Synthetic subject', 'body': 'Synthetic body'}
        client = {'name': 'John Smith', 'email': 'john@example.com'}
        bot.store_pending_email_draft(key, client, draft)

        with (patch('bot.read_app_env', return_value='production'),
              patch('bot.send_email') as sender):
            self.assertIn('To: john@example.com', await self.dispatch('/send_last_email'))
            before = deepcopy(bot.pending_email_drafts[key])
            self.assertIn('send_preview', before)

            self.assertEqual(await self.dispatch('/confirm_send_email', edited=True), '')
            sender.assert_not_called()
            self.assertEqual(bot.pending_email_drafts[key], before)

            self.assertEqual(await self.dispatch('/confirm_send_email'), 'Email sent successfully.')
            sender.assert_called_once_with(client['email'], draft['subject'], draft['body'])
            self.assertNotIn(key, bot.pending_email_drafts)

    async def test_edited_crm_confirmations_preserve_pending_state_and_xml(self):
        import bot

        cases = (
            ('confirm_client_action', bot.confirm_client_action_command, 'pending_client_actions', 8,
             {'kind': 'update_client', 'client_name': 'Synthetic Client', 'fields_text': 'status=paused'},
             'Client updated from voice', ['paused']),
            ('confirm_delete_client', bot.confirm_delete_client_command, 'pending_deletions', 7,
             None,
             'Client deleted', []),
            ('confirm_import_clients', bot.confirm_import_clients_command, 'pending_client_imports', 7,
             {'status': 'ready_for_confirmation', 'preview': {'ready': [{'name': 'Synthetic Import'}]}},
             'Client import complete', ['active', 'new_lead']),
        )
        for command, callback, state_name, user, record, success, statuses in cases:
            with self.subTest(command=command):
                path = self.path.with_name(f'{command}.xml')
                crm = ClientManager(path)
                crm.add_client('Synthetic Client', status='active')
                before_xml = path.read_bytes()
                key = (user, 70)
                if state_name == 'pending_deletions':
                    identity = crm.resolve_client_identity('Synthetic Client')
                    record = bot.PendingDeletion('token', *key, identity.client_id, identity.fingerprint,
                                                 identity.display_name, 0, float('inf'), armed=True)
                pending = {key: record}
                before_pending = deepcopy(pending)
                text = f'/{command}' + (' token' if state_name == 'pending_deletions' else '')
                with (patch.object(bot, state_name, pending),
                      patch.object(bot, 'crm', crm),
                      patch.object(crm, '_save_tree', wraps=crm._save_tree) as save,
                      patch.dict('os.environ', {'TELEGRAM_ALLOWED_USER_IDS': '8',
                                                'TELEGRAM_ALLOWED_CHAT_IDS': '70,71'})):
                    self.assertEqual(await self.dispatch(text, user=user, edited=True), '')
                    # Bypass Telegram dispatch to verify the handler returns before state lookup.
                    with patch('bot.pending_key', side_effect=AssertionError('Pending lookup')) as lookup:
                        await callback(Update(999, edited_message=Message(
                            999, datetime(2026, 11, 14, tzinfo=timezone.utc), Chat(70, Chat.PRIVATE),
                            from_user=User(user, 'Synthetic User', False), text=text,
                        )), None)
                        lookup.assert_not_called()
                    self.assertEqual(await self.dispatch(text, user=9), '')
                    self.assertIn('No client deletion' if state_name == 'pending_deletions' else 'waiting for confirmation',
                                  await self.dispatch(text, user=user, chat=71))
                    self.assertEqual(pending, before_pending)
                    self.assertEqual(path.read_bytes(), before_xml)
                    save.assert_not_called()

                    self.assertIn(success, await self.dispatch(text, user=user))
                    self.assertEqual([client['status'] for client in crm.list_clients()], statuses)
                    self.assertEqual(pending, {})
                    after_xml = path.read_bytes()
                    self.assertNotEqual(before_xml, after_xml)
                    self.assertIn('No client deletion' if state_name == 'pending_deletions' else 'waiting for confirmation',
                                  await self.dispatch(text, user=user))
                    self.assertEqual(path.read_bytes(), after_xml)
                    save.assert_called_once()

    async def test_edited_cancellations_preserve_pending_state_and_xml(self):
        import bot

        cases = (
            ('cancel_client_action', 'pending_client_actions', 8,
             {'kind': 'update_client'}, 'Client update canceled', 'No client update'),
            ('cancel_delete_client', 'pending_deletions', 7,
             bot.PendingDeletion('token', 7, 70, 'synthetic-id', 'snapshot', 'Synthetic', 0, float('inf')), 'Client deletion canceled', 'No client deletion'),
            ('cancel_import_clients', 'pending_client_imports', 7,
             {'status': 'ready_for_confirmation'}, 'Client import canceled', 'no pending client import'),
            ('cancel_email', 'pending_email_drafts', 8,
             {'draft': {'subject': 'Synthetic'}, 'send_preview': ('synthetic preview', 400)},
             'Email draft canceled', 'No pending email draft'),
            ('cancel_tour', 'pending_tours', 8, None, 'Tour finished', 'No guided tour'),
        )
        for command, state_name, user, record, success, absent in cases:
            with self.subTest(command=command):
                key = (user, 70)
                pending = {key} if state_name == 'pending_tours' else {key: record}
                before = deepcopy(pending)
                text = f'/{command}' + (' token' if state_name == 'pending_deletions' else '')
                with (patch.object(bot, state_name, pending),
                      patch.dict('os.environ', {'TELEGRAM_ALLOWED_USER_IDS': '8',
                                                'TELEGRAM_ALLOWED_CHAT_IDS': '70,71'})):
                    self.assertEqual(await self.dispatch(text, user=user, edited=True), '')
                    edited = Update(999, edited_message=Message(
                        999, datetime(2026, 11, 14, tzinfo=timezone.utc), Chat(70, Chat.PRIVATE),
                        from_user=User(user, 'Synthetic User', False), text=text,
                    ))
                    callback = getattr(bot, f'{command}_command')
                    with patch('bot.pending_key', side_effect=AssertionError('Pending lookup')) as lookup:
                        await callback(edited, None)
                        lookup.assert_not_called()
                    self.assertEqual(await self.dispatch(text, user=9), '')
                    self.assertIn(absent, await self.dispatch(text, user=user, chat=71))
                    self.assertEqual(pending, before)
                    self.assertEqual(self.path.read_bytes(), self.before)

                    self.assertIn(success, await self.dispatch(text, user=user))
                    self.assertFalse(pending)
                    self.assertIn(absent, await self.dispatch(text, user=user))
                    self.assertFalse(pending)
                    self.assertEqual(self.path.read_bytes(), self.before)

    async def test_edited_commands_cannot_start_or_replace_business_actions(self):
        import bot

        cases = (
            ('/import_clients', 7, 'Please upload'),
            ('/tour', 8, 'five things'),
            ('/add_client name=Synthetic Client', 8, 'Client added'),
            ('/delete_client John Smith', 7, '/confirm_delete_client'),
            ('/generate_birthday_email John Smith', 8, 'New subject'),
            ('/send_last_email', 7, 'To: john@example.com'),
            ('/diagnose_voice_draft', 7, 'Synthetic voice diagnostic armed'),
        )
        for text, user, success in cases:
            with self.subTest(text=text):
                key = (user, 70)
                imports = {key: {'status': 'ready_for_confirmation', 'preview': {'ready': []}}}
                actions = {key: {'kind': 'update_client', 'client_name': 'John Smith'}}
                drafts = {key: {'client_name': 'John Smith', 'draft': {'subject': 'Old', 'body': 'Old body'},
                                'send_preview': (('john@example.com', 'Old', 'Old body'), 400)}}
                tours = set()
                state = (imports, actions, drafts, tours)
                before = deepcopy(state)
                command = text.split()[0][1:]
                callback = getattr(bot, f'{command}_command')
                edited = Update(999, edited_message=Message(
                    999, datetime(2026, 11, 14, tzinfo=timezone.utc), Chat(70, Chat.PRIVATE),
                    from_user=User(user, 'Synthetic User', False), text=text,
                ))
                with (patch.object(bot, 'pending_client_imports', imports),
                      patch.object(bot, 'pending_client_actions', actions),
                      patch.object(bot, 'pending_email_drafts', drafts),
                      patch.object(bot, 'pending_tours', tours),
                      patch.object(self.crm, 'add_client_from_text',
                                   return_value={'name': 'Synthetic Client'}) as add,
                      patch.object(self.crm, 'get_client', wraps=self.crm.get_client) as get,
                      patch.object(self.crm, 'list_clients', wraps=self.crm.list_clients) as clients,
                      patch.object(self.probe, 'arm', wraps=self.probe.arm) as arm,
                      patch.object(bot, 'generate_birthday_email',
                                   return_value={'subject': 'New subject', 'body': 'New body'}) as generate,
                      patch.dict('os.environ', {'TELEGRAM_ALLOWED_USER_IDS': '8',
                                                'CRM_DRAFT_DIAGNOSTICS_ENABLED': 'true',
                                                'CRM_DRAFT_DIAGNOSTICS_DEVELOPER_ID': '7'})):
                    self.assertEqual(await self.dispatch(text, user=user, edited=True), '')
                    with patch('bot.pending_key', side_effect=AssertionError('Pending lookup')) as lookup:
                        await callback(edited, None)
                        lookup.assert_not_called()
                    self.assertEqual(await self.dispatch(text, user=9), '')
                    self.assertEqual(await self.dispatch(text, user=user, chat=71), '')
                    self.assertEqual(state, before)
                    self.assertEqual(self.path.read_bytes(), self.before)
                    for operation in (add, get, clients, arm, generate):
                        operation.assert_not_called()

                    self.assertIn(success, await self.dispatch(text, user=user))
                    if command == 'import_clients':
                        self.assertEqual(imports[key], {'status': 'awaiting_upload'})

    async def test_mutating_commands_are_registered_for_new_messages(self):
        read_only = {'start', 'help', 'list_clients', 'get_client', 'daily_brief', 'client_import_template'}
        for handler in self.app.handlers[0]:
            if isinstance(handler, CommandHandler) and handler.commands - read_only:
                with self.subTest(commands=handler.commands):
                    self.assertIs(handler.filters, filters.UpdateType.MESSAGE)

    async def test_natural_cancellation_still_requires_new_text(self):
        self.assertIn('Update preview',
                      await self.dispatch('set client Dispatch Test Client status paused'))
        before = deepcopy(self.handler.pending)
        self.assertEqual(await self.dispatch('cancel', edited=True), '')
        self.assertEqual(self.handler.pending, before)
        self.assertIn('Canceled', await self.dispatch('取消'))
        self.assertFalse(self.handler.pending)

    async def test_natural_confirmation_still_requires_new_text(self):
        path = self.path.with_name('natural-confirmation.xml')
        crm = ClientManager(path)
        crm.add_client('Synthetic Client', status='active')
        before_xml = path.read_bytes()
        with (patch('bot.crm', crm),
              patch.object(crm, '_save_tree', wraps=crm._save_tree) as save):
            self.assertIn('Update preview', await self.dispatch('set client Synthetic Client status paused'))
            before_pending = deepcopy(self.handler.pending)
            self.assertEqual(await self.dispatch('confirm', edited=True), '')
            self.assertEqual(self.handler.pending, before_pending)
            self.assertEqual(path.read_bytes(), before_xml)
            save.assert_not_called()
            self.assertIn('Update saved', await self.dispatch('confirm'))
            self.assertEqual(crm.get_client('Synthetic Client')['status'], 'paused')
            save.assert_called_once()

    async def test_daily_user_cannot_reach_privileged_routes(self):
        with patch.dict('os.environ', {'TELEGRAM_ALLOWED_USER_IDS': '8'}):
            for command in ('/diagnose_voice_draft', '/client_import_template', '/import_clients',
                            '/confirm_import_clients', '/cancel_import_clients',
                            '/send_last_email', '/confirm_send_email',
                            'AI: show memory'):
                with self.subTest(command=command):
                    self.assertEqual(await self.dispatch(command, user=8), '')
            audio = SimpleNamespace(download_to_drive=AsyncMock())
            with (patch.object(ExtBot, 'get_file', new=AsyncMock(return_value=audio)),
                  patch('bot.transcribe_voice_file', return_value='remove Dispatch Test Client'),
                  patch('bot.extract_voice_intent_with_openai', return_value={'intent': 'unknown'}),
                  patch('bot.prepare_delete_client', new_callable=AsyncMock) as prepare):
                self.assertEqual(await self.dispatch(None, user=8, voice=True),
                                 '您没有删除客户的权限。 / You don\'t have permission to delete clients.')
                prepare.assert_not_awaited()

    async def test_client_deletion_denial_only_replies_to_authorized_crm_users(self):
        import bot

        commands = ('/delete_client John Smith', '/confirm_delete_client', '/cancel_delete_client')
        denial = '您没有删除客户的权限。 / You don\'t have permission to delete clients.'
        with (patch.dict('os.environ', {'TELEGRAM_ALLOWED_USER_IDS': '8'}),
              patch('bot.pending_client_actions') as pending,
              patch.object(self.crm, 'resolve_client_identity') as resolve,
              patch.object(self.crm, 'delete_client_if_unchanged') as delete):
            for command in commands:
                with self.subTest(command=command):
                    self.assertEqual(await self.dispatch(command, user=8), denial)
                    self.reply.assert_awaited_once_with(denial)
                    for identity in ({'user': 9}, {'user': 8, 'chat': 71}, {'user': None},
                                     {'user': 8, 'is_bot': True}, {'user': 8, 'edited': True}):
                        self.assertEqual(await self.dispatch(command, **identity), '')
            self.assertEqual(pending.mock_calls, [])
            resolve.assert_not_called()
            delete.assert_not_called()

    async def test_chinese_voice_deletion_preview_and_denial(self):
        import bot

        denial = '您没有删除客户的权限。 / You don\'t have permission to delete clients.'
        phrases = ('请去掉客户 John Smith', '请去掉 John Smith 这个客户', '请移除客户 John Smith')
        audio = SimpleNamespace(download_to_drive=AsyncMock())
        with (patch.dict('os.environ', {'TELEGRAM_ALLOWED_USER_IDS': '8'}),
              patch('bot.pending_deletions', {}) as pending,
              patch.object(ExtBot, 'get_file', new=AsyncMock(return_value=audio)) as download,
              patch('bot.transcribe_voice_file') as transcribe,
              patch('bot.extract_voice_intent_with_openai', return_value={'intent': 'unknown'}) as extract,
              patch('bot.extract_voice_client_update_with_openai', return_value=None),
              patch.object(self.crm, 'resolve_client_identity', wraps=self.crm.resolve_client_identity) as resolve,
              patch.object(self.crm, 'delete_client_if_unchanged') as delete):
            for phrase in phrases:
                with self.subTest(phrase=phrase):
                    transcribe.return_value = phrase
                    self.assertEqual(await self.dispatch(None, user=8, voice=True), denial)
                    self.reply.assert_awaited_once_with(denial)
                    self.assertEqual(pending, {})
                    resolve.assert_not_called()
                    delete.assert_not_called()

            extract.return_value = {'intent': 'delete_client', 'client_name': 'John Smith',
                                    'capability': 'client.delete'}
            self.assertEqual(await self.dispatch(None, user=8, voice=True), denial)
            extract.return_value = {'intent': 'unknown'}
            for phrase in ('请去掉客户备注', '请移除 John Smith', '请移除客户 John Smith and John Lee'):
                transcribe.return_value = phrase
                self.assertEqual(await self.dispatch(None, voice=True), bot.VOICE_GUIDANCE)
                self.assertEqual(pending, {})
            download.reset_mock()
            for identity in ({'user': 9}, {'user': 8, 'chat': 71}, {'user': None}, {'user': 8, 'is_bot': True}):
                self.assertEqual(await self.dispatch(None, voice=True, **identity), '')
            download.assert_not_awaited()
            resolve.assert_not_called()
            delete.assert_not_called()

            transcribe.return_value = phrases[0]
            self.assertIn('/confirm_delete_client', await self.dispatch(None, voice=True))
            self.assertEqual(pending[(7, 70)].display_name, 'John Smith')

    async def test_delegated_deletion_is_scoped_revocable_and_preserves_owner_only_routes(self):
        import bot

        path = self.path.with_name('delegated-deletion.xml')
        crm = ClientManager(path)
        crm.add_client('Synthetic Client')
        before = path.read_bytes()
        denial = "您没有删除客户的权限。 / You don't have permission to delete clients."
        with (patch('bot.crm', crm), patch('bot.pending_deletions', {}) as pending,
              patch.dict('os.environ', {'TELEGRAM_ALLOWED_USER_IDS': '8',
                                        'TELEGRAM_CLIENT_DELETE_USER_IDS': '8',
                                        'TELEGRAM_ALLOWED_CHAT_IDS': '70,71'}),
              patch.object(ExtBot, 'get_file', new=AsyncMock(return_value=SimpleNamespace(
                  download_to_drive=AsyncMock()))),
              patch('bot.transcribe_voice_file', return_value='请去掉客户 Synthetic Client'),
              patch('bot.extract_voice_intent_with_openai',
                    return_value={'intent': 'unknown', 'capability': 'client.delete'})):
            for command in ('/diagnose_voice_draft', '/client_import_template', '/import_clients',
                            '/confirm_import_clients', '/cancel_import_clients',
                            '/send_last_email', '/confirm_send_email', 'AI: show memory'):
                self.assertEqual(await self.dispatch(command, user=8), '')
            for request in ('分析房子 Synthetic Property', '分析 town Synthetic Town, NJ'):
                self.assertEqual(await self.dispatch(request, user=8), f'我收到了：{request}')

            self.assertIn('/confirm_delete_client', await self.dispatch(None, user=8, voice=True))
            token = pending[(8, 70)].request_id
            confirm = f'/confirm_delete_client {token}'
            cancel = f'/cancel_delete_client {token}'
            self.assertIn('No client deletion', await self.dispatch(confirm, user=7))
            self.assertIn('No client deletion', await self.dispatch(confirm, user=8, chat=71))
            for command in ('/delete_client Synthetic Client', confirm, cancel):
                self.assertEqual(await self.dispatch(command, user=8, edited=True), '')
            with (patch.dict('os.environ', {'TELEGRAM_CLIENT_DELETE_USER_IDS': ''}),
                  patch.object(crm, 'resolve_client_identity') as resolve,
                  patch.object(crm, 'delete_client_if_unchanged') as delete):
                for command in (confirm, cancel):
                    self.assertEqual(await self.dispatch(command, user=8), denial)
                resolve.assert_not_called()
                delete.assert_not_called()
            self.assertFalse(pending)
            self.assertIn('No client deletion', await self.dispatch(confirm, user=8))
            await self.dispatch('/delete_client Synthetic Client', user=8)
            cancel = f'/cancel_delete_client {pending[(8, 70)].request_id}'
            self.assertEqual(path.read_bytes(), before)

            self.assertIn('Client deletion canceled', await self.dispatch(cancel, user=8))
            self.assertEqual(path.read_bytes(), before)
            self.assertIn('/confirm_delete_client',
                          await self.dispatch('/delete_client Synthetic Client', user=8))
            confirm = f'/confirm_delete_client {pending[(8, 70)].request_id}'
            self.assertIn('Client deleted', await self.dispatch(confirm, user=8))
            self.assertEqual(crm.list_clients(), [])
            self.assertIn('No client deletion', await self.dispatch(confirm, user=8))

    async def test_deletion_tokens_expire_and_never_consume_newer_requests(self):
        import bot

        now = 100
        with patch('bot.monotonic', side_effect=lambda: now):
            await self.dispatch('/delete_client John Smith')
            old = bot.pending_deletions[(7, 70)]
            await self.dispatch('/delete_client John Lee')
            current = bot.pending_deletions[(7, 70)]
            for text in ('/confirm_delete_client', '/cancel_delete_client', '确认',
                         f'/confirm_delete_client {old.request_id}', f'/cancel_delete_client {old.request_id}'):
                await self.dispatch(text)
                self.assertIs(bot.pending_deletions[(7, 70)], current)
            now = current.expires_at
            self.assertIn('No client deletion',
                          await self.dispatch(f'/confirm_delete_client {current.request_id}'))
            self.assertFalse(bot.pending_deletions)

    async def test_deletion_preparation_rejects_prefix_and_unusable_ids(self):
        import bot
        import xml.etree.ElementTree as ET

        path = self.path.with_name('deletion-invalid-identity.xml')
        crm = ClientManager(path)
        crm.add_client('Synthetic Client')
        original = path.read_bytes()
        with (patch('bot.crm', crm), patch.object(crm, 'delete_client_if_unchanged') as delete,
              patch.object(crm, 'delete_client') as legacy):
            await self.dispatch('/delete_client Synthetic Client')
            self.assertIn('No exact client match', await self.dispatch('/delete_client Synthetic'))
            self.assertFalse(bot.pending_deletions)
            for scenario in ('missing', 'malformed', 'duplicate'):
                with self.subTest(scenario=scenario):
                    root = ET.fromstring(original)
                    client = root.find('clients/client')
                    if scenario == 'missing':
                        del client.attrib['id']
                    elif scenario == 'malformed':
                        client.set('id', 'invalid')
                    else:
                        duplicate = deepcopy(client)
                        duplicate.find('name').text = 'Synthetic Duplicate'
                        root.find('clients').append(duplicate)
                    invalid = ET.tostring(root)
                    path.write_bytes(invalid)
                    self.assertIn('Cannot identify a unique client',
                                  await self.dispatch('/delete_client Synthetic Client'))
                    self.assertFalse(bot.pending_deletions)
                    self.assertEqual(path.read_bytes(), invalid)
            delete.assert_not_called()
            legacy.assert_not_called()

    async def test_deletion_state_is_process_local_and_leaves_other_workflows_intact(self):
        import bot

        path = self.path.with_name('isolated-deletion.xml')
        crm = ClientManager(path)
        crm.add_client('Synthetic Client')
        key = (7, 70)
        actions = {key: {'kind': 'update_client', 'fields_text': 'status=paused'}}
        imports = {key: {'status': 'awaiting_upload'}}
        drafts = {key: {'draft': {'subject': 'Synthetic draft'}}}
        tours = {key}
        self.handler.pending[key] = {'stage': 'confirm', 'expires': 400}
        workflows = (actions, imports, drafts, tours, self.handler.pending)
        before = deepcopy(workflows)
        with (patch('bot.crm', crm), patch('bot.pending_client_actions', actions),
              patch('bot.pending_client_imports', imports), patch('bot.pending_email_drafts', drafts),
              patch('bot.pending_tours', tours),
              patch.object(crm, 'delete_client', side_effect=AssertionError('Legacy deletion')) as legacy):
            await self.dispatch('/delete_client Synthetic Client')
            token = bot.pending_deletions[key].request_id
            env = {name: os.environ[name] for name in ('PATH', 'HOME', 'TMPDIR') if name in os.environ}
            env['APP_ENV'] = 'testing'
            result = subprocess.run([sys.executable, '-B', '-c', """
from run_safe_tests import install_safety_guard
install_safety_guard()
import bot
assert not bot.pending_deletions
"""], env=env, capture_output=True, text=True, timeout=8)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('Client deletion canceled', await self.dispatch(f'/cancel_delete_client {token}'))
            self.assertEqual(workflows, before)
            await self.dispatch('/delete_client Synthetic Client')
            token = bot.pending_deletions[key].request_id
            self.assertIn('Client deleted', await self.dispatch(f'/confirm_delete_client {token}'))
            self.assertEqual(workflows, before)
            self.assertFalse(bot.pending_deletions)
            legacy.assert_not_called()

    async def test_deletion_rechecks_deadline_and_grant_after_entering_storage_lock(self):
        import bot
        import client_manager
        from contextlib import contextmanager

        path = self.path.with_name('deletion-lock.xml')
        crm = ClientManager(path)
        crm.add_client('Synthetic Client')
        original = path.read_bytes()
        transaction = client_manager.memory_write_transaction
        for outcome in ('expiry', 'revocation', 'timeout'):
            with (self.subTest(outcome=outcome), patch('bot.crm', crm),
                  patch.dict('os.environ', {'TELEGRAM_ALLOWED_USER_IDS': '8',
                                            'TELEGRAM_CLIENT_DELETE_USER_IDS': '8'}),
                  patch('bot.monotonic', return_value=100) as clock):
                await self.dispatch('/delete_client Synthetic Client', user=8)
                request = bot.pending_deletions[(8, 70)]
                command = f'/confirm_delete_client {request.request_id}'

                @contextmanager
                def delayed_transaction(path):
                    if outcome == 'timeout':
                        raise TimeoutError('Synthetic lock timeout')
                    with transaction(path):
                        if outcome == 'expiry':
                            clock.return_value = request.expires_at
                        else:
                            os.environ['TELEGRAM_CLIENT_DELETE_USER_IDS'] = ''
                        yield

                with patch.object(client_manager, 'memory_write_transaction', delayed_transaction):
                    reply = await self.dispatch(command, user=8)
                self.assertIn('Verify the client list' if outcome == 'timeout' else 'Request invalid', reply)
                self.assertEqual(path.read_bytes(), original)
                self.assertFalse(bot.pending_deletions)
                self.assertIn('No client deletion', await self.dispatch(command, user=7))

    async def test_deletion_rejects_modified_renamed_and_recreated_records(self):
        import bot

        for scenario in ('modified', 'renamed', 'recreated', 'missing', 'duplicate'):
            with self.subTest(scenario=scenario):
                path = self.path.with_name(f'deletion-{scenario}.xml')
                crm = ClientManager(path)
                crm.add_client('Synthetic Client')
                with patch('bot.crm', crm):
                    await self.dispatch('/delete_client Synthetic Client')
                    request = bot.pending_deletions[(7, 70)]
                    if scenario == 'modified':
                        crm.update_client('Synthetic Client', notes='Changed')
                    elif scenario == 'renamed':
                        crm.update_client('Synthetic Client', client_name='Renamed Client')
                    elif scenario == 'duplicate':
                        import xml.etree.ElementTree as ET
                        tree = ET.parse(path)
                        tree.find('clients').append(deepcopy(tree.find('clients/client')))
                        path.write_bytes(ET.tostring(tree.getroot()))
                    else:
                        crm.delete_client('Synthetic Client')
                        if scenario == 'recreated':
                            crm.add_client('Synthetic Client')
                    before = path.read_bytes()
                    command = f'/confirm_delete_client {request.request_id}'
                    self.assertIn('Request invalid', await self.dispatch(command))
                    self.assertEqual(path.read_bytes(), before)
                    self.assertIn('No client deletion', await self.dispatch(command))

    async def test_deletion_storage_or_acknowledgement_failure_cannot_replay(self):
        import bot

        for failure in ('write', 'acknowledgement'):
            with self.subTest(failure=failure):
                path = self.path.with_name(f'deletion-{failure}.xml')
                crm = ClientManager(path)
                crm.add_client('Synthetic Client')
                before = path.read_bytes()
                with patch('bot.crm', crm):
                    await self.dispatch('/delete_client Synthetic Client')
                    request = bot.pending_deletions[(7, 70)]
                    command = f'/confirm_delete_client {request.request_id}'
                    if failure == 'write':
                        with patch.object(crm, '_save_tree', side_effect=OSError('Synthetic write failure')):
                            self.assertIn('Verify the client list', await self.dispatch(command))
                        self.assertEqual(path.read_bytes(), before)
                    else:
                        self.reply.side_effect = [RuntimeError('Synthetic reply failure'), None]
                        try:
                            self.assertIn('Verify the current client list', await self.dispatch(command))
                        finally:
                            self.reply.side_effect = None
                        self.assertIsNone(crm.get_client('Synthetic Client'))
                    self.assertFalse(bot.pending_deletions)
                    self.assertIn('No client deletion', await self.dispatch(command))

    async def test_production_delegation_requires_startup_grant_and_private_chat(self):
        import bot

        path = self.path.with_name('synthetic-production-delegation.xml')
        manager = ClientManager(path)
        manager.add_client('Synthetic Delegate Target')
        before = path.read_bytes()
        field = 'TELEGRAM_CLIENT_DELETE_USER_IDS'
        with (patch.dict('os.environ', {'APP_ENV': 'production', 'CRM_MEMORY_PATH': str(path),
                                        'TELEGRAM_BOT_TOKEN': '123456:synthetic-token',
                                        'TELEGRAM_ALLOWED_USER_IDS': '8,9',
                                        'TELEGRAM_ALLOWED_CHAT_IDS': '70,-100', field: '8'}),
              patch('authorization._startup_authorization', None),
              patch('bot.crm'), patch('bot.TOKEN')):
            self.initialize_runtime()
            denial = "您没有删除客户的权限。 / You don't have permission to delete clients."
            with patch.dict('os.environ', {field: '8,9'}):
                self.assertEqual(await self.dispatch('/delete_client Synthetic Delegate Target', user=9),
                                 denial)
            self.assertEqual(await self.dispatch('/delete_client Synthetic Delegate Target', user=8,
                                                 chat=-100, chat_type=Chat.GROUP), bot.DELETE_PRIVATE_CHAT)
            self.assertIn('/confirm_delete_client',
                          await self.dispatch('/delete_client Synthetic Delegate Target',
                                              chat=-100, chat_type=Chat.GROUP))
            for command in ('/client_import_template', '/import_clients', '/send_last_email',
                            '/confirm_send_email', '/diagnose_voice_draft'):
                self.assertEqual(await self.dispatch(command, user=8), '')
            self.assertIn('/confirm_delete_client',
                          await self.dispatch('/delete_client Synthetic Delegate Target', user=8))
            token = bot.pending_deletions[(8, 70)].request_id
            command = f'/confirm_delete_client {token}'
            self.assertEqual(await self.dispatch(command, user=8, edited=True), '')
            with patch.dict('os.environ', {field: ''}):
                self.assertEqual(await self.dispatch(command, user=8), denial)
            self.assertIn('No client deletion', await self.dispatch(command, user=8))
            self.assertEqual(path.read_bytes(), before)
            with (patch.object(ExtBot, 'get_file', new=AsyncMock(return_value=SimpleNamespace(
                      download_to_drive=AsyncMock()))),
                  patch('bot.transcribe_voice_file', return_value='remove Synthetic Delegate Target'),
                  patch('bot.extract_voice_intent_with_openai',
                        return_value={'intent': 'delete_client', 'client_name': 'Synthetic Delegate Target'})):
                self.assertIn('/confirm_delete_client', await self.dispatch(None, user=8, voice=True))
            token = bot.pending_deletions[(8, 70)].request_id
            self.assertIn('Client deleted', await self.dispatch(f'/confirm_delete_client {token}', user=8))
            self.assertIsNone(bot.crm.get_client('Synthetic Delegate Target'))

    async def test_production_group_deletion_feedback_preserves_private_request(self):
        import bot

        env = {'APP_ENV': 'production', 'TELEGRAM_ALLOWED_USER_IDS': '8',
               'TELEGRAM_CLIENT_DELETE_USER_IDS': '8', 'TELEGRAM_ALLOWED_CHAT_IDS': '70,-100,-101'}
        with (patch.dict('os.environ', env),
              patch('authorization._startup_authorization', ('production', frozenset({8})))):
            await self.dispatch('/delete_client John Smith', user=8)
            request = bot.pending_deletions[(8, 70)]
            with (patch.object(self.crm, 'resolve_client_identity') as resolve,
                  patch.object(self.crm, 'delete_client_if_unchanged') as delete,
                  patch.object(ExtBot, 'get_file', new=AsyncMock(return_value=SimpleNamespace(
                      download_to_drive=AsyncMock()))),
                  patch('bot.transcribe_voice_file', return_value='remove John Smith'),
                  patch('bot.extract_voice_intent_with_openai',
                        return_value={'intent': 'delete_client', 'client_name': 'John Smith'})):
                for chat, chat_type in ((-100, Chat.GROUP), (-101, Chat.SUPERGROUP)):
                    for text in ('/delete_client John Smith', f'/confirm_delete_client {request.request_id}',
                                 f'/cancel_delete_client {request.request_id}'):
                        reply = await self.dispatch(text, user=8, chat=chat, chat_type=chat_type)
                        self.assertEqual(reply, "请在与机器人的私聊中删除客户。 / Use the bot's private chat to delete clients.")
                        self.assertIs(bot.pending_deletions[(8, 70)], request)
                    self.assertEqual(await self.dispatch(None, user=8, chat=chat, chat_type=chat_type, voice=True),
                                     bot.DELETE_PRIVATE_CHAT)
                    self.assertIs(bot.pending_deletions[(8, 70)], request)
                resolve.assert_not_called()
                delete.assert_not_called()
            self.assertIn('Client deletion canceled',
                          await self.dispatch(f'/cancel_delete_client {request.request_id}', user=8))

    async def test_production_voice_preview_revocation_and_help_visibility(self):
        import bot

        field = 'TELEGRAM_CLIENT_DELETE_USER_IDS'
        env = {'APP_ENV': 'production', 'TELEGRAM_ALLOWED_USER_IDS': '8',
               field: '8', 'TELEGRAM_ALLOWED_CHAT_IDS': '70,-100'}
        entered = asyncio.Event()
        finish = asyncio.Event()

        async def deliver(text, **kwargs):
            entered.set()
            await finish.wait()

        with (patch.dict('os.environ', env),
              patch('authorization._startup_authorization', ('production', frozenset({8})))):
            for chat, chat_type, visible in ((70, Chat.PRIVATE, True), (-100, Chat.GROUP, False),
                                             (70, None, False), (70, 'invalid', False)):
                with self.subTest(chat_type=chat_type):
                    self.assertEqual('/delete_client' in await self.dispatch(
                        '/help', user=8, chat=chat, chat_type=chat_type), visible)
                    await self.dispatch('/tour', user=8, chat=chat, chat_type=chat_type)
                    self.assertEqual('/delete_client' in await self.dispatch(
                        '2', user=8, chat=chat, chat_type=chat_type), visible)
                    await self.dispatch('/cancel_tour', user=8, chat=chat, chat_type=chat_type)
                    if chat_type in (None, 'invalid'):
                        with patch.object(self.crm, 'resolve_client_identity') as lookup:
                            self.assertEqual(await self.dispatch('/delete_client John Smith', user=8,
                                                                 chat_type=chat_type), bot.DELETE_CLIENT_DENIAL)
                            lookup.assert_not_called()
            with (patch.object(ExtBot, 'get_file', new=AsyncMock(return_value=SimpleNamespace(
                      download_to_drive=AsyncMock()))),
                  patch('bot.transcribe_voice_file', return_value='remove John Smith'),
                  patch('bot.extract_voice_intent_with_openai',
                        return_value={'intent': 'delete_client', 'client_name': 'John Smith'})):
                self.reply.side_effect = deliver
                task = asyncio.create_task(self.dispatch(None, user=8, voice=True))
                try:
                    await asyncio.wait_for(entered.wait(), 2)
                    request = bot.pending_deletions[(8, 70)]
                    self.assertFalse(request.armed)
                    self.assertEqual(request.display_name, 'John Smith')
                    self.reply.side_effect = None
                    with patch.dict('os.environ', {field: ''}):
                        self.assertNotIn('/delete_client', await self.dispatch('/help', user=8))
                        await self.dispatch('/tour', user=8)
                        self.assertNotIn('/delete_client', await self.dispatch('2', user=8))
                    self.assertNotIn((8, 70), bot.pending_deletions)
                finally:
                    finish.set()
                    await asyncio.wait_for(task, 2)
                self.assertNotIn((8, 70), bot.pending_deletions)
                self.assertIn('No client deletion', await self.dispatch(
                    f'/confirm_delete_client {request.request_id}', user=8))
                self.assertIn('/confirm_delete_client', await self.dispatch(None, user=8, voice=True))
                self.assertTrue(bot.pending_deletions[(8, 70)].armed)

    async def test_production_rechecks_revocation_inside_storage_transaction(self):
        import bot
        import client_manager

        field = 'TELEGRAM_CLIENT_DELETE_USER_IDS'
        transaction = client_manager.memory_write_transaction
        with (patch.dict('os.environ', {'APP_ENV': 'production', 'CRM_MEMORY_PATH': str(self.path),
                                        'TELEGRAM_ALLOWED_USER_IDS': '8', field: '8'}),
              patch('authorization._startup_authorization', ('production', frozenset({8})))):
            await self.dispatch('/delete_client John Smith', user=8)
            token = bot.pending_deletions[(8, 70)].request_id
            command = f'/confirm_delete_client {token}'
            crm = ClientManager()
            entered = []

            @contextmanager
            def revoke_under_lock(path):
                with transaction(path):
                    entered.append(path)
                    with patch.dict('os.environ', {field: ''}):
                        yield

            with (patch('bot.crm', crm), patch.object(client_manager, 'memory_write_transaction', revoke_under_lock),
                  patch.object(crm, '_save_tree') as save):
                self.assertIn('Request invalid', await self.dispatch(command, user=8))
                save.assert_not_called()
            self.assertEqual(entered, [self.path.resolve()])
            self.assertNotIn((8, 70), bot.pending_deletions)
            self.assertIn('No client deletion', await self.dispatch(command, user=8))

    async def test_production_import_commands_and_document_upload_remain_owner_only(self):
        field = 'TELEGRAM_CLIENT_DELETE_USER_IDS'
        document = Document(file_id='synthetic-file', file_unique_id='synthetic-unique', file_name='clients.xlsx')
        workbook = SimpleNamespace(download_to_drive=AsyncMock())
        with (patch.dict('os.environ', {'APP_ENV': 'production', 'TELEGRAM_ALLOWED_USER_IDS': '8', field: '8'}),
              patch('authorization._startup_authorization', ('production', frozenset({8}))),
              patch('bot.pending_client_imports', {}) as pending,
              patch.object(ExtBot, 'get_file', new=AsyncMock(return_value=workbook)) as download,
              patch('bot.parse_client_workbook', return_value=[]) as parse,
              patch.object(self.crm, 'add_clients_batch') as persist):
            await self.dispatch('/import_clients')
            for command in ('/client_import_template', '/import_clients',
                            '/confirm_import_clients', '/cancel_import_clients'):
                self.assertEqual(await self.dispatch(command, user=8), '')
            self.assertEqual(await self.dispatch(None, user=8, document=document), '')
            self.assertEqual(pending, {(7, 70): {'status': 'awaiting_upload'}})
            download.assert_not_awaited()
            parse.assert_not_called()
            self.assertIn('Client import preview', await self.dispatch(None, document=document))
            download.assert_awaited_once()
            parse.assert_called_once()
            self.assertIn('No clients were added', await self.dispatch('/cancel_import_clients'))
            persist.assert_not_called()

    async def test_production_restart_loads_grant_and_legacy_record_is_unmodified(self):
        import bot

        path = self.path.with_name('synthetic-production-restart.xml')
        crm = ClientManager(path)
        crm.add_client('Synthetic Current')
        crm.add_client('Synthetic Legacy')
        path.write_bytes(path.read_bytes().replace(
            f' id="{crm.resolve_client_identity("Synthetic Legacy").client_id}"'.encode(), b'', 1))
        original = path.read_bytes()
        field = 'TELEGRAM_CLIENT_DELETE_USER_IDS'
        env = {'APP_ENV': 'production', 'CRM_MEMORY_PATH': str(path), 'TELEGRAM_ALLOWED_USER_IDS': '8',
               'TELEGRAM_BOT_TOKEN': '123456:synthetic-token', field: ''}
        with (patch.dict('os.environ', env), patch('bot.crm'), patch('bot.TOKEN')):
            with patch('authorization._startup_authorization', None):
                self.initialize_runtime()
                os.environ[field] = '8'
                with patch.object(bot.crm, 'resolve_client_identity') as lookup:
                    self.assertEqual(await self.dispatch('/delete_client Synthetic Current', user=8),
                                     bot.DELETE_CLIENT_DENIAL)
                    lookup.assert_not_called()
            # Reset the process-local policy and exercise the real startup loader again.
            with patch('authorization._startup_authorization', None):
                self.initialize_runtime()
                with patch.object(bot.crm, 'delete_client_if_unchanged') as delete:
                    self.assertIn('Cannot identify a unique client',
                                  await self.dispatch('/delete_client Synthetic Legacy', user=8))
                    self.assertFalse(bot.pending_deletions)
                    self.assertIn('/confirm_delete_client',
                                  await self.dispatch('/delete_client Synthetic Current', user=8))
                    delete.assert_not_called()
            self.assertEqual(path.read_bytes(), original)

    async def test_observed_deletion_revocation_invalidates_only_affected_user_across_chats(self):
        import bot

        field = 'TELEGRAM_CLIENT_DELETE_USER_IDS'
        env = {'APP_ENV': 'production', 'TELEGRAM_ALLOWED_USER_IDS': '8,9',
               field: '8,9', 'TELEGRAM_ALLOWED_CHAT_IDS': '70,71,-100'}
        with (patch.dict('os.environ', env),
              patch('authorization._startup_authorization', ('production', frozenset({8, 9})))):
            await self.dispatch('/delete_client John Smith', user=9)
            unrelated = bot.pending_deletions[(9, 70)]
            for change in ({field: '9'}, {field: '8,invalid'},
                           {'TELEGRAM_ALLOWED_USER_IDS': '9', field: '9'}):
                with self.subTest(change=change):
                    for chat in (70, 71):
                        await self.dispatch('/delete_client John Smith', user=8, chat=chat)
                    requests = [bot.pending_deletions[(8, chat)] for chat in (70, 71)]
                    cancel = f'/cancel_delete_client {requests[0].request_id}'
                    with patch.dict('os.environ', change):
                        self.assertEqual(await self.dispatch(cancel, user=8, chat=-101, chat_type=Chat.GROUP), '')
                        self.assertEqual(await self.dispatch(cancel, user=8, chat=-100,
                                                             chat_type=Chat.GROUP, edited=True), '')
                        self.assertEqual(await self.dispatch(cancel, user=10, chat=-100, chat_type=Chat.GROUP), '')
                        self.assertEqual([bot.pending_deletions[(8, chat)] for chat in (70, 71)], requests)
                        expected = '' if 'TELEGRAM_ALLOWED_USER_IDS' in change else bot.DELETE_CLIENT_DENIAL
                        self.assertEqual(await self.dispatch(cancel, user=8, chat=-100, chat_type=Chat.GROUP),
                                         expected)
                    self.assertEqual(bot.pending_deletions, {(9, 70): unrelated})
                    for request in requests:
                        reply = await self.dispatch(f'/confirm_delete_client {request.request_id}',
                                                    user=8, chat=request.chat_id)
                        self.assertIn('No client deletion', reply)

    async def test_direct_deletion_handlers_reject_grants_added_after_production_startup(self):
        import bot

        message = Message(1, datetime(2026, 11, 14, tzinfo=timezone.utc), Chat(70, Chat.PRIVATE),
                          from_user=User(8, 'Synthetic User', False))
        update = Update(1, message=message)
        denial = "您没有删除客户的权限。 / You don't have permission to delete clients."
        with (patch.dict('os.environ', {'APP_ENV': 'testing', 'TELEGRAM_ALLOWED_USER_IDS': '8',
                                        'TELEGRAM_CLIENT_DELETE_USER_IDS': '8'}),
              patch('authorization._startup_authorization', ('production', frozenset())),
              patch('bot.pending_key') as key,
              patch.object(self.crm, 'resolve_client_identity') as get,
              patch.object(self.crm, 'delete_client_if_unchanged') as clients):
            await bot.prepare_delete_client(update, 'Synthetic Client')
            await bot.confirm_delete_client_command(update, None)
            await bot.cancel_delete_client_command(update, None)
            self.assertEqual([call.args[0] for call in self.reply.await_args_list], [denial] * 3)
            key.assert_not_called()
            get.assert_not_called()
            clients.assert_not_called()

    async def test_deletion_denial_reply_failure_is_sanitized(self):
        with (patch.dict('os.environ', {'TELEGRAM_ALLOWED_USER_IDS': '8'}),
              self.assertLogs('bot', level='WARNING') as logs):
            self.reply.side_effect = RuntimeError('synthetic-private-deletion-reply-failure')
            await self.dispatch('/delete_client Synthetic Private Client', user=8)
        self.reply.assert_awaited_once()
        self.assertIn('request_failed', [record.msg for record in logs.records])
        self.assertNotIn('synthetic-private-deletion-reply-failure', '\n'.join(logs.output))
        self.assertNotIn('Synthetic Private Client', '\n'.join(logs.output))

    async def test_daily_user_cannot_dispatch_legacy_property_or_town_requests(self):
        import bot

        requests = (
            '帮我分析这段房屋信息：Synthetic Test Property',
            '分析房子 Synthetic Test Property',
            '看过哪些房子',
            '比较这些房子',
            '哪些房子现金流最好',
            '帮我找房子',
            '删除房产：Synthetic Test Property',
            '清空房产',
            '分析town: Synthetic Test Town, NJ',
            '分析 town Synthetic Test Town, NJ',
        )
        with (patch.dict('os.environ', {'TELEGRAM_ALLOWED_USER_IDS': '8'}),
              patch('bot.append_property') as append,
              patch('bot.delete_property') as delete,
              patch('bot.clear_all_properties') as clear):
            for request in requests:
                with self.subTest(entry='text', request=request):
                    self.assertEqual(await self.dispatch(request, user=8),
                                     f'我收到了：{request}')
            for request in ('AI: compare properties', 'AI: rank properties',
                            'AI: delete Synthetic Test Property', 'AI: analyze Synthetic Test Town'):
                with self.subTest(entry='AI text', request=request):
                    self.assertEqual(await self.dispatch(request, user=8), '')

            audio = SimpleNamespace(download_to_drive=AsyncMock())
            with (patch.object(ExtBot, 'get_file', new=AsyncMock(return_value=audio)),
                  patch('bot.extract_voice_intent_with_openai', return_value={'intent': 'unknown'}),
                  patch('bot.extract_voice_client_update_with_openai', return_value=None),
                  patch('bot.transcribe_voice_file') as transcribe):
                for request in requests:
                    with self.subTest(entry='voice', request=request):
                        transcribe.return_value = request
                        reply = await self.dispatch(None, user=8, voice=True)
                        self.assertIn(reply, ('', bot.VOICE_GUIDANCE))

            append.assert_not_called()
            delete.assert_not_called()
            clear.assert_not_called()

    async def test_daily_confirmation_is_bound_to_user_and_chat(self):
        import bot
        with (patch.dict('os.environ', {'TELEGRAM_ALLOWED_USER_IDS': '8,9',
                                        'TELEGRAM_ALLOWED_CHAT_IDS': '70,71'}),
              patch('bot.pending_client_actions', {}),
              patch.object(ExtBot, 'get_file',
                           new=AsyncMock(return_value=SimpleNamespace(download_to_drive=AsyncMock()))),
              patch('bot.transcribe_voice_file', return_value='Update client Dispatch Test Clien, status paused'),
              patch('bot.extract_voice_intent_with_openai', return_value={
                  'intent': 'update_client', 'client_name': 'Dispatch Test Clien', 'fields': {'status': 'paused'}}),
              patch.object(self.crm, 'update_client_from_text',
                           return_value={'name': 'Dispatch Test Client'}) as update):
            self.assertIn('No client information has been changed yet',
                          await self.dispatch(None, user=8, voice=True))
            self.assertEqual(await self.dispatch('/confirm_client_action', user=10), '')
            for user, chat in ((9, 70), (8, 71)):
                self.assertIn('No client update', await self.dispatch('/confirm_client_action', user, chat))
                self.assertIn('No client update', await self.dispatch('/cancel_client_action', user, chat))
            update.assert_not_called()
            self.assertIn('Client updated', await self.dispatch('/confirm_client_action', user=8))
            update.assert_called_once_with('Dispatch Test Client', 'status=paused')
            self.assertFalse(bot.pending_client_actions)

    async def test_callback_data_cannot_execute_or_consume_pending_action(self):
        with patch.dict('os.environ', {'TELEGRAM_ALLOWED_USER_IDS': '8'}):
            self.assertIn('Update preview',
                          await self.dispatch('set client Dispatch Test Client status paused', user=8))
            before = dict(self.handler.pending)
            self.reply.reset_mock()
            message = Message(1, datetime(2026, 11, 14, tzinfo=timezone.utc), Chat(70, Chat.PRIVATE),
                              text='/confirm_client_action')
            with patch.object(CallbackQuery, 'answer', new_callable=AsyncMock) as answer:
                for user in (8, 9):
                    query = CallbackQuery(str(user), User(user, 'Test User', False), 'synthetic-chat',
                                          message=message, data='confirm')
                    await self.app.process_update(Update(user, callback_query=query))
                answer.assert_not_awaited()
            self.reply.assert_not_awaited()
            self.assertEqual(self.handler.pending, before)

    async def test_both_reported_questions_through_real_dispatch(self):
        for text in ['今天有哪些客户需要跟进？', '今天哪些客户需要跟进']:
            with self.subTest(text=text):
                reply = await self.dispatch(text)
                self.assertIn('Today (2026-11-14)', reply)
                self.assertIn('Dispatch Test Client', reply)
                self.assertIn('Due: 2026-11-14', reply)
                self.assertIn('Status: active', reply)

    async def test_read_only_questions_work_during_tour_and_tour_numbers_still_work(self):
        self.assertIn('five things', await self.dispatch('/tour'))
        for text in ['今天有哪些客户需要跟进？', '今天哪些客户需要跟进']:
            self.assertIn('Today (2026-11-14)', await self.dispatch(text))
        self.assertIn('Find and update clients', await self.dispatch('2'))
        self.assertIn('Tour finished', await self.dispatch('/cancel_tour'))

    async def test_natural_variants_dispatch_as_queries_not_updates_or_properties(self):
        for text, label in [
            ('今天需要跟进哪些客户？', 'Today'),
            ('今天 哪些 客户 需要 跟进', 'Today'),
            ('请查看逾期客户', 'Overdue'),
            ('明天哪些客户需要联系', 'Tomorrow'),
            ('明天需要聯繫誰？', 'Tomorrow'),
            ('Who should I follow up with today?', 'Today'),
            ('Which clients need follow-up today?', 'Today'),
            ('Show me the follow-ups for tomorrow.', 'Tomorrow'),
            ('Who needs follow-up tomorrow?', 'Tomorrow'),
            ('Show overdue clients.', 'Overdue'),
        ]:
            with self.subTest(text=text):
                reply = await self.dispatch(text)
                self.assertIn(label, reply)
                self.assertIn('no changes or delivery', reply)
                self.assertFalse(self.handler.pending)

    async def test_no_results_always_replies_for_both_questions(self):
        with patch.object(self.crm, 'list_clients', return_value=[]):
            for text in ['今天有哪些客户需要跟进？', '今天哪些客户需要跟进']:
                reply = await self.dispatch(text)
                self.assertIn('No matching follow-ups', reply)

    async def test_unauthorized_real_dispatch_never_reads_or_replies(self):
        with patch.object(self.crm, 'list_clients', side_effect=AssertionError('Unauthorized read')):
            for text in ['今天有哪些客户需要跟进？', '今天哪些客户需要跟进', '/tour']:
                for user, chat in [(8, 70), (7, 80)]:
                    self.assertEqual(await self.dispatch(text, user, chat), '')

    async def test_slash_daily_brief_and_preview_cancel_still_dispatch(self):
        self.assertIn('Dispatch Test Client', await self.dispatch('/daily_brief'))
        self.assertIn('Update preview', await self.dispatch('set client Dispatch Test Client status paused'))
        self.assertIn('Canceled', await self.dispatch('cancel'))
        self.assertIn('No update preview', await self.dispatch('confirm'))

    async def test_query_exception_returns_sanitized_reply(self):
        with patch('natural_crm.build_followup_query', side_effect=RuntimeError('synthetic failure')):
            self.assertEqual(await self.dispatch('今天有哪些客户需要跟进？'),
                             'Could not process this request. Please try again.')

    async def test_voice_followup_transcript_reuses_read_only_router(self):
        import bot
        audio = SimpleNamespace(download_to_drive=AsyncMock())
        with (patch.object(ExtBot, 'get_file', new=AsyncMock(return_value=audio)),
              patch('bot.transcribe_voice_file', return_value='今天哪些客户需要跟进'),
              patch('bot.extract_voice_intent_with_openai', return_value={'intent': 'unknown'}) as extract,
              patch('bot.extract_voice_client_update_with_openai', return_value=None) as legacy):
            reply = await self.dispatch(None, voice=True)
        self.assertIn('Today (2026-11-14)', reply)
        self.assertIn('Dispatch Test Client', reply)
        extract.assert_not_called()
        legacy.assert_not_called()

    async def test_voice_queries_today_tomorrow_overdue_in_both_languages(self):
        audio = SimpleNamespace(download_to_drive=AsyncMock())
        for transcript, label, expected in [
            ('今天哪些客户需要跟进', 'Today', 'Dispatch Test Client'),
            ('Who should I follow up with today?', 'Today', 'Dispatch Test Client'),
            ('明天需要联系谁？', 'Tomorrow', 'Voice Tomorrow Test'),
            ('Who should I follow up with tomorrow?', 'Tomorrow', 'Voice Tomorrow Test'),
            ('哪些客户已经逾期？', 'Overdue', 'Voice Overdue Test'),
            ('Show overdue clients.', 'Overdue', 'Voice Overdue Test'),
        ]:
            with (patch.object(ExtBot, 'get_file', new=AsyncMock(return_value=audio)),
                  patch('bot.transcribe_voice_file', return_value=transcript),
                  patch('bot.extract_voice_intent_with_openai', side_effect=AssertionError('Legacy AI used')) as extract,
                  self.assertLogs('bot', level='INFO') as logs):
                reply = await self.dispatch(None, voice=True)
            self.assertIn(label, reply)
            self.assertIn(expected, reply)
            self.assertIn('no changes or delivery', reply)
            extract.assert_not_called()
            self.assertEqual([record.msg for record in logs.records],
                             ['voice_received', 'voice_downloaded', 'voice_transcribed',
                              'voice_followup_routed', 'voice_reply_sent'])
            for private in [transcript, expected, 'synthetic-audio', 'synthetic-unique']:
                self.assertNotIn(private, '\n'.join(logs.output))

    async def test_voice_no_results_replies_without_writes(self):
        with (patch.object(ExtBot, 'get_file', new=AsyncMock(return_value=SimpleNamespace(download_to_drive=AsyncMock()))),
              patch('bot.transcribe_voice_file', return_value='今天哪些客户需要跟进'),
              patch.object(self.crm, 'list_clients', return_value=[])):
            self.assertIn('No matching follow-ups', await self.dispatch(None, voice=True))

    async def test_voice_query_preserves_tour_and_pending_draft_and_supports_numeric_reply(self):
        import bot
        await self.dispatch('/tour')
        bot.pending_email_drafts[(7, 70)] = {'client_name': 'Dispatch Test Client',
                                       'draft': {'subject': 'Synthetic', 'body': 'Synthetic draft'}}
        before = dict(bot.pending_email_drafts)
        with (patch.object(ExtBot, 'get_file', new=AsyncMock(return_value=SimpleNamespace(download_to_drive=AsyncMock()))),
              patch('bot.transcribe_voice_file', return_value='今天哪些客户需要跟进'),
              patch('bot.extract_voice_intent_with_openai', side_effect=AssertionError('Unexpected AI')) as extract):
            self.assertIn('Today (2026-11-14)', await self.dispatch(None, voice=True))
            with patch('bot.transcribe_voice_file', return_value='2'):
                self.assertIn('Find and update clients', await self.dispatch(None, voice=True))
            extract.assert_not_called()
        self.assertEqual(bot.pending_email_drafts, before)
        self.assertIn('Find and update clients', await self.dispatch('2'))
        self.assertIn('Tour finished', await self.dispatch('/cancel_tour'))

    async def test_unauthorized_voice_is_rejected_before_download_or_transcription(self):
        with (patch.object(ExtBot, 'get_file', new=AsyncMock(side_effect=AssertionError('Unauthorized download'))) as download,
              patch('bot.transcribe_voice_file', side_effect=AssertionError('Unauthorized transcription')) as transcribe,
              patch.object(self.crm, 'list_clients', side_effect=AssertionError('Unauthorized CRM read'))):
            for user, chat in [(8, 70), (7, 80)]:
                self.assertEqual(await self.dispatch(None, user=user, chat=chat, voice=True), '')
            download.assert_not_awaited()
            transcribe.assert_not_called()

    async def test_voice_download_and_transcription_failures_are_sanitized_and_reply(self):
        for stage in ['get_file', 'download_to_drive', 'transcription']:
            audio = SimpleNamespace(download_to_drive=AsyncMock())
            get_file = AsyncMock(return_value=audio)
            failure = RuntimeError('synthetic-private-detail')
            if stage == 'get_file':
                get_file.side_effect = failure
            if stage == 'download_to_drive':
                audio.download_to_drive.side_effect = failure
            with (patch.object(ExtBot, 'get_file', new=get_file),
                  patch('bot.transcribe_voice_file', side_effect=failure) as transcribe,
                  self.assertLogs('bot', level='INFO') as logs):
                reply = await self.dispatch(None, voice=True)
            expected = 'voice_transcription_failed' if stage == 'transcription' else 'voice_download_failed'
            self.assertEqual(logs.records[-1].msg, expected)
            self.assertNotIn('synthetic-private-detail', '\n'.join(logs.output) + reply)
            self.assertIn('try again', reply.casefold())
            if stage != 'transcription':
                transcribe.assert_not_called()

    async def test_voice_empty_transcript_replies_and_does_not_route(self):
        with (patch.object(ExtBot, 'get_file', new=AsyncMock(return_value=SimpleNamespace(download_to_drive=AsyncMock()))),
              patch('bot.transcribe_voice_file', return_value='   '),
              patch('bot.extract_voice_intent_with_openai') as extract,
              self.assertLogs('bot', level='INFO') as logs):
            self.assertIn('Please try again in Chinese or English', await self.dispatch(None, voice=True))
        extract.assert_not_called()
        self.assertEqual(logs.records[-1].msg, 'voice_empty_transcript')

    async def test_voice_query_routing_failure_returns_friendly_reply(self):
        with (patch.object(ExtBot, 'get_file', new=AsyncMock(return_value=SimpleNamespace(download_to_drive=AsyncMock()))),
              patch('bot.transcribe_voice_file', return_value='Show overdue clients'),
              patch('natural_crm.build_followup_query', side_effect=RuntimeError('synthetic-private-detail')),
              self.assertLogs('bot', level='INFO') as logs):
            reply = await self.dispatch(None, voice=True)
        self.assertIn('Could not process the voice message. Please try again.', reply)
        self.assertEqual(logs.records[-1].msg, 'voice_routing_failed')
        self.assertNotIn('synthetic-private-detail', '\n'.join(logs.output))

    async def test_existing_voice_exact_update_still_uses_existing_crm_update(self):
        with (patch.object(ExtBot, 'get_file', new=AsyncMock(return_value=SimpleNamespace(download_to_drive=AsyncMock()))),
              patch('bot.transcribe_voice_file', return_value='Update client Dispatch Test Client, status paused'),
              patch('bot.extract_voice_intent_with_openai', return_value={
                  'intent': 'update_client', 'client_name': 'Dispatch Test Client', 'fields': {'status': 'paused'}}),
              patch.object(self.crm, 'update_client_from_text', return_value={'name': 'Dispatch Test Client', 'status': 'paused'}) as update):
            reply = await self.dispatch(None, voice=True)
        update.assert_called_once_with('Dispatch Test Client', 'status=paused')
        self.assertIn('Client updated from voice', reply)

    async def test_existing_voice_close_match_update_still_requires_preview_and_cancellation(self):
        import bot
        with (patch('bot.pending_client_actions', {}),
              patch.object(ExtBot, 'get_file', new=AsyncMock(return_value=SimpleNamespace(download_to_drive=AsyncMock()))),
              patch('bot.transcribe_voice_file', return_value='Update client Dispatch Test Clien, status paused'),
              patch('bot.extract_voice_intent_with_openai', return_value={
                  'intent': 'update_client', 'client_name': 'Dispatch Test Clien', 'fields': {'status': 'paused'}})):
            reply = await self.dispatch(None, voice=True)
            self.assertIn('No client information has been changed yet', reply)
            self.assertEqual(bot.pending_client_actions[(7, 70)]['kind'], 'update_client')
            self.assertIn('Client update canceled', await self.dispatch('/cancel_client_action'))
            self.assertFalse(bot.pending_client_actions)

    async def test_voice_reply_failure_is_categorized_without_private_details(self):
        with (patch.object(ExtBot, 'get_file', new=AsyncMock(return_value=SimpleNamespace(download_to_drive=AsyncMock()))),
              patch('bot.transcribe_voice_file', return_value='Show overdue clients'),
              self.assertLogs('bot', level='INFO') as logs):
            self.reply.side_effect = RuntimeError('synthetic-private-reply-failure')
            await self.dispatch(None, voice=True)
        self.assertEqual(self.reply.await_count, 2)  # Normal response plus friendly fallback attempt.
        self.assertIn('voice_reply_failed', [record.msg for record in logs.records])
        self.assertNotIn('synthetic-private-reply-failure', '\n'.join(logs.output))

    async def test_overdue_synonyms_dispatch_for_text_and_voice_during_tour(self):
        await self.dispatch('/tour')
        audio = SimpleNamespace(download_to_drive=AsyncMock())
        for text in OVERDUE_VARIANTS:
            for voice in [False, True]:
                with (self.subTest(text=text, voice=voice),
                      patch.object(ExtBot, 'get_file', new=AsyncMock(return_value=audio)),
                      patch('bot.transcribe_voice_file', return_value=text + '？'),
                      patch('bot.extract_voice_intent_with_openai', side_effect=AssertionError('Read-only question reached legacy AI')) as extract):
                    reply = await self.dispatch(None if voice else text, voice=voice)
                    self.assertIn('Overdue (2026-11-14)', reply)
                    self.assertIn('Voice Overdue Test', reply)
                    self.assertIn('Due: 2026-11-13', reply)
                    self.assertIn('Status: paused', reply)
                    self.assertNotIn('Dispatch Test Client', reply)
                    self.assertNotIn('Voice Tomorrow Test', reply)
                    self.assertFalse(self.handler.pending)
                    extract.assert_not_called()
        self.assertIn('Find and update clients', await self.dispatch('2'))
        await self.dispatch('/cancel_tour')

    async def test_overdue_synonyms_always_reply_when_none_are_due(self):
        audio = SimpleNamespace(download_to_drive=AsyncMock())
        with patch.object(self.crm, 'list_clients', return_value=[]):
            for text in OVERDUE_VARIANTS:
                for voice in [False, True]:
                    with (patch.object(ExtBot, 'get_file', new=AsyncMock(return_value=audio)),
                          patch('bot.transcribe_voice_file', return_value=text)):
                        self.assertIn('No matching follow-ups',
                                      await self.dispatch(None if voice else text, voice=voice))

    async def test_unrelated_or_ambiguous_expiry_is_not_a_followup_query(self):
        texts = ['什么东西过期了？', '哪些合同过期了？', '哪些客户的合同过期了？',
                 '哪些客户的证件已经过期？', '哪些客户的房源过期了？',
                 '哪些客户明天过期？', '哪些客户过期了并修改状态',
                 '哪些客户错过了看房日期？', '哪些客户需要补跟进并发送邮件',
                 '哪些客户没有过期？', '哪些客户没有错过跟进日期？',
                 'Which leases have expired?']
        audio = SimpleNamespace(download_to_drive=AsyncMock())
        # Preserve normal fallback behavior while ensuring no follow-up classification or writes.
        with (patch('natural_crm.build_followup_query', side_effect=AssertionError('Unrelated expiry classified')) as business,
              patch('bot.handle_memory_commands', new=AsyncMock(return_value=False)),
              patch('bot.handle_property_analysis', new=AsyncMock(return_value=False)),
              patch('bot.handle_property_queries', new=AsyncMock(return_value=False)),
              patch('bot.handle_property_management', new=AsyncMock(return_value=False)),
              patch('bot.handle_town_commands', new=AsyncMock(return_value=False)),
              patch.object(ExtBot, 'get_file', new=AsyncMock(return_value=audio)),
              patch('bot.extract_voice_intent_with_openai', return_value={'intent': 'unknown'}),
              patch('bot.extract_voice_client_update_with_openai', return_value=None)):
            for text in texts:
                with self.subTest(text=text):
                    self.assertIsNone(parse_request(text))
                    for voice in [False, True]:
                        with patch('bot.transcribe_voice_file', return_value=text):
                            reply = await self.dispatch(None if voice else text, voice=voice)
                            self.assertNotIn('Overdue (', reply)
            business.assert_not_called()

    async def test_overdue_synonyms_still_require_authorization_for_text_and_voice(self):
        with (patch.object(self.crm, 'list_clients', side_effect=AssertionError('Unauthorized CRM read')),
              patch.object(ExtBot, 'get_file', new=AsyncMock()) as download,
              patch('bot.transcribe_voice_file') as transcribe):
            for text in OVERDUE_VARIANTS:
                for user, chat in [(8, 70), (7, 80)]:
                    self.assertEqual(await self.dispatch(text, user=user, chat=chat), '')
                    self.assertEqual(await self.dispatch(None, user=user, chat=chat, voice=True), '')
            download.assert_not_called()
            transcribe.assert_not_called()

    def mock_followup_model(self, draft=None):
        key = patch.dict('os.environ', {'OPENAI_API_KEY': 'synthetic-key'})
        key.start()
        self.addCleanup(key.stop)
        patcher = patch('email_generator.OpenAI')
        model = patcher.start()
        self.addCleanup(patcher.stop)
        draft = draft or {'subject': 'Scheduling another showing',
                          'body': 'Hi John,\n\nWould you have time for another showing?\n\nBest,\nYour agent'}
        model.return_value.responses.create.return_value.output_text = json.dumps(draft)
        return model

    async def test_followup_email_text_and_voice_are_bilingual_draft_only(self):
        import bot
        model = self.mock_followup_model()
        audio = SimpleNamespace(download_to_drive=AsyncMock())
        for text in ['帮我给 John Smith 写封邮件，问问他最近有没有时间继续看房',
                     'Draft a follow-up email to John Smith about scheduling another showing']:
            for voice in [False, True]:
                with (patch.object(ExtBot, 'get_file', new=AsyncMock(return_value=audio)),
                      patch('bot.transcribe_voice_file', return_value=text),
                      patch('bot.extract_voice_intent_with_openai', side_effect=AssertionError('Draft reached legacy AI')) as extract):
                    reply = await self.dispatch(None if voice else text, voice=voice)
                self.assertIn('DRAFT — NOT SENT', reply)
                self.assertIn('Recipient / 收件人: John Smith', reply)
                self.assertIn('john@example.com', reply)
                self.assertIn('Subject: Scheduling another showing', reply)
                self.assertIn('Would you have time for another showing?', reply)
                self.assertFalse(self.handler.pending)
                self.assertFalse(bot.pending_email_drafts)
                extract.assert_not_called()
        self.assertEqual(model.call_count, 4)
        self.assertIn('No pending email draft', await self.dispatch('/send_last_email'))
        self.assertIn('No pending email draft', await self.dispatch('/confirm_send_email'))

    async def test_followup_draft_ambiguous_name_clarifies_without_guessing(self):
        model = self.mock_followup_model()
        for voice in [False, True]:
            text = 'Draft a follow-up email to John about another showing'
            with (patch.object(ExtBot, 'get_file', new=AsyncMock(return_value=SimpleNamespace(download_to_drive=AsyncMock()))),
                  patch('bot.transcribe_voice_file', return_value=text)):
                before_calls = model.call_count
                reply = await self.dispatch(None if voice else text, voice=voice)
                self.assertIn('Enter the exact client name', reply)
                self.assertIn('John Smith', reply)
                self.assertIn('John Lee', reply)
                self.assertEqual(model.call_count, before_calls)
                if voice:
                    with patch('bot.transcribe_voice_file', return_value='John Smith'):
                        reply = await self.dispatch(None, voice=True)
                else:
                    reply = await self.dispatch('John Smith')
                self.assertIn('DRAFT — NOT SENT', reply)
                self.assertEqual(model.call_count, before_calls + 1)

    async def test_followup_draft_zero_matches_and_empty_crm_never_generate(self):
        model = self.mock_followup_model()
        for text in ['给 Nobody Test 写封邮件，问问是否有空',
                     'Draft a follow-up email to Nobody Test about availability']:
            self.assertIn('Client not found', await self.dispatch(text))
        with patch.object(self.crm, 'list_clients', return_value=[]):
            self.assertIn('Client not found', await self.dispatch('Draft an email to John Smith about availability'))
        model.assert_not_called()

    async def test_followup_draft_chinese_voice_without_punctuation(self):
        self.mock_followup_model()
        text = '帮我给John Smith写封邮件问问他最近有没有时间继续看房'
        with (patch.object(ExtBot, 'get_file', new=AsyncMock(return_value=SimpleNamespace(download_to_drive=AsyncMock()))),
              patch('bot.transcribe_voice_file', return_value=text)):
            self.assertIn('DRAFT — NOT SENT', await self.dispatch(None, voice=True))

    async def test_followup_draft_missing_email_still_previews(self):
        self.mock_followup_model()
        reply = await self.dispatch('给No Email Test写封邮件，问问是否方便继续看房')
        self.assertIn('DRAFT — NOT SENT', reply)
        self.assertIn('MISSING / 未填写', reply)

    async def test_followup_draft_clarification_is_scoped_cancellable_and_expires(self):
        model = self.mock_followup_model()
        await self.dispatch('Draft an email to John about availability')
        # A different chat cannot resolve another chat's recipient selection.
        with patch.dict('os.environ', {'TELEGRAM_OWNER_IDS': '7,8', 'TELEGRAM_ALLOWED_CHAT_IDS': '70,80'}):
            for user, chat in [(7, 80), (8, 70)]:
                self.assertFalse(await self.handler.handle(self.event_for_scope('John Smith', user, chat), self.crm, 'John Smith'))
        model.assert_not_called()
        self.assertIn((7, 70), self.handler.pending)
        await self.dispatch('cancel')
        self.assertFalse(self.handler.pending)
        await self.dispatch('Draft an email to John about availability')
        self.handler.clock = lambda: 401
        self.assertIn('expired', await self.dispatch('John Smith'))
        self.assertFalse(self.handler.pending)
        model.assert_not_called()

    @staticmethod
    def event_for_scope(text, user, chat):
        return SimpleNamespace(effective_user=SimpleNamespace(id=user, is_bot=False),
                               effective_chat=SimpleNamespace(id=chat),
                               message=SimpleNamespace(text=text, reply_text=AsyncMock()))

    async def test_followup_draft_unauthorized_text_and_voice_do_not_read_or_generate(self):
        model = self.mock_followup_model()
        with (patch.object(self.crm, 'list_clients', side_effect=AssertionError('Unauthorized CRM read')),
              patch.object(ExtBot, 'get_file', new=AsyncMock()) as download):
            for user, chat in [(8, 70), (7, 80)]:
                self.assertEqual(await self.dispatch('Draft an email to John Smith about availability', user=user, chat=chat), '')
                self.assertEqual(await self.dispatch(None, user=user, chat=chat, voice=True), '')
        download.assert_not_called()
        model.assert_not_called()

    async def test_followup_draft_tour_and_priority_do_not_change_existing_flows(self):
        import bot
        model = self.mock_followup_model()
        bot.pending_email_drafts[(7, 70)] = {'client_name': 'Existing Birthday Test',
                                       'draft': {'subject': 'Birthday', 'body': 'Synthetic birthday draft'}}
        before = dict(bot.pending_email_drafts)
        await self.dispatch('/tour')
        self.assertIn('Enter the exact client name', await self.dispatch('Draft an email to John about availability'))
        self.assertIn('DRAFT — NOT SENT', await self.dispatch('John Smith'))
        self.assertIn('Find and update clients', await self.dispatch('2'))
        self.assertEqual(bot.pending_email_drafts, before)
        self.assertIn('Overdue', await self.dispatch('Show overdue clients'))
        self.assertEqual(model.call_count, 1)
        await self.dispatch('/cancel_tour')
        self.assertIn('Update preview', await self.dispatch('set client John Smith status active'))
        self.assertIn('Canceled', await self.dispatch('cancel'))
        self.assertIn('Dispatch Test Client', await self.dispatch('/daily_brief'))

    async def test_followup_draft_missing_purpose_and_generation_failure_are_safe(self):
        model = self.mock_followup_model()
        self.assertIn('What should the draft ask about', await self.dispatch('Draft an email to John Smith'))
        model.assert_not_called()
        self.assertIn('DRAFT — NOT SENT', await self.dispatch('Ask about another showing'))
        model.return_value.responses.create.side_effect = RuntimeError('synthetic-private-provider-error')
        with self.assertLogs('bot', level='ERROR') as logs:
            reply = await self.dispatch('Draft an email to John Smith about availability')
        self.assertIn('Could not generate the draft', reply)
        self.assertNotIn('synthetic-private-provider-error', reply + '\n'.join(logs.output))
        self.assertFalse(self.handler.pending)

    async def test_followup_draft_long_body_is_fully_displayed_without_private_logs(self):
        body = 'An English draft sentence. ' * 200
        self.mock_followup_model({'subject': 'Follow-up', 'body': body})
        with self.assertNoLogs('bot', level='DEBUG'):
            reply = await self.dispatch('Draft an email to John Smith about availability')
        header = 'DRAFT — NOT SENT / 草稿，未发送\n'
        self.assertIn(body.strip(), reply.replace(header, ''))
        self.assertGreater(self.reply.await_count, 1)
        for call in self.reply.await_args_list:
            self.assertTrue(call.args[0].startswith(header))
            self.assertLessEqual(len(call.args[0].encode('utf-16-le')) // 2, 4096)

    def test_draft_parser_does_not_capture_queries_updates_or_birthday_intents(self):
        self.assertEqual(parse_request('Who should I follow up with today?')['intent'], 'followup_query')
        self.assertEqual(parse_request('update client John Smith, status touring')['intent'], 'update')
        self.assertIsNone(parse_request('Generate a birthday email for John Smith'))
        self.assertIsNone(parse_request('/generate_birthday_email John Smith'))
        self.assertIsNone(parse_request('Send an email to John Smith'))

    async def test_voice_draft_mvp_recipient_formatting_in_chinese_and_english(self):
        model = self.mock_followup_model()
        transcripts = [
            '帮我给 MVP Test Client 写封邮件，问问他最近有没有时间继续看房',
            'Draft a follow-up email to MVP Test Client about scheduling another showing',
            '帮我给 M V P Test Client 写封邮件，问问他最近有没有时间继续看房',
            'Draft a follow-up email to M.V.P. Test Client about scheduling another showing',
            'Draft a follow-up email to MVP Test Client, about scheduling another showing',
            '给“MVP Test Client”写封邮件，问问他是否有时间继续看房',
        ]
        for transcript in transcripts:
            with (self.subTest(transcript=transcript),
                  patch.object(ExtBot, 'get_file', new=AsyncMock(return_value=SimpleNamespace(download_to_drive=AsyncMock()))),
                  patch('bot.transcribe_voice_file', return_value=transcript),
                  patch('bot.extract_voice_intent_with_openai', side_effect=AssertionError('Draft reached legacy AI'))):
                reply = await self.dispatch(None, voice=True)
                self.assertIn('DRAFT — NOT SENT', reply)
                self.assertIn('Recipient / 收件人: MVP Test Client', reply)
                self.assertIn('mvp@example.com', reply)
                payload = json.loads(model.return_value.responses.create.call_args.kwargs['input'])
                self.assertEqual(payload['client']['name'], 'MVP Test Client')
                self.assertFalse(self.handler.pending)
        self.assertEqual(model.call_count, len(transcripts))

    async def test_mvp_text_draft_keeps_same_recipient(self):
        model = self.mock_followup_model()
        for text in ['帮我给 MVP Test Client 写封邮件，问问他最近有没有时间继续看房',
                     'Draft a follow-up email to MVP Test Client about scheduling another showing']:
            self.assertIn('Recipient / 收件人: MVP Test Client', await self.dispatch(text))
        self.assertEqual(model.call_count, 2)

    async def test_draft_name_formatting_collisions_remain_ambiguous_for_voice(self):
        model = self.mock_followup_model()
        clients = [{'name': 'MVP Test Client', 'email': 'one@example.com', 'status': 'active'},
                   {'name': 'M V P Test Client', 'email': 'two@example.com', 'status': 'active'}]
        with (patch.object(self.crm, 'list_clients', return_value=clients),
              patch.object(ExtBot, 'get_file', new=AsyncMock(return_value=SimpleNamespace(download_to_drive=AsyncMock()))),
              patch('bot.transcribe_voice_file', return_value='Draft an email to M.V.P. Test Client about availability')):
            reply = await self.dispatch(None, voice=True)
        self.assertIn('Enter the exact client name', reply)
        self.assertNotIn('DRAFT — NOT SENT', reply)
        model.assert_not_called()
        with patch.object(self.crm, 'list_clients', return_value=clients):
            reply = await self.dispatch('MVP Test Client')
        self.assertIn('Email / 邮箱: one@example.com', reply)
        model.assert_called_once()

    async def test_genuinely_different_voice_name_still_requires_clarification(self):
        model = self.mock_followup_model()
        with (patch.object(ExtBot, 'get_file', new=AsyncMock(return_value=SimpleNamespace(download_to_drive=AsyncMock()))),
              patch('bot.transcribe_voice_file', return_value='Draft an email to MVP Task Client about availability')):
            reply = await self.dispatch(None, voice=True)
        self.assertIn('Enter the exact client name', reply)
        model.assert_not_called()
        # Clarification speech also uses formatting equivalence for the candidate name.
        with (patch.object(ExtBot, 'get_file', new=AsyncMock(return_value=SimpleNamespace(download_to_drive=AsyncMock()))),
              patch('bot.transcribe_voice_file', return_value='M V P Test Client')):
            reply = await self.dispatch(None, voice=True)
        self.assertIn('Recipient / 收件人: MVP Test Client', reply)
        model.assert_called_once()

    def test_draft_name_equivalence_does_not_guess_phonetic_or_compact_names(self):
        for heard in ['M V P Test Client', 'M.V.P. Test Client', 'MVP Test Client,', '“MVP Test Client”']:
            self.assertTrue(draft_name_matches(heard, 'MVP Test Client'))
        for heard in ['MVP Task Client', 'MVP', 'MVPTestClient', 'MVP测试客户']:
            self.assertFalse(draft_name_matches(heard, 'MVP Test Client'))

    async def test_developer_synthetic_diagnostic_actual_voice_dispatch_without_crm_or_ai(self):
        model = self.mock_followup_model()
        cases = [
            ('帮我给 MVP Test Client 写封邮件，问问他最近有没有时间继续看房', 'strict_exact', 'none'),
            ('Draft a follow-up email to M V P Test Client about another showing', 'format_exact', 'none'),
            ('Draft an email to MVP Task Client about another showing', 'fuzzy', 'fuzzy_name'),
            ('Draft an email to MVP about another showing', 'partial', 'partial_name'),
            ('Draft a follow-up email to MVP Test Client asking about another showing', 'fuzzy', 'fuzzy_name'),
            ('Please make an email', 'not_evaluated', 'intent_not_draft'),
        ]
        with patch.dict('os.environ', {'CRM_DRAFT_DIAGNOSTICS_ENABLED': 'true',
                                      'CRM_DRAFT_DIAGNOSTICS_DEVELOPER_ID': '7'}):
            for transcript, matching, reason in cases:
                self.assertIn('armed', await self.dispatch('/diagnose_voice_draft'))
                with (patch.object(self.crm, 'list_clients', side_effect=AssertionError('Diagnostic read real CRM')),
                      patch.object(ExtBot, 'get_file', new=AsyncMock(return_value=SimpleNamespace(download_to_drive=AsyncMock()))),
                      patch('bot.transcribe_voice_file', return_value=transcript),
                      patch('voice_draft_diagnostics.inspect_synthetic_transcript_locally', side_effect=AssertionError('Local inspector called live')),
                      self.assertLogs('bot', level='INFO') as logs):
                    reply = await self.dispatch(None, voice=True)
                self.assertIn('Synthetic diagnostic complete', reply)
                records = [record for record in logs.records if record.msg == 'draft_diagnostic']
                self.assertEqual(len(records), 1)
                metadata = records[0].diagnostic
                self.assertEqual(metadata['matching'], matching)
                self.assertEqual(metadata['clarification'], reason)
                self.assertNotIn(transcript, reply + '\n'.join(logs.output))
                self.assertNotIn('MVP Test Client', reply + str(metadata))
                self.assertFalse(self.handler.pending)
            model.assert_not_called()

    async def test_diagnostic_off_by_default_and_non_developer_cannot_arm(self):
        self.assertEqual(await self.dispatch('/diagnose_voice_draft'), '')
        with patch.dict('os.environ', {'CRM_DRAFT_DIAGNOSTICS_ENABLED': 'true',
                                      'CRM_DRAFT_DIAGNOSTICS_DEVELOPER_ID': '8'}):
            self.assertEqual(await self.dispatch('/diagnose_voice_draft'), '')
        self.assertIsNone(self.probe._session)
        self.assertIn('five things', await self.dispatch('/tour'))
        self.assertIn('Today', await self.dispatch('今天哪些客户需要跟进'))

    async def test_diagnostic_one_shot_then_normal_voice_draft_behavior(self):
        model = self.mock_followup_model()
        with (patch.dict('os.environ', {'CRM_DRAFT_DIAGNOSTICS_ENABLED': 'true',
                                       'CRM_DRAFT_DIAGNOSTICS_DEVELOPER_ID': '7'}),
              patch.object(ExtBot, 'get_file', new=AsyncMock(return_value=SimpleNamespace(download_to_drive=AsyncMock()))),
              patch('bot.transcribe_voice_file', return_value='Draft an email to MVP Test Client about availability')):
            await self.dispatch('/diagnose_voice_draft')
            self.assertIn('Synthetic diagnostic complete', await self.dispatch(None, voice=True))
            model.assert_not_called()
            self.assertIn('DRAFT — NOT SENT', await self.dispatch(None, voice=True))
            model.assert_called_once()

    async def test_synthetic_failing_route_matches_real_clarification_site(self):
        model = self.mock_followup_model()
        # A synthetic reproducer, not a claim about the unknown live transcript.
        transcript = 'Draft a follow-up email to MVP Test Client asking about another showing'
        metadata = analyze_synthetic_transcript(transcript)
        self.assertEqual(metadata['route'], 'natural_draft')
        self.assertEqual(metadata['extraction'], 'complete')
        self.assertEqual(metadata['candidate_tokens'], 4)
        self.assertEqual(metadata['matching'], 'fuzzy')
        self.assertEqual(metadata['site'], 'natural_resolve')
        with (patch.object(ExtBot, 'get_file', new=AsyncMock(return_value=SimpleNamespace(download_to_drive=AsyncMock()))),
              patch('bot.transcribe_voice_file', return_value=transcript),
              patch('bot.extract_voice_intent_with_openai', side_effect=AssertionError('Unexpected legacy router'))):
            reply = await self.dispatch(None, voice=True)
        self.assertIn('请确认完整客户姓名', reply)
        model.assert_not_called()

    async def test_expired_voice_diagnostic_does_not_download_or_read_crm(self):
        with patch.dict('os.environ', {'CRM_DRAFT_DIAGNOSTICS_ENABLED': 'true',
                                      'CRM_DRAFT_DIAGNOSTICS_DEVELOPER_ID': '7'}):
            await self.dispatch('/diagnose_voice_draft')
            self.probe_time = 220
            with (patch.object(ExtBot, 'get_file', new=AsyncMock()) as download,
                  patch.object(self.crm, 'list_clients', side_effect=AssertionError('Expired diagnostic read CRM'))):
                self.assertIn('diagnostic expired', await self.dispatch(None, voice=True))
                download.assert_not_called()
            self.assertIsNone(self.probe._session)
