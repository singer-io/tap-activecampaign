import socket
import unittest
from unittest import mock

import requests
from requests.adapters import BaseAdapter

from tap_activecampaign.client import ActiveCampaignClient, is_api_url_valid
from tap_activecampaign.exceptions import ActiveCampaignUnsafeUrlError

API_URL = 'https://acct.api-us1.com'
INTERNAL_URL = 'http://internal-service.local:80/subjects'


def addrinfo(*addresses):
    def getaddrinfo(host, port, *args, **kwargs):
        infos = []
        for address in addresses:
            family = socket.AF_INET6 if ':' in address else socket.AF_INET
            sockaddr = (address, port, 0, 0) if family == socket.AF_INET6 else (address, port)
            infos.append((family, socket.SOCK_STREAM, socket.IPPROTO_TCP, '', sockaddr))
        return infos
    return getaddrinfo


class RecordingAdapter(BaseAdapter):
    """Transport adapter that records requests and returns a canned response."""

    def __init__(self, status_code=200, headers=None, body=b'{}'):
        super().__init__()
        self.status_code = status_code
        self.headers = headers or {}
        self.body = body
        self.requests = []

    def send(self, request, **kwargs):
        self.requests.append(request)
        response = requests.Response()
        response.status_code = self.status_code
        response.headers.update(self.headers)
        response._content = self.body
        response.url = request.url
        response.request = request
        return response

    def close(self):
        pass


class TestApiUrlValidation(unittest.TestCase):

    @mock.patch('tap_activecampaign.client.socket.getaddrinfo', side_effect=addrinfo('104.17.1.1'))
    def test_accepts_activecampaign_hosts(self, _):
        for api_url in ['https://acct.api-us1.com',
                        'https://acct.api-us1.com/',
                        'https://ACCT.API-US1.COM',
                        'https://acct.api-us1.com:443',
                        'https://acct.activehosted.com',
                        'https://www.activecampaign.com']:
            with self.subTest(api_url=api_url):
                self.assertTrue(is_api_url_valid(api_url))

    @mock.patch('tap_activecampaign.client.socket.getaddrinfo', side_effect=addrinfo('104.17.1.1'))
    def test_rejects_other_hosts_and_url_forms(self, _):
        for api_url in ['http://acct.api-us1.com',
                        'https://api-us1.com',
                        'https://acct.api-us1.com.attacker.example',
                        'https://acctapi-us1.com',
                        'https://attacker.example/acct.api-us1.com',
                        'https://acct.api-us1.com:8446',
                        'https://acct.api-us1.com:bad',
                        'https://user:pass@acct.api-us1.com',
                        'https://203.0.113.10',
                        'https://203-0-113-10.sslip.io',
                        '',
                        None]:
            with self.subTest(api_url=api_url):
                self.assertFalse(is_api_url_valid(api_url))

    def test_rejects_hosts_resolving_to_non_public_addresses(self):
        for addresses in [('10.0.0.5',),
                          ('127.0.0.1',),
                          ('169.254.169.254',),
                          ('100.64.0.1',),
                          ('0.0.0.0',),
                          ('::1',),
                          ('fd00::1',),
                          ('fe80::1%eth0',),
                          ('::ffff:10.0.0.5',),
                          ('104.17.1.1', '10.0.0.5')]:
            with self.subTest(addresses=addresses), \
                    mock.patch('tap_activecampaign.client.socket.getaddrinfo', side_effect=addrinfo(*addresses)):
                self.assertFalse(is_api_url_valid(API_URL))

    @mock.patch('tap_activecampaign.client.socket.getaddrinfo', side_effect=addrinfo('10.0.0.5'))
    def test_client_rejects_invalid_api_url(self, _):
        with self.assertRaises(Exception) as e:
            ActiveCampaignClient(API_URL, 'dummy_token')
        self.assertIn('api_url is not valid', str(e.exception))


