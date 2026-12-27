# coding: utf-8
from __future__ import print_function, unicode_literals
import os
import re
from typing import Any, Union
import msgpack
import requests
import requests.utils

# Python strings can hold these, e.g. in the name of a file that isn't valid UTF-8, but UTF-8 can't.
LONE_SURROGATES = re.compile('[\ud800-\udfff]')

class Fake500(object):
    def __init__(self, exception: Exception) -> None:
        self.status_code = 500
        self.exception = exception

class Uploader(object):
    def __init__(self, source_token: str, host: str, timeout: Union[float, tuple[float, float], None]) -> None:
        self.source_token = source_token
        self.host = host
        self.timeout = timeout
        # requests would otherwise ask the environment, and on macOS SystemConfiguration, for
        # proxy settings on every request. Resolving them once here keeps the flush thread out
        # of CoreFoundation, which refuses to run in a child forked from a multithreaded
        # process, such as an RQ work horse. The CA bundle variables follow the same rule.
        self.proxies = requests.utils.get_environ_proxies(host)
        self.verify = os.environ.get('REQUESTS_CA_BUNDLE') or os.environ.get('CURL_CA_BUNDLE') or True
        self.headers = {
            'Authorization': 'Bearer %s' % source_token,
            'Content-Type': 'application/msgpack',
        }
        self.session = self._new_session()

    def __call__(self, frame: list[dict[str, Any]]) -> Union[requests.Response, Fake500]:
        data = _encode(frame)
        try:
            return self.session.post(self.host, data=data, headers=self.headers, timeout=self.timeout)
        except requests.RequestException as e:
            return Fake500(e)

    def reset(self) -> None:
        # A forked child shares the parent's pooled socket, so it needs a session of its own,
        # built from the settings resolved above rather than looked up again.
        self.session = self._new_session()

    def _new_session(self) -> requests.Session:
        session = requests.Session()
        session.trust_env = False
        session.proxies = self.proxies
        session.verify = self.verify
        return session


def _encode(frame: list[Any]) -> bytes:
    try:
        return msgpack.packb(frame, use_bin_type=True)
    except (OverflowError, UnicodeEncodeError):
        # One such value fails the whole batch, and the exception would end the flush worker.
        return msgpack.packb(_encodable(frame), use_bin_type=True)


def _encodable(value: Any) -> Any:
    """Return a copy of ``value`` with the strings and integers msgpack can't encode replaced."""
    if isinstance(value, str):
        return LONE_SURROGATES.sub('\ufffd', value)
    if isinstance(value, int) and not -2**63 <= value < 2**64:
        return str(value)
    if isinstance(value, dict):
        return {_encodable(key): _encodable(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_encodable(item) for item in value]
    return value
