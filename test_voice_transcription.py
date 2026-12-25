"""Offline verification of the STT boundary and provider request shape."""
import asyncio
from email import policy
from email.parser import BytesParser
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import httpx
from openai import AsyncOpenAI

import voice_transcription as stt


def result(text, languages=None):
    extra = {} if languages is None else {'languages': languages}
    return SimpleNamespace(text=text, model_extra=extra)


ZH = [{'code': 'zh'}]
EN = [{'code': 'en'}]


class TranscriptPolicyTest(unittest.TestCase):
    def test_validation_matrix(self):
        cases = (
            ('查找客户李明 123', ZH, stt.Outcome.ACCEPTED),
            ('查找客戶王小美。', ZH, stt.Outcome.ACCEPTED),
            ('Show José, 24 Main St.', EN, stt.Outcome.ACCEPTED),
            ('Show Jose\u0301', EN, stt.Outcome.ACCEPTED),
            ('删除客户 Alex Chen', ZH + EN, stt.Outcome.ACCEPTED),
            ('删除客户 Alex Chen', ZH, stt.Outcome.ACCEPTED),
            ('123－４５６', EN, stt.Outcome.ACCEPTED),
            ('ลูกค้า', [{'code': 'th'}], stt.Outcome.UNSUPPORTED),
            ('ลบ客户 Alex Chen', ZH + EN, stt.Outcome.UNSUPPORTED),
            ('Show clients', [{'code': 'en'}, {'code': 'fr'}], stt.Outcome.UNSUPPORTED),
            ('查找客戶', EN, stt.Outcome.INDETERMINATE),
            ('Show clients', ZH, stt.Outcome.INDETERMINATE),
            ('John Smith', None, stt.Outcome.INDETERMINATE),
            ('Show clients', [], stt.Outcome.INDETERMINATE),
            ('Show clients', 'en', stt.Outcome.MALFORMED),
            ('Show clients', [{}], stt.Outcome.MALFORMED),
            ('Show clients', [{'code': 7}], stt.Outcome.MALFORMED),
            (' …？！ ', EN, stt.Outcome.EMPTY),
            ('', ZH, stt.Outcome.EMPTY),
            ('Alex\u202e Chen', EN, stt.Outcome.MALFORMED),
            ('Alex\nChen', EN, stt.Outcome.MALFORMED),
            (99, EN, stt.Outcome.MALFORMED),
        )
        for text, languages, expected in cases:
            with self.subTest(text=text, languages=languages):
                self.assertIs(stt.validate_transcript(result(text, languages)), expected)
        self.assertIs(stt.validate_transcript({'text': 'test'}), stt.Outcome.MALFORMED)
        self.assertIs(stt.validate_transcript(result(' 2 ')), stt.Outcome.INDETERMINATE)
        self.assertIs(stt.validate_transcript(result(' 2 '), allow_tour_number=True), stt.Outcome.ACCEPTED)
        self.assertIs(stt.validate_transcript(result('2', [{'code': 'th'}]), allow_tour_number=True),
                      stt.Outcome.UNSUPPORTED)

    def test_voice_metadata_checks_duration_and_reported_size(self):
        stt.check_voice_metadata(SimpleNamespace(duration=120, file_size=stt.MAX_AUDIO_BYTES))
        stt.check_voice_metadata(SimpleNamespace(duration=1, file_size=None))
        for duration, size in ((121, 10), (0, 10), (None, 10), (True, 10), (1, 0),
                               (1, stt.MAX_AUDIO_BYTES + 1), (1, '10')):
            with self.subTest(duration=duration, size=size), self.assertRaises(stt.VoiceAudioRejected):
                stt.check_voice_metadata(SimpleNamespace(duration=duration, file_size=size))


class TranscriptionAdapterTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'voice.ogg'
        self.path.write_bytes(b'synthetic audio bytes')

    async def transcribe(self):
        return await stt.transcribe_file(self.path, api_key='synthetic-key', model='gpt-transcribe')

    def mock_client(self, handler):
        client = AsyncOpenAI(api_key='synthetic-key', max_retries=0,
                             http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
        factory = self.enterContext(patch.object(stt, 'AsyncOpenAI', return_value=client))
        return client, factory

    async def test_sdk_serialization_reopens_file_and_keeps_mixed_transcript(self):
        requests = []

        async def respond(request):
            raw = await request.aread()
            header = f"Content-Type: {request.headers['content-type']}\r\n\r\n".encode()
            parts = BytesParser(policy=policy.default).parsebytes(header + raw)
            fields = []
            for part in parts.iter_parts():
                field = part.get_param('name', header='content-disposition')
                fields.append((field, part.get_payload(decode=True)))
            requests.append(fields)
            if len(requests) == 1:
                return httpx.Response(200, json={'text': '   ', 'languages': []})
            return httpx.Response(200, json={'text': ' 查找客戶 José ', 'languages': ZH + EN})

        client, factory = self.mock_client(respond)
        self.assertEqual(await self.transcribe(), ' 查找客戶 José ')
        factory.assert_called_once_with(api_key='synthetic-key', max_retries=0)
        self.assertTrue(client.is_closed())
        self.assertEqual(len(requests), 2)
        for fields in requests:
            self.assertIn(('file', b'synthetic audio bytes'), fields)
            self.assertIn(('model', b'gpt-transcribe'), fields)
            self.assertIn(('response_format', b'json'), fields)
            self.assertIn(('prompt', stt.STT_PROMPT.encode()), fields)
            self.assertEqual([value for name, value in fields if name == 'languages[]'], [b'zh', b'en'])
            self.assertNotIn('language', [name for name, _ in fields])

    async def test_retry_policy_for_transient_permanent_unsupported_and_indeterminate(self):
        cases = (
            (503, {}, {}, 2, stt.Outcome.UNAVAILABLE),
            (401, {}, {}, 1, stt.Outcome.UNAVAILABLE),
            (400, {}, {}, 1, stt.Outcome.UNAVAILABLE),
            (429, {'retry-after': '60'}, {}, 1, stt.Outcome.UNAVAILABLE),
            (429, {'retry-after-ms': '0'}, {}, 2, stt.Outcome.UNAVAILABLE),
            (200, {}, {'text': 'ลูกค้า', 'languages': ZH}, 1, stt.Outcome.UNSUPPORTED),
            (200, {}, {'text': 'John Smith'}, 2, stt.Outcome.INDETERMINATE),
            (200, {}, {'text': '，。'}, 2, stt.Outcome.EMPTY),
            (200, {}, {'text': 'John Smith', 'languages': None}, 1, stt.Outcome.MALFORMED),
        )
        for status, headers, body, expected_attempts, outcome in cases:
            with self.subTest(status=status, headers=headers, body=body):
                respond = AsyncMock(side_effect=lambda request: httpx.Response(status, headers=headers, json=body))
                client = AsyncOpenAI(api_key='synthetic-key', max_retries=0,
                                     http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)))
                with patch.object(stt, 'AsyncOpenAI', return_value=client):
                    with self.assertRaises(stt.TranscriptionRejected) as caught:
                        await self.transcribe()
                self.assertIs(caught.exception.outcome, outcome)
                self.assertEqual(respond.await_count, expected_attempts)
                self.assertTrue(client.is_closed())

    async def test_connection_error_retries_once(self):
        respond = AsyncMock(side_effect=httpx.ConnectError('synthetic-private-message'))
        client, _ = self.mock_client(respond)
        with self.assertRaises(stt.TranscriptionRejected) as caught:
            await self.transcribe()
        self.assertIs(caught.exception.outcome, stt.Outcome.UNAVAILABLE)
        self.assertEqual(respond.await_count, 2)
        self.assertTrue(client.is_closed())

    async def test_total_deadline_exhaustion_closes_client_and_does_not_retry(self):
        waiting = asyncio.Event()
        respond = AsyncMock(side_effect=waiting.wait)

        async def stall(request):
            await respond()

        client, _ = self.mock_client(stall)
        with (patch.object(stt, 'TOTAL_TIMEOUT', 0.03),
              self.assertRaises(stt.TranscriptionRejected) as caught):
            await self.transcribe()
        self.assertIs(caught.exception.outcome, stt.Outcome.UNAVAILABLE)
        respond.assert_awaited_once()
        self.assertTrue(client.is_closed())

    async def test_cancellation_propagates_and_closes_client(self):
        entered = asyncio.Event()

        async def stall(request):
            entered.set()
            await asyncio.Future()

        client, _ = self.mock_client(stall)
        task = asyncio.create_task(self.transcribe())
        await asyncio.wait_for(entered.wait(), 2)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(client.is_closed())

    async def test_stalled_entry_expires_and_attempts_close(self):
        close = AsyncMock()

        class StalledEntry:
            async def __aenter__(self):
                await asyncio.Future()

        sdk = StalledEntry()
        sdk.close = close
        with (patch.object(stt, 'AsyncOpenAI', return_value=sdk),
              patch.object(stt, 'TOTAL_TIMEOUT', 0.03),
              self.assertRaises(stt.TranscriptionRejected) as caught):
            await asyncio.wait_for(self.transcribe(), 2)
        self.assertIs(caught.exception.outcome, stt.Outcome.UNAVAILABLE)
        close.assert_awaited_once()

    async def test_stalled_shutdown_discards_accepted_transcript(self):
        sdk = self.stalled_shutdown(asyncio.Event())
        with (patch.object(stt, 'AsyncOpenAI', return_value=sdk),
              patch.object(stt, 'TOTAL_TIMEOUT', 0.03),
              self.assertRaises(stt.TranscriptionRejected) as caught):
            await asyncio.wait_for(self.transcribe(), 2)
        self.assertIs(caught.exception.outcome, stt.Outcome.UNAVAILABLE)
        sdk.close.assert_awaited_once()

    async def test_cancellation_during_shutdown_discards_accepted_transcript(self):
        closing = asyncio.Event()
        sdk = self.stalled_shutdown(closing)
        with patch.object(stt, 'AsyncOpenAI', return_value=sdk):
            task = asyncio.create_task(self.transcribe())
            await asyncio.wait_for(closing.wait(), 2)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, 2)
        sdk.close.assert_awaited_once()

    async def test_provider_cancellation_bounds_stalled_cleanup(self):
        requesting = asyncio.Event()
        closing = asyncio.Event()
        sdk = self.stalled_shutdown(closing)

        async def provider(**kwargs):
            requesting.set()
            await asyncio.Future()

        sdk.audio.transcriptions.create.side_effect = provider
        with (patch.object(stt, 'AsyncOpenAI', return_value=sdk),
              patch.object(stt, 'TOTAL_TIMEOUT', 0.05)):
            task = asyncio.create_task(self.transcribe())
            await asyncio.wait_for(requesting.wait(), 2)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, 2)
        self.assertTrue(closing.is_set())
        sdk.close.assert_awaited_once()

    def stalled_shutdown(self, closing):
        async def close():
            closing.set()
            await asyncio.Future()

        create = AsyncMock(return_value=result('List clients', EN))
        sdk = SimpleNamespace(audio=SimpleNamespace(transcriptions=SimpleNamespace(create=create)),
                              close=AsyncMock(side_effect=close))
        sdk.__aenter__ = AsyncMock(return_value=sdk)
        return sdk