@mock.patch('tap_activecampaign.client.socket.getaddrinfo', side_effect=addrinfo('104.17.1.1'))
class TestRedirectsAreNotFollowed(unittest.TestCase):

    def make_client(self, first_hop):
        _client = ActiveCampaignClient(API_URL, 'dummy_token')
        internal = RecordingAdapter(body=b'["subject"]')
        session = _client._ActiveCampaignClient__session
        session.mount('https://', first_hop)
        session.mount('http://', internal)
        return _client, internal

    def test_check_api_token_does_not_follow_redirect(self, _):
        first_hop = RecordingAdapter(302, {'Location': INTERNAL_URL}, b'{"message": "upstream body"}')
        _client, internal = self.make_client(first_hop)

        with self.assertRaises(ActiveCampaignUnsafeUrlError) as e:
            _client.check_api_token()

        self.assertEqual(len(first_hop.requests), 1)
        self.assertEqual(internal.requests, [])
        self.assertNotIn('upstream body', str(e.exception))

    @mock.patch('tap_activecampaign.client.ActiveCampaignClient.check_api_token', return_value=True)
    def test_request_does_not_follow_redirect(self, *_):
        for status_code in [301, 302, 303, 307, 308]:
            with self.subTest(status_code=status_code):
                first_hop = RecordingAdapter(status_code, {'Location': INTERNAL_URL}, b'{"message": "upstream body"}')
                _client, internal = self.make_client(first_hop)

                with self.assertRaises(ActiveCampaignUnsafeUrlError) as e:
                    _client.get('accountContacts', params={'limit': 100, 'offset': 0})

                # Not retried and the redirect target is never requested
                self.assertEqual(len(first_hop.requests), 1)
                self.assertEqual(internal.requests, [])
                self.assertNotIn('upstream body', str(e.exception))

    @mock.patch('tap_activecampaign.client.ActiveCampaignClient.check_api_token', return_value=True)
    def test_request_succeeds_on_api_host(self, *_):
        first_hop = RecordingAdapter(200, body=b'{"accountContacts": []}')
        _client, internal = self.make_client(first_hop)

        self.assertEqual(_client.get('accountContacts'), {'accountContacts': []})
        self.assertEqual(first_hop.requests[0].url, API_URL + '/api/3/accountContacts')
        self.assertEqual(internal.requests, [])


@mock.patch('tap_activecampaign.client.socket.getaddrinfo', side_effect=addrinfo('104.17.1.1'))
class TestRequestUrlValidation(unittest.TestCase):

    @mock.patch('tap_activecampaign.client.ActiveCampaignClient.check_api_token', return_value=True)
    @mock.patch('requests.Session.request')
    def test_rejects_urls_outside_api_host(self, mocked_request, *_):
        _client = ActiveCampaignClient(API_URL, 'dummy_token')
        for url in [INTERNAL_URL,
                    'http://acct.api-us1.com/api/3/contacts',
                    'https://other.api-us1.com/api/3/contacts',
                    'https://acct.api-us1.com:8446/api/3/contacts',
                    'https://user@acct.api-us1.com/api/3/contacts',
                    None]:
            with self.subTest(url=url):
                with self.assertRaises(ActiveCampaignUnsafeUrlError):
                    _client.request('GET', url=url)
        mocked_request.assert_not_called()

    @mock.patch('requests.Session.get')
    def test_check_api_token_rejects_url_outside_api_host(self, mocked_get, _):
        _client = ActiveCampaignClient(API_URL, 'dummy_token')
        _client.base_url = 'https://attacker.example/api/3/'
        with self.assertRaises(ActiveCampaignUnsafeUrlError):
            _client.check_api_token()
        mocked_get.assert_not_called()

    def test_request_sets_allow_redirects_false(self, _):
        _client = ActiveCampaignClient(API_URL, 'dummy_token')
        with mock.patch.object(_client, 'check_api_token', return_value=True), \
                mock.patch('requests.Session.request') as mocked_request:
            mocked_request.return_value = mock.Mock(status_code=200, json=lambda: {})
            _client.request('GET', 'contacts', allow_redirects=True)
        self.assertIs(mocked_request.call_args.kwargs['allow_redirects'], False)


if __name__ == '__main__':
    unittest.main()
