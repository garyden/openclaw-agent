"""No production CRM access or network; only synthetic data and temporary XML."""
import asyncio
import contextlib
import importlib
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from app_config import ConfigurationError, load_settings, read_settings
from authorization import authorized, crm_user_only, has_capability, owner_only, set_authorization_environment

ENV = {'TELEGRAM_BOT_TOKEN': '123456:synthetic-token',
       'TELEGRAM_OWNER_IDS': '7', 'TELEGRAM_ALLOWED_CHAT_IDS': '7,-100'}


def update(user=7, chat=7):
    return SimpleNamespace(effective_user=SimpleNamespace(id=user, is_bot=False),
                           effective_chat=SimpleNamespace(id=chat))


class ConfigurationTest(unittest.TestCase):
    def test_excel_delegation_configuration_is_independent_and_crm_scoped(self):
        export = 'TELEGRAM_EXCEL_EXPORT_USER_IDS'
        sync = 'TELEGRAM_EXCEL_SYNC_USER_IDS'
        env = {**ENV, 'APP_ENV': 'testing', 'TELEGRAM_ALLOWED_USER_IDS': '8,9'}
        settings = read_settings(env)
        self.assertFalse(settings.excel_export_user_ids)
        self.assertFalse(settings.excel_sync_user_ids)
        settings = read_settings({**env, export: '8', sync: '9'})
        self.assertEqual(settings.excel_export_user_ids, frozenset({8}))
        self.assertEqual(settings.excel_sync_user_ids, frozenset({9}))
        for field in (export, sync):
            for value in ('0', '-8', '7', '10', '8,', 'synthetic-private-value'):
                with self.subTest(field=field, value=value), self.assertRaisesRegex(ConfigurationError, field) as caught:
                    read_settings({**env, field: value})
                self.assertNotIn('synthetic-private-value', str(caught.exception))

    def test_production_excel_sync_requires_valid_startup_and_current_opt_in(self):
        import app_config

        key = 'PRODUCTION_EXCEL_SYNC_ENABLED'
        env = {**ENV, 'APP_ENV': 'production'}
        with patch('app_config.resolve_memory_path', return_value=Path('/synthetic-memory.xml')):
            disabled = read_settings(env)
            enabled = read_settings({**env, key: 'true'})
            with self.assertRaisesRegex(ConfigurationError, f'{key} must be true or false') as error:
                read_settings({**env, key: 'synthetic-private-value'})
            self.assertNotIn('synthetic-private-value', str(error.exception))
        self.assertFalse(disabled.production_excel_sync_enabled)
        self.assertTrue(enabled.production_excel_sync_enabled)
        with patch('app_config._excel_sync_startup', None), patch.dict(os.environ, {**env, key: 'true'}, clear=True):
            self.assertIsNone(app_config.excel_sync_environment())
            app_config.set_excel_sync_startup(disabled)
            app_config.set_excel_sync_startup(enabled)
            self.assertIsNone(app_config.excel_sync_environment())
        with patch('app_config._excel_sync_startup', None), patch.dict(os.environ, {**env, key: 'true'}, clear=True):
            app_config.set_excel_sync_startup(enabled)
            self.assertEqual(app_config.excel_sync_environment(), 'production')
            for current in ('false', 'invalid', ''):
                with patch.dict(os.environ, {key: current}):
                    self.assertIsNone(app_config.excel_sync_environment())
            with patch.dict(os.environ, {'APP_ENV': 'development'}):
                self.assertIsNone(app_config.excel_sync_environment())

    def test_deny_missing_or_malformed_allowlists_without_values(self):
        for change in ({'TELEGRAM_OWNER_IDS': ''}, {'TELEGRAM_ALLOWED_CHAT_IDS': ''},
                       {'TELEGRAM_OWNER_IDS': 'private-value'},
                       {'TELEGRAM_OWNER_IDS': '-7'}, {'TELEGRAM_ALLOWED_CHAT_IDS': '0'},
                       {'TELEGRAM_BOT_TOKEN': ''}):
            with self.assertRaises(ConfigurationError) as caught:
                read_settings({**ENV, **change})
            self.assertNotIn('private-value', str(caught.exception))

    def test_daily_allowlist_is_optional_validated_and_hidden(self):
        self.assertFalse(read_settings(ENV).allowed_user_ids)
        settings = read_settings({**ENV, 'TELEGRAM_ALLOWED_USER_IDS': '87654, 98765'})
        self.assertEqual(settings.allowed_user_ids, frozenset({87654, 98765}))
        self.assertNotIn('87654', repr(settings))
        for raw in ('-8', '0', '8,', 'private-value', '9' * 5000):
            with self.subTest(length=len(raw)), self.assertRaises(ConfigurationError) as error:
                read_settings({**ENV, 'TELEGRAM_ALLOWED_USER_IDS': raw})
            self.assertIn('TELEGRAM_ALLOWED_USER_IDS', str(error.exception))
            self.assertNotIn('private-value', str(error.exception))

    def test_deletion_grant_configuration_is_optional_scoped_and_sanitized(self):
        field = 'TELEGRAM_CLIENT_DELETE_USER_IDS'
        env = {**ENV, 'TELEGRAM_ALLOWED_USER_IDS': '87654,98765'}
        self.assertFalse(read_settings(env).client_delete_user_ids)
        self.assertFalse(read_settings({**env, field: ' '}).client_delete_user_ids)
        settings = read_settings({**env, field: '87654, 98765'})
        self.assertEqual(settings.client_delete_user_ids, frozenset({87654, 98765}))
        self.assertNotIn('87654', repr(settings))
        for raw in ('private-value', '87654,', '-87654', '0', '12345', '7'):
            with self.subTest(raw=raw), self.assertRaises(ConfigurationError) as caught:
                read_settings({**env, field: raw})
            self.assertIn(field, str(caught.exception))
            self.assertNotIn(raw, str(caught.exception))
        with patch('app_config.resolve_memory_path') as resolve:
            with self.assertRaisesRegex(ConfigurationError, 'must be a subset'):
                read_settings({**env, 'APP_ENV': 'production', field: '12345'})
            resolve.assert_not_called()
            self.assertFalse(read_settings({**env, 'APP_ENV': 'production', field: ''}).client_delete_user_ids)
            self.assertEqual(read_settings({**env, 'APP_ENV': 'production', field: '87654'}).client_delete_user_ids,
                             frozenset({87654}))

    def test_optional_services_and_secret_repr(self):
        settings = read_settings(ENV)
        self.assertNotIn(ENV['TELEGRAM_BOT_TOKEN'], repr(settings))
        for extra in ({'EMAIL_HOST': 'secret-host'},
                      {'EMAIL_HOST': 'h', 'EMAIL_PORT': '99999',
                       'EMAIL_USER': 'u', 'EMAIL_PASSWORD': 'secret-password'}):
            with self.assertRaises(ConfigurationError) as caught:
                read_settings({**ENV, **extra})
            self.assertNotIn('secret', str(caught.exception))

    def test_daily_brief_must_target_allowed_chat_and_valid_schedule(self):
        brief = {'DAILY_BRIEF_ENABLED': 'true', 'DAILY_BRIEF_CHAT_ID': '-100'}
        read_settings({**ENV, **brief})
        for extra in ({'DAILY_BRIEF_CHAT_ID': '8'}, {'DAILY_BRIEF_TIME': '25:00'},
                      {'DAILY_BRIEF_TIMEZONE': 'invalid'}, {'DAILY_BRIEF_ENABLED': 'typo'}):
            with self.assertRaises(ConfigurationError):
                read_settings({**ENV, **brief, **extra})

    def test_dotenv_is_explicit_and_preserves_process_values(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / '.env'
            path.write_text('\n'.join(f'{k}={v}' for k, v in ENV.items()) +
                            '\nOPENAI_API_KEY=${DO_NOT_EXPAND}\n')
            with patch.dict(os.environ, {'TELEGRAM_OWNER_IDS': '9'}, clear=True):
                settings = load_settings(path)
                self.assertEqual(settings.owner_ids, frozenset({9}))
                self.assertEqual(os.environ['OPENAI_API_KEY'], '${DO_NOT_EXPAND}')


class AuthorizationTest(unittest.IsolatedAsyncioTestCase):
    def test_deletion_capability_rechecks_grants_and_production_gate(self):
        env = {**ENV, 'APP_ENV': 'testing', 'TELEGRAM_ALLOWED_USER_IDS': '8,9'}
        field = 'TELEGRAM_CLIENT_DELETE_USER_IDS'
        capability = 'client.delete'
        bot = update(8)
        bot.effective_user.is_bot = True
        with (patch.dict(os.environ, env, clear=True),
              patch('authorization._startup_authorization', None)):
            self.assertTrue(has_capability(update(), capability))
            self.assertFalse(has_capability(update(8), capability))
            os.environ[field] = '8'
            self.assertTrue(has_capability(update(8), capability))
            for denied in (update(9), update(10), update(8, 80), bot, SimpleNamespace()):
                self.assertFalse(has_capability(denied, capability))
            self.assertFalse(has_capability(update(), 'client.import'))
            for invalid in ('10', '8,10', 'invalid'):
                os.environ[field] = invalid
                self.assertFalse(has_capability(update(8), capability))
                self.assertFalse(has_capability(update(), capability))
            os.environ[field] = ''
            self.assertFalse(has_capability(update(8), capability))
            os.environ['APP_ENV'] = 'production'
            self.assertTrue(has_capability(update(), capability))
            os.environ[field] = '8'
            self.assertFalse(has_capability(update(8), capability))
            set_authorization_environment('production', frozenset())
            os.environ['APP_ENV'] = 'testing'
            set_authorization_environment('testing', frozenset({8}))
            self.assertFalse(has_capability(update(8), capability))

    def test_production_deletion_requires_startup_and_current_grants_in_private_chat(self):
        field = 'TELEGRAM_CLIENT_DELETE_USER_IDS'
        env = {**ENV, 'APP_ENV': 'production', 'TELEGRAM_ALLOWED_USER_IDS': '8,9', field: '8'}
        delegate = update(8)
        delegate.effective_chat.type = 'private'
        with (patch.dict(os.environ, env, clear=True),
              patch('authorization._startup_authorization', None)):
            self.assertFalse(has_capability(delegate, 'client.delete'))
            set_authorization_environment('production', frozenset({8}))
            self.assertTrue(has_capability(delegate, 'client.delete'))
            os.environ[field] = '8,9'
            set_authorization_environment('production', frozenset({8, 9}))
            new_user = update(9)
            new_user.effective_chat.type = 'private'
            self.assertFalse(has_capability(new_user, 'client.delete'))
            for chat_type in ('group', 'supergroup', 'channel', None):
                group = update(8, -100)
                group.effective_chat.type = chat_type
                self.assertFalse(has_capability(group, 'client.delete'))
            self.assertTrue(has_capability(update(7, -100), 'client.delete'))
            for changes in ({field: '9'}, {field: '8,10'}, {field: 'invalid'},
                            {'TELEGRAM_ALLOWED_USER_IDS': '9'}, {'TELEGRAM_ALLOWED_CHAT_IDS': '-100'},
                            {'APP_ENV': 'testing'}):
                with patch.dict(os.environ, changes):
                    self.assertFalse(has_capability(delegate, 'client.delete'))

    async def test_both_allowlists_required_and_silent_denial(self):
        callback = AsyncMock()
        guarded = owner_only(callback)
        with patch.dict(os.environ, ENV, clear=True):
            for event in (update(8, 7), update(7, 8), update(None, 7),
                          SimpleNamespace(), update('7', 7)):
                await guarded(event, None)
            callback.assert_not_awaited()
            await guarded(update(), None)
            callback.assert_awaited_once()
        for env in ({}, {**ENV, 'TELEGRAM_OWNER_IDS': 'bad'},
                    {**ENV, 'TELEGRAM_ALLOWED_CHAT_IDS': ''}):
            with patch.dict(os.environ, env, clear=True):
                self.assertFalse(authorized(update()))

    async def test_shared_guard_requires_a_human_identity_and_both_allowlists(self):
        env = {**ENV, 'TELEGRAM_ALLOWED_USER_IDS': '8'}
        callback = AsyncMock()
        guarded = crm_user_only(callback)
        bot_update = update(8)
        bot_update.effective_user.is_bot = True
        missing_bot_flag = update(8)
        del missing_bot_flag.effective_user.is_bot

        with patch.dict(os.environ, env, clear=True):
            for event in (update(9), update(7, 80), update(8, 80), update('8'),
                          update(8, True), update(8, '-100'), update(None), update(0),
                          update(8, 0), SimpleNamespace(), bot_update, missing_bot_flag):
                await guarded(event, None)
            callback.assert_not_awaited()
            for event in (update(), update(8, -100)):
                await guarded(event, None)
            self.assertEqual(callback.await_count, 2)
            self.assertFalse(authorized(update(8)))
        callback.reset_mock()
        for invalid in ({'TELEGRAM_OWNER_IDS': ''}, {'TELEGRAM_OWNER_IDS': 'bad'},
                        {'TELEGRAM_ALLOWED_CHAT_IDS': ''}, {'TELEGRAM_ALLOWED_CHAT_IDS': 'bad'},
                        {'TELEGRAM_ALLOWED_USER_IDS': 'bad'}):
            with patch.dict(os.environ, {**env, **invalid}, clear=True):
                await guarded(update(8), None)
                await guarded(update(), None)
        callback.assert_not_awaited()

    async def test_every_registered_handler_is_guarded(self):
        import bot
        app = MagicMock()
        builder = MagicMock()
        builder.token.return_value.build.return_value = app
        with (patch('bot.initialize_runtime'), patch('bot.TOKEN', 'synthetic'),
              patch('bot.ApplicationBuilder', return_value=builder),
              patch('bot.register_automatic_daily_brief'),
              patch.dict(os.environ, {}, clear=True)):
            bot.main()
            handlers = [call.args[0] for call in app.add_handler.call_args_list]
            self.assertGreater(len(handlers), 20)
            for handler in handlers:
                self.assertTrue(hasattr(handler.callback, '__wrapped__'))
                await handler.callback(update(99, 99), None)
            app.run_polling.assert_called_once()  # Mock only.

    async def test_scheduler_rechecks_authorization_before_reading_crm(self):
        import bot
        context = SimpleNamespace(job=SimpleNamespace(data={
            'chat_id': 99, 'timezone_name': 'America/New_York'}),
            bot=SimpleNamespace(send_message=AsyncMock()))
        with (patch.dict(os.environ, ENV, clear=True),
              patch('bot.build_daily_brief_message') as build):
            await bot.automatic_daily_brief_job(context)
            build.assert_not_called()
            context.bot.send_message.assert_not_awaited()


class StartupTest(unittest.TestCase):
    def test_import_has_no_crm_or_provider_initialization(self):
        # A fresh interpreter uses real installed libraries, not legacy test stubs.
        script = '''
import socket
from unittest.mock import patch
import client_manager, openai, smtplib, dotenv
with patch.object(dotenv, "dotenv_values", side_effect=AssertionError("dotenv loaded during import")), \
     patch.object(client_manager.ClientManager, '__init__', side_effect=AssertionError('CRM initialized')), \\
     patch.object(openai, 'OpenAI', side_effect=AssertionError('OpenAI initialized')), \\
     patch.object(smtplib, 'SMTP', side_effect=AssertionError('SMTP initialized')), \\
     patch.object(socket.socket, 'connect', side_effect=AssertionError('network')):
 import bot, ai_parser, email_generator, email_sender
 assert bot.crm is None and bot.openai_client is None and ai_parser.client is None
'''
        env = {k: v for k, v in os.environ.items() if k not in {
            'OPENAI_API_KEY', 'TELEGRAM_BOT_TOKEN'}}
        result = subprocess.run([sys.executable, '-B', '-c', script],
                                capture_output=True, text=True, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_runtime_only_uses_injected_temporary_crm(self):
        import bot
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'memory.xml'
            env = {**ENV, 'APP_ENV': 'testing', 'CRM_MEMORY_PATH': str(path)}
            with (patch.dict(os.environ, env, clear=True),
                  patch('authorization._startup_authorization', None),
                  patch('app_config._excel_sync_startup', None),
                  patch('bot.load_settings', side_effect=read_settings),
                  patch.object(bot, 'crm'), patch.object(bot, 'TOKEN')):
                bot.initialize_runtime()
                self.assertEqual(bot.crm.xml_path, str(path.resolve()))
                self.assertEqual(bot.crm.list_clients(), [])

    def test_invalid_startup_does_not_initialize_crm_or_telegram(self):
        import bot
        with (patch('bot.load_settings', side_effect=ConfigurationError('missing config')),
              patch('bot.ClientManager') as crm,
              patch('bot.ApplicationBuilder') as builder):
            with self.assertRaises(ConfigurationError):
                bot.main()
            crm.assert_not_called()
            builder.assert_not_called()

    def test_clients_initialize_lazily(self):
        import bot, ai_parser
        with (patch.dict(os.environ, {'OPENAI_API_KEY': 'synthetic'}, clear=True),
              patch.object(bot, 'openai_client', None),
              patch.object(ai_parser, 'client', None),
              patch('bot.OpenAI') as bot_client, patch('ai_parser.OpenAI') as parser_client):
            bot.get_openai_client()
            bot.get_openai_client()
            ai_parser.get_client()
            ai_parser.get_client()
            bot_client.assert_called_once()
            parser_client.assert_called_once()

    def test_debug_logs_drop_payloads_and_error_logs_drop_exceptions(self):
        import bot, utils
        output = io.StringIO()
        with patch.object(utils, 'DEBUG', True), contextlib.redirect_stdout(output):
            utils.debug('Event received', 'private-customer', 'secret-token')
        self.assertNotIn('private-customer', output.getvalue())
        self.assertNotIn('secret-token', output.getvalue())
        with self.assertLogs('bot', level='ERROR') as logs:
            asyncio.run(bot.handle_application_error(None,
                SimpleNamespace(error=RuntimeError('secret-token'))))
        self.assertNotIn('secret-token', '\n'.join(logs.output))