class VoiceDownloadTest(unittest.IsolatedAsyncioTestCase):
    async def test_stream_caps_actual_bytes_and_closes_transport(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = directory / 'voice.ogg'
        base = 'https://api.telegram.org/file/botsynthetic'
        bot = SimpleNamespace(base_file_url=base)
        file = SimpleNamespace(file_path=base + '/voice/file.ogg', file_size=None)

        class Stream(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b'a' * (64 * 1024)
                yield b'b' * (64 * 1024)
                self.fail_third_chunk()

            def fail_third_chunk(self):
                raise AssertionError('Download continued after crossing limit')

        client = httpx.AsyncClient(transport=httpx.MockTransport(
            lambda request: httpx.Response(200, stream=Stream())))
        with (patch.object(stt.httpx, 'AsyncClient', return_value=client),
              patch.object(stt, 'MAX_AUDIO_BYTES', 64 * 1024),
              self.assertRaises(stt.VoiceAudioRejected)):
            await stt.download_voice_file(bot, file, path)
        self.assertEqual(path.stat().st_size, 64 * 1024)
        self.assertTrue(client.is_closed)

    async def test_untrusted_download_destination_is_rejected_before_network(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        bot = SimpleNamespace(base_file_url='https://api.telegram.org/file/botsynthetic')
        file = SimpleNamespace(file_path='https://example.invalid/file/botsynthetic/audio.ogg', file_size=1)
        with (patch.object(stt.httpx, 'AsyncClient') as client,
              self.assertRaises(stt.VoiceAudioRejected)):
            await stt.download_voice_file(bot, file, directory / 'voice.ogg')
        client.assert_not_called()
