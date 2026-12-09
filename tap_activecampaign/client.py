import backoff
import ipaddress
from urllib.parse import urlparse
import socket
import requests
from singer import metrics, utils
import singer

from tap_activecampaign.exceptions import (
    Server5xxError,
    Server429Error,
    ActiveCampaignError,
    ActiveCampaignBadRequestError,
    ActiveCampaignUnauthorizedError,
    ActiveCampaignForbiddenError,
    ActiveCampaignNotFoundError,
    ActiveCampaignUnprocessableEntityError,
    ActiveCampaignRateLimitError,
    ActiveCampaignInternalServerError,
    ActiveCampaignUnsafeUrlError,
    STATUS_CODE_EXCEPTION_MAPPING,
)


LOGGER = singer.get_logger()
REQUEST_TIMEOUT = 300

DEFAULT_API_VERSION = '3'

# api_url must be an ActiveCampaign account host, e.g. https://<account>.api-us1.com
ALLOWED_API_DOMAINS = ('api-us1.com', 'activehosted.com', 'activecampaign.com')
INVALID_API_URL_MESSAGE = ('Error: api_url is not valid. Use the API URL from Settings > Developer '
                           'in ActiveCampaign, e.g. https://<your-account>.api-us1.com')

def should_retry_error(exception):
    """
        Return true if exception is required to retry otherwise return false
    """

    if isinstance(exception, OSError) or isinstance(exception, Server5xxError) or \
        isinstance(exception, Server429Error) or isinstance(exception, ActiveCampaignForbiddenError):
        # Retry Server5xxError and Server429Error exception. Retry exception if it is child class of OSError.
        # OSError is Parent class of ConnectionError, ConnectionResetError, TimeoutError and other errors mentioned in https://docs.python.org/3/library/exceptions.html#os-exceptions
        # Retry ActiveCampaignForbiddenError as the source raises 403 Authentication issues intermittently
        return True
    elif type(exception) == Exception and type(exception.args[0][1]) == ConnectionResetError:
        # Tap raises Exception: ConnectionResetError(104, 'Connection reset by peer'). That's why we are retrying this error also.
        # Reference: https://app.circleci.com/pipelines/github/singer-io/tap-activecampaign/554/workflows/d448258e-20df-4e66-b2aa-bc8bd1f08912/jobs/558
        return True
    elif type(exception) == ConnectionResetError:
        return True
    else:
        return False

def get_exception_for_status_code(status_code):
    # Map the status code with `STATUS_CODE_EXCEPTION_MAPPING` dictionary and accordingly return the error.
    if status_code > 500:
        # Raise Server5xxError if status code is greater than 500
        return Server5xxError

    return STATUS_CODE_EXCEPTION_MAPPING.get(status_code, {}).get("raise_exception", ActiveCampaignError)

# Example 422 error
# {
#   "errors": [
#     {
#       "title": "The connection service was not provided."
#     },
#     {
#       "title": "The connection externalid was not provided."
#     }
#   ]
# }
def raise_for_error(response):
    # Redirects are never followed, and the body of a redirect is not trusted.
    if 300 <= response.status_code < 400:
        raise ActiveCampaignUnsafeUrlError(
            'HTTP-error-code: {}, Error: Refusing to follow a redirect. Check that api_url is the '
            'API URL from Settings > Developer in ActiveCampaign.'.format(response.status_code)) from None

    # If the response contains an `errors` object with multiple errors, prepare an error message containing the title of all errors in the `errors` object.
    # Otherwise prepare a custom default message and raise the exception.

    try:
        response_json = response.json() # retrieve json response
    except Exception:
        response_json = {}
    errors = response_json.get('errors', [])
    status_code = response.status_code
    if errors: # response containing `errors` object
        message = 'HTTP-error-code: {}, Error:'.format(status_code)
        # loop through all errors
        for error in errors:
            title = error.get('title')
            message = '{} {}'.format(message, title)
    else:
        # prepare custom default error message
        message = "HTTP-error-code: {}, Error: {}".format(status_code,
                response_json.get("message", STATUS_CODE_EXCEPTION_MAPPING.get(
                status_code, {}).get("message", "Unknown Error")))

    exc = get_exception_for_status_code(status_code)

    raise exc(message) from None

def is_allowed_api_host(hostname):
    return bool(hostname) and any(hostname.endswith('.' + domain) for domain in ALLOWED_API_DOMAINS)

def is_global_address(address):
    # Drop any IPv6 zone index, e.g. fe80::1%eth0
    ip = ipaddress.ip_address(address.split('%')[0])
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_global

def is_api_url_valid(api_url):
    if not isinstance(api_url, str):
        return False

    try:
        parsed_url = urlparse(api_url)
        port = parsed_url.port
    except ValueError:
        return False

    if parsed_url.scheme != "https" or port not in (None, 443):
        return False

    if parsed_url.username is not None or parsed_url.password is not None:
        return False

    if not is_allowed_api_host(parsed_url.hostname):
        return False

    # Every address the host resolves to must be public.
    addresses = {info[4][0] for info in socket.getaddrinfo(parsed_url.hostname, 443, proto=socket.IPPROTO_TCP)}
    try:
        return bool(addresses) and all(is_global_address(address) for address in addresses)
    except ValueError:
        return False


