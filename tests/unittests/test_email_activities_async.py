import asyncio
from copy import deepcopy
import importlib
import json
import os
import shutil
import ssl
import subprocess
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import MagicMock, patch

import aiohttp
import requests
from aiohttp import web
from singer.catalog import Catalog, CatalogEntry, Schema

from tap_activecampaign.client import ActiveCampaignClient, AsyncActiveCampaignClient, RateLimiter
from tap_activecampaign.exceptions import (
    ActiveCampaignError,
    EmailActivitiesConflictError,
    ActiveCampaignNotFoundError,
    ActiveCampaignUnprocessableEntityError,
    Server5xxError,
)
from tap_activecampaign.schema import get_schemas
from tap_activecampaign.streams import EmailActivities, MAX_WORKERS
from tap_activecampaign.sync import sync as sync_tap

START_DATE = '2025-01-01T00:00:00Z'


def _catalog():
    schemas, field_metadata = get_schemas()
    mdata = field_metadata['email_activities']
    for entry in mdata:
        entry['metadata']['selected'] = True
    return Catalog([CatalogEntry(
        stream='email_activities', tap_stream_id='email_activities', key_properties=['id'],
        schema=Schema.from_dict(schemas['email_activities']), metadata=mdata)])


class FakeApi:
    """Contacts by keyset, emails per contact, optional latency and failures; served sync or async."""

    def __init__(self, contact_ids, emails_per_contact=2, latency=0.0, not_found=(), fail=None,
                 repeat_pages=(), contacts_fail_after=None):
        self.contact_ids = list(contact_ids)
        self.emails_per_contact = emails_per_contact
        self.latency = latency
        self.not_found = set(not_found)
        self.fail = fail or {}
        self.repeat_pages = set(repeat_pages)  # contacts whose every page repeats the first one
        self.contacts_fail_after = contacts_fail_after
        self.calls = []
        self.sync_calls = []
        self.in_flight = 0
        self.max_in_flight = 0
        self._lock = threading.Lock()

    def _respond(self, path, params):
        if path == 'contacts':
            last = int(params.split('id_greater=')[1])
            if self.contacts_fail_after is not None and last >= self.contacts_fail_after:
                return {'unexpected': True}
            page = [c for c in self.contact_ids if c > last][:100]
            return {'contacts': [{'id': str(c)} for c in page], 'meta': {'total': str(len(self.contact_ids))}}
        contact = int(params.split('filters[subscriberid]=')[1])
        if contact in self.fail:
            raise self.fail[contact]
        if contact in self.not_found:
            raise ActiveCampaignNotFoundError('404')
        offset = int(params.split('offset=')[1].split('&')[0])
        if contact in self.repeat_pages:
            offset = 0
        rows = [{'id': str(contact * 1000 + i), 'subscriberid': str(contact),
                 'tstamp': '2026-06-15T05:11:33-05:00'} for i in range(self.emails_per_contact)]
        return {'emailActivities': rows[offset:offset + 100], 'meta': {'total': str(len(rows))}}

    def _enter(self, path, params):
        with self._lock:
            self.calls.append((path, params))
            self.in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self.in_flight)

    def _exit(self):
        with self._lock:
            self.in_flight -= 1

    def get(self, path, params=None, endpoint=None, **kwargs):
        self._enter(path, params)
        self.sync_calls.append((path, params))
        try:
            time.sleep(self.latency)
            return self._respond(path, params)
        finally:
            self._exit()

    async def get_async(self, path, params=None, endpoint=None, **kwargs):
        self._enter(path, params)
        try:
            await asyncio.sleep(self.latency)
            return self._respond(path, params)
        finally:
            self._exit()

    def email_calls(self):
        return [p for path, p in self.calls if path == 'emailActivities']


class FakeAsyncClient:

    def __init__(self, api):
        self.api = api
        self.closed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        self.closed = True

    async def get(self, path, params=None, endpoint=None, **kwargs):
        return await self.api.get_async(path, params=params, endpoint=endpoint)


def _client(api):
    client = MagicMock()
    client.base_url = 'https://example.api-us1.com/api/3/'
    client.get.side_effect = api.get
    client.async_client.side_effect = lambda max_connections: FakeAsyncClient(api)
    return client


def _run(api, workers=None):
    stream = EmailActivities(_client(api))
    written = []
    with patch('singer.messages.write_record', side_effect=lambda s, r, **kw: written.append(int(r['id']))), \
            patch('singer.write_state'):
        total = stream.sync_for_all_contacts(_catalog(), {}, START_DATE, workers=workers)
    return total, written