class ActiveCampaignClient(object):
    def __init__(self,
                 api_url,
                 api_token,
                 user_agent=None,
                 request_timeout=None):
        self.__api_url = api_url
        self.__api_token = api_token
        self.__user_agent = user_agent
        self.__session = requests.Session()
        self.__verified = False
        self.base_url = '{}/api/{}/'.format(self.__api_url, DEFAULT_API_VERSION)

        if not is_api_url_valid(api_url):
            raise Exception(INVALID_API_URL_MESSAGE)
        self.__api_host = urlparse(api_url).hostname

        # if request_timeout is other than 0, "0" or "" then use request_timeout
        if request_timeout and float(request_timeout):
            self.request_timeout = float(request_timeout)
        else: # If value is 0, "0" or "" then set default to 300 seconds.
            self.request_timeout = REQUEST_TIMEOUT

    # Backoff for Server5xxError, Server429Error, OSError and Exception with ConnectionResetError.
    @backoff.on_exception(backoff.expo,
                          (Exception),
                          giveup=lambda e: not should_retry_error(e),
                          max_tries=5,
                          factor=2)
    def __enter__(self):
        self.__verified = self.check_api_token()
        return self

    def __exit__(self, exception_type, exception_value, traceback):
        self.__session.close()

    def validate_request_url(self, url):
        # Every request must go to the validated api_url host over HTTPS.
        try:
            parsed_url = urlparse(url) if isinstance(url, str) else None
            port = parsed_url.port if parsed_url else None
        except ValueError:
            parsed_url = None
        if parsed_url is None or parsed_url.scheme != 'https' or \
                parsed_url.hostname != self.__api_host or port not in (None, 443) or \
                parsed_url.username is not None or parsed_url.password is not None:
            raise ActiveCampaignUnsafeUrlError(
                'Refusing to request a URL outside of the ActiveCampaign API host.')

    def check_api_token(self):
        if self.__api_token is None:
            raise Exception('Error: Missing api_token.')
        headers = {}
        if self.__user_agent:
            headers['User-Agent'] = self.__user_agent
        headers['Api-Token'] = self.__api_token
        headers['Accept'] = 'application/json'
        url = self.base_url + 'users/me'
        self.validate_request_url(url)
        response = self.__session.get(
            # Simple endpoint that returns 1 record w/ default organization URN
            url=url,
            headers=headers,
            timeout=self.request_timeout,
            allow_redirects=False)
        if response.status_code != 200:
            raise_for_error(response)
        else:
            return True

    # Backoff for Server5xxError, Server429Error, OSError and Exception with ConnectionResetError.
    @backoff.on_exception(backoff.expo,
                          (Exception),
                          giveup=lambda e: not should_retry_error(e),
                          max_tries=5,
                          factor=2)
    # Rate limit: https://developers.activecampaign.com/reference#rate-limits
    @utils.ratelimit(5, 1)
    def request(self, method, path=None, url=None, api_version=None, **kwargs):
        if not self.__verified:
            self.__verified = self.check_api_token()

        if not api_version:
            api_version = DEFAULT_API_VERSION

        if not url and path:
            url = '{}/api/{}/{}'.format(self.__api_url, api_version, path)
        self.validate_request_url(url)

        if 'endpoint' in kwargs:
            endpoint = kwargs['endpoint']
            del kwargs['endpoint']
        else:
            endpoint = None

        if 'headers' not in kwargs:
            kwargs['headers'] = {}
        kwargs['headers']['Api-Token'] = self.__api_token
        kwargs['headers']['Accept'] = 'application/json'

        if self.__user_agent:
            kwargs['headers']['User-Agent'] = self.__user_agent

        if method == 'POST':
            kwargs['headers']['Content-Type'] = 'application/json'

        kwargs['allow_redirects'] = False

        with metrics.http_request_timer(endpoint) as timer:
            response = self.__session.request(method, url, stream=True, timeout=self.request_timeout, **kwargs)
            timer.tags[metrics.Tag.http_status_code] = response.status_code

        if response.status_code != 200:
            raise_for_error(response)

        # Log invalid JSON (e.g. unterminated string errors)
        try:
            response_json = response.json()
        except Exception as err:
            LOGGER.error('{}'.format(err))
            LOGGER.error('response content: {}'.format(response.content))
            if response.content != b"":
                raise err

            # Handling empty response b'' given by ActiveCampaign APIs
            response_json = {}

        return response_json

    def get(self, path, api_version=None, **kwargs):
        return self.request('GET', path=path, api_version=api_version, **kwargs)

    def post(self, path, api_version=None, **kwargs):
        return self.request('POST', path=path, api_version=api_version, **kwargs)