class TestAsyncContactRequests(unittest.TestCase):

    def test_invalid_contact_ids_fail_before_any_activity_request(self):
        invalid_ids = ('1&filters[x]=y', ' 1', '-1', '1.5', '١', '', None, True, 0)
        for workers in (1, 4):
            for invalid_id in invalid_ids:
                for position in (0, 1):
                    with self.subTest(workers=workers, invalid_id=invalid_id, position=position):
                        contacts = [{'id': '1'}, {'id': '2'}]
                        contacts[position]['id'] = invalid_id
                        api = FakeApi([])
                        with patch.object(api, '_respond', return_value={'contacts': contacts}):
                            with self.assertRaisesRegex(RuntimeError, 'Invalid contact ID'):
                                _run(api, workers=workers)
                        self.assertEqual(api.email_calls(), [])

    def test_valid_contact_ids_accept_integer_and_digit_string(self):
        self.assertEqual(
            EmailActivities._ids_from_contacts_page({'contacts': [{'id': 1}, {'id': '2'}]}, 0),
            [1, '2'])

    def test_out_of_order_or_repeated_contact_ids_fail_before_checkpointing(self):
        for ids in ([2, 1, 3], [1, 1, 2]):
            for workers in (1, 2):
                with self.subTest(ids=ids, workers=workers):
                    with patch('singer.messages.write_record'), patch('singer.write_state'):
                        with self.assertRaisesRegex(RuntimeError, 'strictly increasing'):
                            EmailActivities(_client(FakeApi(ids))).sync_for_all_contacts(
                                _catalog(), {}, START_DATE, workers=workers)

    def test_interrupted_sync_resumes_at_completed_contact_and_next_run_scans_all(self):
        for workers in (1, 2):
            with self.subTest(workers=workers):
                api = FakeApi([1, 2, 3], emails_per_contact=101)
                state = {}
                snapshots = []
                written = []
                original_sync = api.get
                original_async = api.get_async
                checkpoint = threading.Event()

                def write_state(value):
                    snapshots.append((deepcopy(value), set(written)))
                    if value.get('email_activities_progress', {}).get('last_completed_contact_id') == 2:
                        checkpoint.set()

                def fail_sync(path, params=None, **kwargs):
                    if path == 'emailActivities' and params == 'offset=100&limit=100&filters[subscriberid]=3':
                        raise RuntimeError('interrupted')
                    return original_sync(path, params=params, **kwargs)

                async def fail_async(path, params=None, **kwargs):
                    if path == 'emailActivities' and params == 'offset=100&limit=100&filters[subscriberid]=3':
                        await asyncio.wait_for(asyncio.to_thread(checkpoint.wait, 5), timeout=6)
                        raise RuntimeError('interrupted')
                    return await original_async(path, params=params, **kwargs)

                api.get, api.get_async = fail_sync, fail_async
                with patch('tap_activecampaign.streams.EMAIL_ACTIVITIES_CHECKPOINT_INTERVAL', 2), \
                        patch('singer.write_state', side_effect=write_state), \
                        patch('singer.messages.write_record',
                              side_effect=lambda s, r, **kw: written.append(int(r['id']))):
                    with self.assertRaisesRegex(RuntimeError, 'interrupted'):
                        EmailActivities(_client(api)).sync_for_all_contacts(
                            _catalog(), state, START_DATE, workers=workers)
                    self.assertEqual(state['email_activities_progress'], {'last_completed_contact_id': 2})
                    self.assertTrue(all(i in written for i in range(1000, 1101)))
                    self.assertTrue(all(i in written for i in range(2000, 2101)))
                    self.assertTrue(snapshots)
                    checkpoint_records = next(records for snapshot, records in snapshots
                                              if snapshot.get('email_activities_progress', {}).get(
                                                  'last_completed_contact_id') == 2)
                    self.assertTrue(set(range(1000, 1101)).issubset(checkpoint_records))
                    self.assertTrue(set(range(2000, 2101)).issubset(checkpoint_records))

                    resume = FakeApi([1, 2, 3], emails_per_contact=101)
                    resumed_records = []
                    with patch('singer.messages.write_record',
                               side_effect=lambda s, r, **kw: resumed_records.append(int(r['id']))):
                        total = EmailActivities(_client(resume)).sync_for_all_contacts(
                            _catalog(), state, START_DATE, workers=workers)
                    self.assertEqual(total, 101)
                    self.assertEqual(resumed_records, list(range(3000, 3101)))
                    self.assertIn('id_greater=2', next(p for path, p in resume.calls if path == 'contacts'))
                    self.assertNotIn('email_activities_progress', state)
                    self.assertNotIn('email_activities_progress', snapshots[-1][0])

                    fresh = FakeApi([1, 2, 3])
                    EmailActivities(_client(fresh)).sync_for_all_contacts(
                        _catalog(), state, START_DATE, workers=workers)
                    self.assertEqual(len(fresh.email_calls()), 3)

    def test_async_checkpoint_does_not_pass_an_unfinished_contact(self):
        async def run():
            api = FakeApi([1, 2])
            original_get = api.get_async
            release = asyncio.Event()
            second_written = asyncio.Event()
            state = {}
            states = []
            loop = asyncio.get_running_loop()

            async def delay_first(path, params=None, **kwargs):
                if path == 'emailActivities' and params.endswith('subscriberid]=1'):
                    await release.wait()
                    raise RuntimeError('first contact failed')
                return await original_get(path, params=params, **kwargs)

            def write_record(_stream, record, **_kwargs):
                if record['subscriberid'] == 2:
                    loop.call_soon_threadsafe(second_written.set)

            api.get_async = delay_first
            with patch('tap_activecampaign.streams.EMAIL_ACTIVITIES_CHECKPOINT_INTERVAL', 1), \
                    patch('singer.messages.write_record', side_effect=write_record), \
                    patch('singer.write_state', side_effect=lambda value: states.append(deepcopy(value))):
                task = asyncio.create_task(EmailActivities(_client(api))._sync_all_contacts_async(
                    _catalog(), state, START_DATE))
                try:
                    await asyncio.wait_for(second_written.wait(), timeout=5)
                    await asyncio.sleep(0.05)
                    self.assertEqual(states, [])
                finally:
                    release.set()
                    with self.assertRaisesRegex(RuntimeError, 'first contact failed'):
                        await asyncio.wait_for(task, timeout=5)
            self.assertNotIn('email_activities_progress', state)

        asyncio.run(run())

    def test_async_checkpoint_window_is_bounded_behind_slow_contact(self):
        async def run():
            stream = EmailActivities(_client(FakeApi(range(1, 21))))
            stream.workers = 2
            release = asyncio.Event()
            later_finished = asyncio.Event()
            started = []
            state = {}
            checkpoints = []

            async def process(_client, _semaphore, _writer, contact_id, *_args):
                started.append(int(contact_id))
                if int(contact_id) == 1:
                    await release.wait()
                elif len(started) == 4:
                    later_finished.set()
                return 0

            with patch('tap_activecampaign.streams.EMAIL_ACTIVITIES_CHECKPOINT_INTERVAL', 2), \
                    patch.object(stream, '_sync_contact_async', side_effect=process), \
                    patch('singer.write_state', side_effect=lambda value: checkpoints.append(
                        value['email_activities_progress']['last_completed_contact_id'])):
                task = asyncio.create_task(stream._sync_all_contacts_async(
                    _catalog(), state, START_DATE))
                try:
                    await asyncio.wait_for(later_finished.wait(), timeout=5)
                    await asyncio.sleep(0.05)
                    self.assertEqual(started, [1, 2, 3, 4])
                    self.assertNotIn('email_activities_progress', state)
                finally:
                    release.set()
                    await asyncio.wait_for(task, timeout=5)
                self.assertEqual(started, list(range(1, 21)))
                self.assertEqual(checkpoints, list(range(2, 21, 2)))

        asyncio.run(run())

    def test_default_checkpoint_interval_writes_after_100_contacts(self):
        api = FakeApi(range(1, 102), emails_per_contact=0, fail={101: RuntimeError('interrupted')})
        state = {}
        with patch('singer.write_state'), patch('singer.messages.write_record'):
            with self.assertRaisesRegex(RuntimeError, 'interrupted'):
                EmailActivities(_client(api)).sync_for_all_contacts(
                    _catalog(), state, START_DATE, workers=1)
        self.assertEqual(state['email_activities_progress'], {'last_completed_contact_id': 100})

    def test_tap_resumes_from_checkpoint_without_checkpoint_configuration(self):
        state = {}
        config = {'start_date': START_DATE, 'email_activities_workers': 1}
        api = FakeApi(range(1, 102), emails_per_contact=0, fail={101: RuntimeError('interrupted')})
        with patch('singer.write_state'), patch('singer.messages.write_record'):
            with self.assertRaisesRegex(RuntimeError, 'interrupted'):
                sync_tap(_client(api), config, _catalog(), state)
            self.assertEqual(state['currently_syncing'], 'email_activities')
            self.assertEqual(state['email_activities_progress'], {'last_completed_contact_id': 100})

            resume = FakeApi(range(1, 102), emails_per_contact=0)
            sync_tap(_client(resume), config, _catalog(), state)
            self.assertEqual(len(resume.email_calls()), 1)
            self.assertTrue(resume.email_calls()[0].endswith('subscriberid]=101'))
            self.assertNotIn('email_activities_progress', state)
            self.assertNotIn('currently_syncing', state)

    def test_malformed_checkpoint_fails_before_output_or_requests(self):
        for progress in (None, {}, {'last_completed_contact_id': 0},
                         {'last_completed_contact_id': True}, {'last_completed_contact_id': '2'}):
            with self.subTest(progress=progress):
                client = _client(FakeApi([1]))
                with patch('singer.write_schema') as schema:
                    with self.assertRaisesRegex(ValueError, 'Invalid email_activities checkpoint'):
                        EmailActivities(client).sync_for_all_contacts(
                            _catalog(), {'email_activities_progress': progress}, START_DATE)
                schema.assert_not_called()
                client.get.assert_not_called()
                client.async_client.assert_not_called()

    def test_invalid_state_is_rejected_before_sync_emits_state(self):
        state = {'currently_syncing': 'email_activities',
                 'email_activities_progress': {'last_completed_contact_id': '2'}}
        with patch('singer.write_state') as write_state:
            with self.assertRaisesRegex(ValueError, 'Invalid email_activities checkpoint'):
                sync_tap(MagicMock(), {}, _catalog(), state)
        write_state.assert_not_called()

    def test_same_records_as_one_worker(self):
        ids = range(1, 251)
        total_1, written_1 = _run(FakeApi(ids), workers=1)
        total_4, written_4 = _run(FakeApi(ids), workers=4)

        self.assertCountEqual(written_4, written_1)
        self.assertEqual(total_4, total_1)
        self.assertEqual(total_4, 500)

    def test_default_uses_two_async_workers_and_one_worker_remains_sequential(self):
        for workers in (None, '', 1):
            with self.subTest(workers=workers):
                api = FakeApi(range(1, 21))
                client = _client(api)
                with patch('singer.messages.write_record'), patch('singer.write_state'):
                    total = EmailActivities(client).sync_for_all_contacts(
                        _catalog(), {}, START_DATE, workers=workers)
                self.assertEqual(total, 40)
                if workers == 1:
                    client.async_client.assert_not_called()
                    self.assertEqual(len(api.sync_calls), len(api.calls))
                else:
                    client.async_client.assert_called_once_with(2)
                    self.assertEqual(api.sync_calls, [])

    def test_all_activity_pages_use_the_async_client(self):
        api = FakeApi([1, 2, 3], emails_per_contact=230)
        _run(api, workers=4)
        self.assertEqual(api.sync_calls, [])
        for contact in (1, 2, 3):
            self.assertEqual(
                [params for params in api.email_calls()
                 if params.endswith('filters[subscriberid]=%s' % contact)],
                ['offset={}&limit=100&filters[subscriberid]={}'.format(offset, contact)
                 for offset in (0, 100, 200)])

    def test_prefetch_does_not_buffer_all_pages_before_processing(self):
        api = FakeApi(range(1, 31), emails_per_contact=230)
        stream = EmailActivities(_client(api))
        process_records = EmailActivities.process_records
        processed = []

        def process_page(contact_stream, **kwargs):
            self.assertLessEqual(len(api.email_calls()) - len(processed), stream.workers * 2)
            processed.append(kwargs['parent_id'])
            return process_records(contact_stream, **kwargs)

        with patch.object(EmailActivities, 'process_records', new=process_page), \
                patch('singer.messages.write_record'), patch('singer.write_state'):
            total = stream.sync_for_all_contacts(_catalog(), {}, START_DATE, workers=4)

        self.assertEqual(total, 30 * 230)
        self.assertCountEqual(processed, [str(contact) for contact in range(1, 31) for _ in range(3)])

    def test_slow_later_page_does_not_block_other_contacts_or_fill_buffer(self):
        async def run():
            api = FakeApi(range(1, 31), emails_per_contact=230)
            original_get = api.get_async
            release = asyncio.Event()
            processed = []
            written = []
            stream = EmailActivities(_client(api))
            stream.workers = 4
            process_records = EmailActivities.process_records

            async def delayed_get(path, params=None, **kwargs):
                if path == 'emailActivities' and params == 'offset=100&limit=100&filters[subscriberid]=1':
                    await release.wait()
                return await original_get(path, params=params, **kwargs)

            def process_page(contact_stream, **kwargs):
                self.assertLessEqual(len(api.email_calls()) - len(processed), stream.workers * 2)
                processed.append(int(kwargs['parent_id']))
                if len(set(processed) - {1}) >= 10:
                    loop.call_soon_threadsafe(release.set)
                return process_records(contact_stream, **kwargs)

            api.get_async = delayed_get
            loop = asyncio.get_running_loop()
            with patch.object(EmailActivities, 'process_records', new=process_page), \
                    patch('singer.messages.write_record',
                          side_effect=lambda s, r, **kw: written.append(int(r['id']))), \
                    patch('singer.write_state'):
                total = await asyncio.wait_for(
                    stream._sync_all_contacts_async(_catalog(), {}, START_DATE), timeout=5)
            second_page = processed.index(1, processed.index(1) + 1)
            self.assertGreaterEqual(len(set(processed[:second_page]) - {1}), 10)
            self.assertCountEqual(processed, [contact for contact in range(1, 31) for _ in range(3)])
            self.assertEqual(total, 6900)
            self.assertEqual(len(set(written)), total)
            for contact in range(1, 31):
                self.assertEqual(
                    [record for record in written if record // 1000 == contact],
                    list(range(contact * 1000, contact * 1000 + 230)))

        asyncio.run(run())

    def test_slow_writer_bounds_fetched_pages_and_serializes_output(self):
        async def run():
            api = FakeApi(range(1, 31), emails_per_contact=230)
            stream = EmailActivities(_client(api))
            stream.workers = 4
            entered = asyncio.Event()
            release = threading.Event()
            calls = []
            loop = asyncio.get_running_loop()
            process_records = EmailActivities.process_records

            def blocked_writer(contact_stream, **kwargs):
                calls.append(kwargs['parent_id'])
                if len(calls) == 1:
                    loop.call_soon_threadsafe(entered.set)
                    if not release.wait(5):
                        raise RuntimeError('Writer was not released')
                return process_records(contact_stream, **kwargs)

            with patch.object(EmailActivities, 'process_records', new=blocked_writer), \
                    patch('singer.messages.write_record'), patch('singer.write_state'):
                task = asyncio.create_task(stream._sync_all_contacts_async(_catalog(), {}, START_DATE))
                try:
                    await asyncio.wait_for(entered.wait(), timeout=5)
                    await asyncio.sleep(0.1)
                    self.assertLessEqual(len(api.email_calls()), stream.workers * 2)
                    self.assertEqual(len(calls), 1)
                finally:
                    release.set()
                    total = await asyncio.wait_for(task, timeout=5)
                self.assertEqual(total, 6900)

        asyncio.run(run())

    def test_later_page_failure_is_not_skipped(self):
        api = FakeApi([1, 2, 3], emails_per_contact=230)
        original_get = api.get_async

        async def fail_later(path, params=None, **kwargs):
            if params == 'offset=100&limit=100&filters[subscriberid]=2':
                raise RuntimeError('Later page failed')
            return await original_get(path, params=params, **kwargs)

        api.get_async = fail_later
        with self.assertRaisesRegex(RuntimeError, 'Later page failed'):
            _run(api, workers=4)
        self.assertNotIn('offset=200&limit=100&filters[subscriberid]=2', api.email_calls())
        self.assertEqual(api.sync_calls, [])

    def test_cancellation_waits_for_active_writer_before_closing_client(self):
        async def run():
            api = FakeApi(range(1, 21), emails_per_contact=230)
            client = _client(api)
            async_client = FakeAsyncClient(api)
            client.async_client.side_effect = None
            client.async_client.return_value = async_client
            stream = EmailActivities(client)
            stream.workers = 4
            entered = asyncio.Event()
            release = threading.Event()
            loop = asyncio.get_running_loop()
            process_records = EmailActivities.process_records

            def blocked_writer(contact_stream, **kwargs):
                loop.call_soon_threadsafe(entered.set)
                if not release.wait(5):
                    raise RuntimeError('Writer was not released')
                return process_records(contact_stream, **kwargs)

            with patch.object(EmailActivities, 'process_records', new=blocked_writer), \
                    patch('singer.messages.write_record') as write, patch('singer.write_state'):
                task = asyncio.create_task(stream._sync_all_contacts_async(_catalog(), {}, START_DATE))
                try:
                    await asyncio.wait_for(entered.wait(), timeout=5)
                    task.cancel()
                    await asyncio.sleep(0.05)
                    self.assertFalse(task.done())
                    self.assertFalse(async_client.closed)
                finally:
                    release.set()
                    with self.assertRaises(asyncio.CancelledError):
                        await task
                self.assertTrue(async_client.closed)
                written = write.call_count
                await asyncio.sleep(0.05)
                self.assertEqual(write.call_count, written)

        asyncio.run(run())

    def test_every_contact_is_requested_exactly_once(self):
        api = FakeApi(range(1, 251))
        _run(api, workers=4)

        calls = api.email_calls()
        self.assertEqual(len(calls), 250)
        self.assertEqual(len(set(calls)), 250)

    def test_requests_overlap_only_up_to_the_worker_count(self):
        api = FakeApi(range(1, 61), latency=0.02)
        _run(api, workers=4)
        self.assertGreater(api.max_in_flight, 1)
        self.assertLessEqual(api.max_in_flight, 4)

        api = FakeApi(range(1, 21), latency=0.01)
        _run(api, workers=1)
        self.assertEqual(api.max_in_flight, 1)

    def test_workers_are_capped(self):
        api = FakeApi(range(1, 31), latency=0.01)
        _run(api, workers=500)
        self.assertLessEqual(api.max_in_flight, MAX_WORKERS)

    def test_invalid_workers_fail_before_requests_or_output(self):
        for workers in ('many', '2.5', [], {}, 2.5, True):
            with self.subTest(workers=workers):
                client = _client(FakeApi([1]))
                stream = EmailActivities(client)
                with patch.object(stream, 'write_schema') as write_schema:
                    with self.assertRaisesRegex(ValueError, 'email_activities_workers must be an integer'):
                        stream.sync_for_all_contacts(_catalog(), {}, START_DATE, workers=workers)
                client.get.assert_not_called()
                client.async_client.assert_not_called()
                write_schema.assert_not_called()

    def test_prefetch_params_match_real_sync_with_static_params(self):
        api = FakeApi([7])
        client = _client(api)
        stream = EmailActivities(client)
        stream.params = {'orders[id]': 'ASC'}
        with patch('singer.messages.write_record'), patch('singer.write_state'):
            stream._sync_contact(_catalog(), {}, START_DATE, '7', client)
        self.assertEqual(api.email_calls(), [stream._page_params('7', 0)])

    def test_sync_passes_worker_configuration_to_email_activities(self):
        client = MagicMock()
        catalog = _catalog()
        state = {}
        with patch.object(importlib.import_module('tap_activecampaign.sync'), 'EmailActivities') as stream, \
                patch('singer.write_state'):
            sync_tap(client, {'start_date': START_DATE, 'email_activities_workers': '3'}, catalog, state)
        stream.assert_called_once_with(client)
        stream.return_value.sync_for_all_contacts.assert_called_once_with(
            catalog, state, START_DATE, workers='3')
        self.assertNotIn('currently_syncing', state)

    def test_resumed_email_activities_runs_before_other_streams(self):
        sync_module = importlib.import_module('tap_activecampaign.sync')
        catalog = MagicMock()
        catalog.get_selected_streams.return_value = [
            MagicMock(stream='contacts'), MagicMock(stream='email_activities')]
        state = {'currently_syncing': 'email_activities',
                 'email_activities_progress': {'last_completed_contact_id': 100}}
        order = []

        def resume(*_args, **kwargs):
            self.assertNotIn('checkpointing', kwargs)
            self.assertEqual(state['email_activities_progress']['last_completed_contact_id'], 100)
            order.append('email_activities')
            del state['email_activities_progress']
            return 0

        other = MagicMock()
        other.sync.side_effect = lambda **_kwargs: order.append('contacts') or 0
        email = MagicMock()
        email.sync_for_all_contacts.side_effect = resume
        with patch.object(sync_module, 'EmailActivities', return_value=email), \
                patch.dict(sync_module.STREAMS, {'contacts': lambda _client: other}), \
                patch('singer.write_state'):
            sync_module.sync(MagicMock(), {'start_date': START_DATE}, catalog, state)
        self.assertEqual(order, ['email_activities', 'contacts'])
        email.sync_for_all_contacts.assert_called_once()

    def test_stale_checkpoint_is_discarded(self):
        sync_module = importlib.import_module('tap_activecampaign.sync')
        for currently, selected in ((None, ['email_activities']), ('email_activities', [])):
            with self.subTest(currently=currently, selected=selected):
                catalog = MagicMock()
                catalog.get_selected_streams.return_value = [MagicMock(stream=s) for s in selected]
                state = {'currently_syncing': currently,
                         'email_activities_progress': {'last_completed_contact_id': 100}}
                email = MagicMock()
                with patch.object(sync_module, 'EmailActivities', return_value=email), patch('singer.write_state'):
                    sync_module.sync(MagicMock(), {'start_date': START_DATE}, catalog, state)
                self.assertNotIn('email_activities_progress', state)

    def test_contact_with_more_than_one_page_is_paged_in_order(self):
        api = FakeApi([1, 2, 3], emails_per_contact=230)
        _, written = _run(api, workers=4)

        self.assertEqual(len(written), 690)
        self.assertEqual(len(set(written)), 690)
        for contact in (1, 2, 3):
            contact_records = [record for record in written if record // 1000 == contact]
            self.assertEqual(contact_records, sorted(contact_records))
        self.assertEqual(len([p for p in api.email_calls() if 'filters[subscriberid]=2' in p]), 3)

    def test_exactly_full_last_page_requests_one_empty_page(self):
        api = FakeApi([1, 2], emails_per_contact=200)
        _, written = _run(api, workers=4)
        self.assertEqual(len(written), 400)
        self.assertEqual(len([p for p in api.email_calls() if 'filters[subscriberid]=1' in p]), 3)

    def test_repeated_page_stops_prefetching_and_raises(self):
        api = FakeApi(range(1, 6), emails_per_contact=150, repeat_pages={3})
        written = []
        stream = EmailActivities(_client(api))
        with patch('singer.messages.write_record', side_effect=lambda s, r, **kw: written.append(int(r['id']))), \
                patch('singer.write_state'):
            with self.assertRaisesRegex(RuntimeError, 'no new records'):
                stream.sync_for_all_contacts(_catalog(), {}, START_DATE, workers=4)

        self.assertEqual(len([p for p in api.email_calls() if 'filters[subscriberid]=3' in p]), 2)
        self.assertEqual(len([w for w in written if w // 1000 == 3]), 100)

    def test_deleted_contact_is_skipped_and_others_still_written(self):
        api = FakeApi(range(1, 21), not_found={5})
        _, written = _run(api, workers=4)

        self.assertEqual(len(written), 38)
        self.assertFalse(any(w // 1000 == 5 for w in written))

    def test_contact_error_is_raised_and_client_restored(self):
        api = FakeApi(range(1, 21), fail={7: RuntimeError('boom')})
        written = []
        client = _client(api)
        stream = EmailActivities(client)

        with patch('singer.messages.write_record', side_effect=lambda s, r, **kw: written.append(int(r['id']))), \
                patch('singer.write_state'):
            with self.assertRaisesRegex(RuntimeError, 'boom'):
                stream.sync_for_all_contacts(_catalog(), {}, START_DATE, workers=4)

        self.assertFalse(any(w // 1000 == 7 for w in written))
        self.assertIs(stream.client, client)

    def test_malformed_contacts_page_is_raised_after_earlier_contacts_were_written(self):
        api = FakeApi(range(1, 151), contacts_fail_after=1)
        written = []
        stream = EmailActivities(_client(api))
        with patch('singer.messages.write_record', side_effect=lambda s, r, **kw: written.append(int(r['id']))), \
                patch('singer.write_state'):
            with self.assertRaisesRegex(RuntimeError, 'Malformed contacts response'):
                stream.sync_for_all_contacts(_catalog(), {}, START_DATE, workers=4)

        self.assertEqual({w // 1000 for w in written}, set(range(1, 101)))

    def test_all_contacts_are_requested_with_the_same_query_as_before(self):
        api = FakeApi(range(1, 4))
        _run(api, workers=4)
        self.assertEqual(
            sorted(api.email_calls()),
            ['offset=0&limit=100&filters[subscriberid]=%d' % i for i in (1, 2, 3)])


class TestAsyncClient(unittest.TestCase):
    """AsyncActiveCampaignClient against a local aiohttp server."""

    def _serve(self, handler, coro_factory, timeout=30):
        async def main():
            app = web.Application()
            app.router.add_get('/api/3/{path}', handler)
            runner = web.AppRunner(app)
            await runner.setup()
            site = web.TCPSite(runner, '127.0.0.1', 0)
            await site.start()
            port = site._server.sockets[0].getsockname()[1]
            try:
                client = AsyncActiveCampaignClient('http://127.0.0.1:%d' % port, 'token', 'agent', timeout, 4)
                async with client:
                    return await coro_factory(client)
            finally:
                await runner.cleanup()
        return asyncio.run(main())

    def test_sends_headers_and_unencoded_brackets(self):
        seen = {}

        async def handler(request):
            seen['headers'] = request.headers
            seen['query'] = request.raw_path.split('?', 1)[1]
            return web.json_response({'emailActivities': []})

        result = self._serve(handler, lambda c: c.get(
            'emailActivities', params='offset=0&limit=100&filters[subscriberid]=7', endpoint='email_activities'))

        self.assertEqual(result, {'emailActivities': []})
        self.assertEqual(seen['query'], 'offset=0&limit=100&filters[subscriberid]=7')
        self.assertEqual(seen['headers']['Api-Token'], 'token')
        self.assertEqual(seen['headers']['User-Agent'], 'agent')
        self.assertEqual(seen['headers']['Accept'], 'application/json')

    def test_empty_body_is_an_empty_dict(self):
        async def handler(request):
            return web.Response(body=b'')
        self.assertEqual(self._serve(handler, lambda c: c.get('contacts')), {})

    def test_cross_origin_redirect_is_not_followed(self):
        received_tokens = []

        async def target(request):
            received_tokens.append(request.headers.get('Api-Token'))
            return web.json_response({'contacts': []})

        async def run(client):
            app = web.Application()
            app.router.add_get('/target', target)
            runner = web.AppRunner(app)
            await runner.setup()
            site = web.TCPSite(runner, '127.0.0.1', 0)
            await site.start()
            port = site._server.sockets[0].getsockname()[1]
            try:
                return await client.get('contacts', params='target_port=%s' % port)
            finally:
                await runner.cleanup()

        async def redirect(request):
            return web.Response(status=302, headers={
                'Location': 'http://127.0.0.1:%s/target' % request.query['target_port'],
            })

        with self.assertRaisesRegex(ActiveCampaignError, 'HTTP-error-code: 302'):
            self._serve(redirect, run)
        self.assertEqual(received_tokens, [])

    def test_invalid_json_does_not_log_response_content(self):
        body = b'{"api_token": "do-not-log-this", "incomplete":'

        async def handler(request):
            return web.Response(body=body)

        with patch('tap_activecampaign.client.LOGGER') as logger:
            with self.assertRaises(json.JSONDecodeError):
                self._serve(handler, lambda c: c.get('contacts'))
        self.assertNotIn('do-not-log-this', str(logger.error.call_args_list))
        logger.error.assert_called()

    def test_404_raises_not_found_without_retry(self):
        calls = []

        async def handler(request):
            calls.append(1)
            return web.json_response({'message': 'No Result found'}, status=404)

        with self.assertRaises(ActiveCampaignNotFoundError):
            self._serve(handler, lambda c: c.get('contacts'))
        self.assertEqual(len(calls), 1)

    def test_422_message_lists_error_titles(self):
        async def handler(request):
            return web.json_response({'errors': [{'title': 'a'}, {'title': 'b'}]}, status=422)

        with self.assertRaisesRegex(ActiveCampaignUnprocessableEntityError, 'HTTP-error-code: 422, Error: a b'):
            self._serve(handler, lambda c: c.get('contacts'))

    @patch('backoff._async.asyncio.sleep')
    def test_email_activities_conflict_retries_three_times_then_succeeds(self, _sleep):
        calls = []

        async def handler(_request):
            calls.append(1)
            if len(calls) <= 3:
                return web.json_response({'message': 'Conflict'}, status=409)
            return web.json_response({'emailActivities': [{'id': '1'}]})

        with patch('tap_activecampaign.client.REQUEST_LIMITER.wait_async'):
            result = self._serve(handler, lambda c: c.get('emailActivities'))
        self.assertEqual(result, {'emailActivities': [{'id': '1'}]})
        self.assertEqual(len(calls), 4)

    @patch('backoff._async.asyncio.sleep')
    def test_conflict_retry_limit_and_endpoint_scope(self, _sleep):
        for path, expected_calls in (('emailActivities', 4), ('contacts', 1)):
            with self.subTest(path=path):
                calls = []

                async def handler(_request):
                    calls.append(1)
                    return web.json_response({'message': 'Conflict'}, status=409)

                with patch('tap_activecampaign.client.REQUEST_LIMITER.wait_async'), \
                        self.assertRaisesRegex(ActiveCampaignError, 'HTTP-error-code: 409'):
                    self._serve(handler, lambda c: c.get(path))
                self.assertEqual(len(calls), expected_calls)

    @patch('backoff._async.asyncio.sleep')
    def test_429_and_5xx_are_retried(self, _sleep):
        statuses = [429, 503]

        async def handler(request):
            if statuses:
                return web.json_response({}, status=statuses.pop(0))
            return web.json_response({'ok': 1})

        self.assertEqual(self._serve(handler, lambda c: c.get('contacts')), {'ok': 1})
        self.assertEqual(statuses, [])

    @patch('backoff._async.asyncio.sleep')
    def test_total_timeout_is_retried(self, _sleep):
        calls = []

        async def handler(_request):
            calls.append(1)
            if len(calls) == 1:
                loop = asyncio.get_running_loop()
                delayed = loop.create_future()
                loop.call_later(0.8, delayed.set_result, None)
                await delayed
            return web.json_response({'ok': 1})

        with patch('tap_activecampaign.client.REQUEST_LIMITER.wait_async'):
            result = self._serve(handler, lambda c: c.get('contacts'), timeout=0.3)
        self.assertEqual(result, {'ok': 1})
        self.assertEqual(len(calls), 2)

    @patch('backoff._async.asyncio.sleep')
    def test_gives_up_after_five_tries(self, _sleep):
        calls = []

        async def handler(request):
            calls.append(1)
            return web.json_response({}, status=502)

        with self.assertRaises(Server5xxError):
            self._serve(handler, lambda c: c.get('contacts'))
        self.assertEqual(len(calls), 5)


class TestSyncConflictRetries(unittest.TestCase):

    @patch('backoff._sync.time.sleep')
    @patch('tap_activecampaign.client.REQUEST_LIMITER.wait')
    @patch('tap_activecampaign.client.is_api_url_valid', return_value=True)
    @patch.object(ActiveCampaignClient, 'check_api_token', return_value=True)
    @patch('tap_activecampaign.client.requests.Session.request')
    def test_conflict_retries_are_bounded_and_only_for_email_activity_gets(
            self, request, _token, _url, _limit, sleep):
        conflict = MagicMock(status_code=409)
        conflict.json.return_value = {'message': 'Conflict'}
        success = MagicMock(status_code=200)
        success.json.return_value = {'emailActivities': [{'id': '1'}]}
        cases = [
            ('GET', 'emailActivities', [conflict] * 3 + [success], 4, None),
            ('GET', 'emailActivities', [conflict] * 4, 4, EmailActivitiesConflictError),
            ('GET', 'contacts', [conflict], 1, ActiveCampaignError),
            ('POST', 'emailActivities', [conflict], 1, ActiveCampaignError),
        ]
        for method, path, responses, expected_calls, error in cases:
            with self.subTest(method=method, path=path, succeeds=error is None):
                request.reset_mock()
                sleep.reset_mock()
                request.side_effect = responses
                client = ActiveCampaignClient('https://example.com', 'token')
                if error:
                    with self.assertRaisesRegex(error, 'HTTP-error-code: 409'):
                        if method == 'GET':
                            client.get(path)
                        else:
                            client.post(path)
                else:
                    self.assertEqual(client.get(path), success.json.return_value)
                self.assertEqual(request.call_count, expected_calls)
                self.assertEqual(sleep.call_count, expected_calls - 1)


class TestCustomCABundles(unittest.TestCase):
    """Exercise both real clients against a locally generated, untrusted TLS certificate."""

    @classmethod
    def setUpClass(cls):
        openssl = shutil.which('openssl')
        git = shutil.which('git')
        if not openssl and git:
            candidate = Path(git).resolve().parent.parent / 'usr' / 'bin' / 'openssl.exe'
            if candidate.is_file():
                openssl = str(candidate)
        if not openssl:
            raise unittest.SkipTest('OpenSSL is required to generate a temporary TLS certificate')

        cls.tempdir = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tempdir.cleanup)
        cert = Path(cls.tempdir.name) / 'cert.pem'
        key = Path(cls.tempdir.name) / 'key.pem'
        subprocess.run(
            [openssl, 'req', '-x509', '-newkey', 'rsa:2048', '-nodes',
             '-keyout', str(key), '-out', str(cert), '-days', '1',
             '-subj', '/CN=127.0.0.1', '-addext', 'subjectAltName=IP:127.0.0.1'],
            check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        cls.cert = str(cert)

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                body = b'{"ok": true}'
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, _format, *args):
                pass

        cls.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(cert, key)
        cls.server.socket = context.wrap_socket(cls.server.socket, server_side=True)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.addClassCleanup(cls.server.server_close)
        cls.addClassCleanup(cls.thread.join, 5)
        cls.addClassCleanup(cls.server.shutdown)
        cls.port = cls.server.server_port

    def _both_clients(self, env, host='127.0.0.1'):
        url = 'https://{}:{}'.format(host, self.port)

        async def async_request():
            async with AsyncActiveCampaignClient(url, 'token', None, 5, 2) as client:
                return await client.get('contacts')

        with patch.dict(os.environ, env, clear=True), \
                patch('tap_activecampaign.client.is_api_url_valid', return_value=True), \
                patch('tap_activecampaign.client.REQUEST_LIMITER') as limiter, \
                patch('backoff._async.asyncio.sleep'):
            limiter.wait_async = unittest.mock.AsyncMock()
            with ActiveCampaignClient(url, 'token') as client:
                sync_result = client.get('contacts')
            async_result = asyncio.run(async_request())
        return sync_result, async_result

    def test_requests_bundle_and_curl_fallback(self):
        for env in (
                {'REQUESTS_CA_BUNDLE': self.cert},
                {'CURL_CA_BUNDLE': self.cert},
                {'REQUESTS_CA_BUNDLE': '', 'CURL_CA_BUNDLE': self.cert},
                {'REQUESTS_CA_BUNDLE': self.cert, 'CURL_CA_BUNDLE': 'missing.pem'}):
            with self.subTest(env=env):
                self.assertEqual(self._both_clients(env), ({'ok': True}, {'ok': True}))

    def test_custom_ca_does_not_disable_hostname_verification(self):
        url = 'https://localhost:{}'.format(self.port)

        async def async_request():
            async with AsyncActiveCampaignClient(url, 'token', None, 5, 2) as client:
                return await client.get('contacts')

        with patch.dict(os.environ, {'REQUESTS_CA_BUNDLE': self.cert}, clear=True), \
                patch('tap_activecampaign.client.is_api_url_valid', return_value=True), \
                patch('tap_activecampaign.client.REQUEST_LIMITER') as limiter, \
                patch('backoff._sync.time.sleep'), patch('backoff._async.asyncio.sleep'):
            limiter.wait_async = unittest.mock.AsyncMock()
            with self.assertRaises(requests.exceptions.SSLError):
                with ActiveCampaignClient(url, 'token') as client:
                    client.get('contacts')
            with self.assertRaises(aiohttp.ClientConnectorCertificateError):
                asyncio.run(async_request())

    def test_untrusted_certificate_is_rejected_by_both_clients(self):
        url = 'https://127.0.0.1:{}'.format(self.port)

        async def async_request():
            async with AsyncActiveCampaignClient(url, 'token', None, 5, 2) as client:
                return await client.get('contacts')

        with patch.dict(os.environ, {}, clear=True), \
                patch('tap_activecampaign.client.is_api_url_valid', return_value=True), \
                patch('tap_activecampaign.client.REQUEST_LIMITER') as limiter, \
                patch('backoff._sync.time.sleep'), patch('backoff._async.asyncio.sleep'):
            limiter.wait_async = unittest.mock.AsyncMock()
            with self.assertRaises(requests.exceptions.SSLError):
                with ActiveCampaignClient(url, 'token') as client:
                    client.get('contacts')
            with self.assertRaises(aiohttp.ClientConnectorCertificateError):
                asyncio.run(async_request())

    def test_invalid_requests_bundle_does_not_fall_back_to_curl(self):
        url = 'https://127.0.0.1:{}'.format(self.port)
        env = {'REQUESTS_CA_BUNDLE': str(Path(self.tempdir.name) / 'missing.pem'),
               'CURL_CA_BUNDLE': self.cert}

        async def open_client():
            async with AsyncActiveCampaignClient(url, 'token', None, 5, 2):
                pass

        with patch.dict(os.environ, env, clear=True), \
                patch('tap_activecampaign.client.is_api_url_valid', return_value=True):
            with self.assertRaises(OSError):
                with ActiveCampaignClient(url, 'token'):
                    pass
            with self.assertRaises(OSError):
                asyncio.run(open_client())

    def test_directory_bundle_uses_capath(self):
        with patch.dict(os.environ, {'REQUESTS_CA_BUNDLE': self.tempdir.name}, clear=True), \
                patch('tap_activecampaign.client.ssl.create_default_context', wraps=ssl.create_default_context) as create:
            async def open_client():
                async with AsyncActiveCampaignClient('https://example.com', 'token', None, 5, 2):
                    pass
            asyncio.run(open_client())
        create.assert_called_once_with(capath=self.tempdir.name)


class TestRateLimiter(unittest.TestCase):

    def test_requests_client_limits_each_retry(self):
        responses = []
        for status in (429, 503, 200):
            response = MagicMock(status_code=status)
            response.json.return_value = {}
            responses.append(response)
        with patch('tap_activecampaign.client.is_api_url_valid', return_value=True), \
                patch('requests.Session') as session, \
                patch.object(ActiveCampaignClient, 'check_api_token', return_value=True), \
                patch('tap_activecampaign.client.REQUEST_LIMITER') as limiter, \
                patch('backoff._sync.time.sleep'):
            session.return_value.request.side_effect = responses
            with ActiveCampaignClient('https://example.api-us1.com', 'token') as client:
                self.assertEqual(client.get('contacts'), {})

        self.assertEqual(limiter.wait.call_count, 3)
        self.assertEqual(session.return_value.request.call_count, 3)

    def _assert_within_limit(self, starts, window):
        starts.sort()
        self.assertEqual(len(starts), 20)
        # Any 6 consecutive starts must span about the window. The tolerance covers sleep and timer
        # granularity (about 15 ms on Windows); an unlimited limiter would measure close to 0.
        for i in range(len(starts) - 5):
            self.assertGreaterEqual(starts[i + 5] - starts[i], window - 0.06)

    def test_never_exceeds_the_limit_across_threads(self):
        window = 0.5
        limiter = RateLimiter(5, window)
        starts = []
        lock = threading.Lock()

        def worker():
            for _ in range(5):
                limiter.wait()
                with lock:
                    starts.append(time.monotonic())

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self._assert_within_limit(starts, window)

    def test_never_exceeds_the_limit_across_tasks(self):
        window = 0.5
        limiter = RateLimiter(5, window)
        starts = []

        async def worker():
            for _ in range(5):
                await limiter.wait_async()
                starts.append(time.monotonic())

        async def main():
            await asyncio.gather(*(worker() for _ in range(4)))

        asyncio.run(main())
        self._assert_within_limit(starts, window)

    def test_threads_and_tasks_share_the_limit(self):
        window = 0.5
        limiter = RateLimiter(5, window)
        starts = []
        lock = threading.Lock()

        def thread_worker():
            for _ in range(10):
                limiter.wait()
                with lock:
                    starts.append(time.monotonic())

        async def task_worker():
            for _ in range(5):
                await limiter.wait_async()
                with lock:
                    starts.append(time.monotonic())

        thread = threading.Thread(target=thread_worker)
        thread.start()

        async def main():
            await asyncio.gather(task_worker(), task_worker())

        asyncio.run(main())
        thread.join()
        self._assert_within_limit(starts, window)

    def test_delayed_tasks_do_not_resume_in_an_over_limit_burst(self):
        window = 0.1
        limiter = RateLimiter(2, window)
        starts = []

        async def worker():
            await limiter.wait_async()
            starts.append(time.monotonic())

        async def main():
            tasks = [asyncio.create_task(worker()) for _ in range(6)]
            await asyncio.sleep(0)
            # Later-page synchronous requests can block the loop past several reserved slots.
            time.sleep(window * 3)
            await asyncio.gather(*tasks)

        asyncio.run(main())
        self.assertEqual(len(starts), 6)
        for i in range(len(starts) - 2):
            self.assertGreaterEqual(starts[i + 2] - starts[i], window - 0.02)

    def test_does_not_delay_below_the_limit(self):
        limiter = RateLimiter(5, 1)
        start = time.monotonic()
        for _ in range(5):
            limiter.wait()
        self.assertLess(time.monotonic() - start, 0.1)


if __name__ == '__main__':
    unittest.main()
