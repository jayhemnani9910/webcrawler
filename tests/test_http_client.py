import base64
import gzip
import io
import socketserver
import threading
import time

import pytest
import requests
from requests.structures import CaseInsensitiveDict

from src import http_client


class Body(io.BytesIO):
    """A response body that records whether anyone read it."""
    read_called = False

    def read(self, *a, **k):
        Body.read_called = True
        return super().read(*a, **k)


def _resp(status, body=b'', content_type='text/html; charset=utf-8', extra=None):
    r = requests.Response()
    r.status_code = status
    r.headers = CaseInsensitiveDict({'content-type': content_type, **(extra or {})})
    r.raw = Body(body)
    r.url = 'https://h.example/'
    r.encoding = requests.utils.get_encoding_from_headers(r.headers)  # as requests' adapter does
    return r


def _serve(monkeypatch, responses):
    calls = []

    def fake_get(url, headers=None, timeout=None, stream=False, hooks=None):
        calls.append(url)
        return responses.pop(0)

    monkeypatch.setattr(http_client.requests, 'get', fake_get)
    monkeypatch.setattr(http_client.time, 'sleep', lambda s: None)
    return calls


def test_html_body_is_returned(monkeypatch):
    _serve(monkeypatch, [_resp(200, 'café menu'.encode())])
    status, headers, text = http_client.get('https://h.example/')
    assert status == 200 and text == 'café menu'


def test_utf8_without_charset_is_not_mojibake(monkeypatch):
    _serve(monkeypatch, [_resp(200, 'crème brûlée, déjà vu, naïve café'.encode(), 'text/html')])
    assert http_client.get('https://h.example/')[2] == 'crème brûlée, déjà vu, naïve café'


def test_pdf_body_is_never_read(monkeypatch):
    Body.read_called = False
    _serve(monkeypatch, [_resp(200, b'%PDF-1.7' * 1000, 'application/pdf')])
    status, headers, text = http_client.get('https://h.example/a.pdf')
    assert status == 200 and text == '' and not Body.read_called


def test_oversized_body_is_dropped(monkeypatch):
    monkeypatch.setattr(http_client, 'MAX_BODY_BYTES', 1000)
    _serve(monkeypatch, [_resp(200, b'<p>' + b'x' * 5000 + b'</p>')])
    assert http_client.get('https://h.example/')[2] == ''


def test_503_is_retried(monkeypatch):
    calls = _serve(monkeypatch, [_resp(503, b'busy'), _resp(200, b'<p>ok</p>')])
    status, headers, text = http_client.get('https://h.example/', retries=2)
    assert status == 200 and text == '<p>ok</p>' and len(calls) == 2


def test_last_503_is_returned(monkeypatch):
    _serve(monkeypatch, [_resp(503, b'busy'), _resp(503, b'busy')])
    assert http_client.get('https://h.example/', retries=2)[0] == 503


def test_429_waits_as_told_but_not_forever(monkeypatch):
    calls = _serve(monkeypatch, [_resp(429, extra={'Retry-After': '3'}), _resp(429, extra={'Retry-After': '9999'}),
                                 _resp(429, extra={'Retry-After': '-5'}), _resp(429, extra={'Retry-After': 'nan'}),
                                 _resp(200, b'<p>ok</p>')])
    slept = []
    monkeypatch.setattr(http_client.time, 'sleep', slept.append)
    status, headers, text = http_client.get('https://h.example/', retries=5)
    assert status == 200 and len(calls) == 5
    assert slept == [3.0, 60.0, 3, 4]


@pytest.mark.parametrize('start,end,read', [
    ('93.184.215.14', '127.0.0.1', False), ('93.184.215.14', '169.254.169.254', False),
    ('93.184.215.14', '1.1.1.1', True), ('192.168.1.5', '192.168.1.6', True)])
def test_a_public_site_cannot_redirect_the_crawler_inside(monkeypatch, start, end, read):
    r = _resp(200, b'<p>inner page</p>')
    first = _resp(302)
    first.url, r.url, r.history = 'http://%s/' % start, 'http://%s/' % end, [first]
    _serve(monkeypatch, [r])
    assert http_client.get(first.url, retries=1) == ((200, r.headers, '<p>inner page</p>') if read else (0, {}, ''))


@pytest.mark.parametrize('body, text', [
    ('<p>Café open</p>'.encode(), '<p>Café open</p>'),
    ('<meta charset="utf-8"><p>Café</p>'.encode(), '<meta charset="utf-8"><p>Café</p>'),
    ('<meta charset="iso-8859-1"><p>5€</p>'.encode('cp1252'), '<meta charset="iso-8859-1"><p>5€</p>'),
    ('<meta charset="nonsense"><p>é</p>'.encode(), '<meta charset="nonsense"><p>é</p>'),
    ('<meta charset="utf-16"><p>é</p>'.encode(), '<meta charset="utf-16"><p>é</p>'),
])
def test_encoding_without_a_charset_header(monkeypatch, body, text):
    """It was guessed: "Café open" was stored as "CafÃ© open"."""
    _serve(monkeypatch, [_resp(200, body, 'text/html')])
    assert http_client.get('https://h.example/')[2] == text


@pytest.mark.parametrize('body, content_type, text', [
    ('①㈱髙'.encode('cp932'), 'text/html; charset=Shift_JIS', '①㈱髙'),
    ('镕'.encode('gb18030'), 'text/html; charset=gb2312', '镕'),
    ('5€'.encode('cp1252'), 'text/html; charset=iso-8859-1', '5€'),
    ('é'.encode(), 'text/html; charset=undefined', 'é'),
    ('é'.encode('cp1252'), 'text/html; charset=nonsense', None),
])
def test_charsets_are_read_as_browsers_read_them(monkeypatch, body, content_type, text):
    _serve(monkeypatch, [_resp(200, body, content_type)])
    status, _, got = http_client.get('https://h.example/')
    assert status == 200 and got and (text is None or got == text)


def test_a_body_that_never_ends_is_given_up(monkeypatch):
    clock = iter(range(0, 1000, 25))
    monkeypatch.setattr(http_client.time, 'monotonic', lambda: next(clock))
    _serve(monkeypatch, [_resp(200, b'x' * 10_000), _resp(200, b'data: 1', 'text/event-stream')])
    assert http_client.get('https://h.example/')[2] == ''
    Body.read_called = False
    assert http_client.get('https://h.example/')[2] == '' and not Body.read_called


@pytest.mark.parametrize('body, content_type, text', [
    ('\ufeffHi'.encode(), 'text/plain', 'Hi'),
    ('<meta charset="iso-8859-9">ş 5€'.encode('cp1254'), 'text/html', '<meta charset="iso-8859-9">ş 5€'),
    ('<!-- <meta charset="iso-8859-1"> --><meta charset="utf-8">café'.encode(), 'text/html',
     '<!-- <meta charset="iso-8859-1"> --><meta charset="utf-8">café'),
])
def test_byte_order_marks_and_metas_in_comments(monkeypatch, body, content_type, text):
    _serve(monkeypatch, [_resp(200, body, content_type)])
    assert http_client.get('https://h.example/')[2] == text


def test_a_robots_txt_or_sitemap_is_cut_off_at_its_limit(monkeypatch):
    _serve(monkeypatch, [_resp(200, b'x' * 10_000, 'application/gzip'), _resp(404, b'no')])
    assert http_client.get_file('https://h.example/s.xml', 'ua', 1500) == (200, b'x' * 1500)
    assert http_client.get_file('https://h.example/s.xml', 'ua', 1500) == (404, b'no')
    inside = _resp(200, b'secret')
    inside.history, inside.url = [_resp(302)], 'http://10.0.0.1/'
    _serve(monkeypatch, [inside])
    monkeypatch.setattr(http_client, 'is_private', lambda url: '10.0.0.1' in url)
    assert http_client.get_file('https://h.example/s.xml', 'ua', 1500) == (0, b'')


@pytest.fixture
def raw_server():
    """raw_server(answer) -> url of a server on which answer(send, path) writes raw bytes."""
    servers = []

    def start(answer):
        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                path = self.rfile.readline().split()[1].decode()
                while self.rfile.readline().strip():
                    pass
                try:
                    answer(self.wfile.write, path)
                    gone.append('answered')
                except OSError:
                    gone.append('hung up')
        gone = start.gone = []
        server = socketserver.ThreadingTCPServer(('127.0.0.1', 0), Handler)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        return 'http://127.0.0.1:%d/' % server.server_address[1]
    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize('how', ['headers', 'body', 'empty gzip'])
def test_a_server_that_never_finishes_is_hung_up_on(raw_server, monkeypatch, how):
    monkeypatch.setattr(http_client, 'MAX_BODY_SECONDS', 0.5)

    def answer(send, path):
        send(b'HTTP/1.1 200 OK\r\nContent-Type: text/html\r\n')
        if how != 'headers':
            send(b'Content-Encoding: gzip\r\n\r\n' if how == 'empty gzip' else b'\r\n')
        for _ in range(400):
            send(gzip.compress(b'') if how == 'empty gzip' else b'x')
            time.sleep(0.02)
    url = raw_server(answer)
    started = time.monotonic()
    assert http_client.get(url, timeout=1)[2] == ''
    assert time.monotonic() - started < 4
    while not raw_server.gone and time.monotonic() - started < 6:
        time.sleep(0.05)
    assert raw_server.gone == ['hung up']


def test_the_body_of_a_redirect_is_not_read(raw_server):
    def answer(send, path):
        if path == '/':
            send(b'HTTP/1.1 302 Found\r\nLocation: /next\r\nContent-Length: 90000000\r\n\r\n')
            for _ in range(900):
                send(b'x' * 100_000)
        else:
            send(b'HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Length: 2\r\n\r\nok')
    url = raw_server(answer)
    status, headers, text = http_client.get(url)
    assert (status, text, headers['x-final-url']) == (200, 'ok', url + 'next')
    assert 'hung up' in raw_server.gone


def test_punycode_is_not_a_page_charset(monkeypatch):
    _serve(monkeypatch, [_resp(200, 'café'.encode(), 'text/html; charset=punycode')])
    assert http_client.get('https://h.example/')[2] == 'café'


@pytest.mark.parametrize('error, text, said', [
    ('SSLError', '[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: certificate has expired', 'bad certificate'),
    ('SSLError', '[SSL: WRONG_VERSION_NUMBER] wrong version number', None),
    ('TooManyRedirects', 'Exceeded 30 redirects.', 'redirects in circles'), ('ConnectionError', 'x', None)])
def test_a_failed_get_says_why_where_that_helps(monkeypatch, error, text, said):
    def fail(*args, **kwargs):
        raise getattr(http_client.requests.exceptions, error)(text)
    monkeypatch.setattr(http_client.requests, 'get', fail)
    monkeypatch.setattr(http_client.time, 'sleep', lambda s: None)
    status, headers, _ = http_client.get('https://h.example/', retries=2)
    assert status == 0 and headers.get(http_client.FAILURE) == said


def test_a_redirect_into_this_network_is_not_even_asked(raw_server, monkeypatch):
    asked = []

    def answer(send, path):
        asked.append(path)
        send(b'HTTP/1.1 302 Found\r\nLocation: /router\r\nContent-Length: 0\r\n\r\n' if path == '/' else b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok')
    url = raw_server(answer)
    monkeypatch.setattr(http_client, 'is_private', lambda u: u.endswith('/router'))
    assert http_client.get(url)[0] == 0 and http_client.get_file(url, 'ua', 100) == (0, b'')
    assert asked == ['/', '/']
    monkeypatch.setattr(http_client, 'is_private', lambda u: True)  # a private site may
    assert http_client.get(url)[0] == 200 and http_client.get_file(url, 'ua', 100) == (200, b'ok')


@pytest.mark.parametrize('url, private', [
    ('http://127.0.0.1/', True), ('http://%31%32%37.0.0.1/', True), ('http://127%2e0%2e0%2e1:80/', True), ('http://u:p@l%6fcalhost/', True),
    ('http://[::1]/', True), ('http://[fe80::1%25lo]/', True), ('http://8.8.8.8/', False), ('http:///', False)])
def test_an_address_in_this_network_is_known_however_it_is_written(url, private):
    assert http_client.is_private(url) == private


@pytest.mark.parametrize('login', ['bob:hasło%2F1', 'bob:has%C5%82o%2F1'])
def test_a_password_goes_out_as_browsers_send_it(monkeypatch, login):
    sent = []

    def send(self, request, **kwargs):
        sent.append(request.headers.get('Authorization'))
        raise http_client.requests.exceptions.ConnectionError('x')
    monkeypatch.setattr(http_client.requests.Session, 'send', send)
    monkeypatch.setattr(http_client.time, 'sleep', lambda s: None)
    http_client.get('https://%s@h.example/' % login, retries=1)
    http_client.get('https://h.example/', retries=1)
    assert sent == ['Basic ' + base64.b64encode('bob:hasło/1'.encode()).decode(), None]


@pytest.mark.parametrize('target, kept', [
    ('https://www.h.example/b', True), ('https://h.example/b', True), ('http://h.example/b', False), ('https://sub.h.example/b', False),
    ('https://www.h.example:8443/b', False), ('https://www.h.example.evil.example/b', False), ('https://wwwh.example/b', False),
    ('https://h.example@evil.example/b', False), ('https://www.evil.example/b', False)])
@pytest.mark.parametrize('start', ['h.example', 'www.h.example'])
def test_the_password_follows_a_redirect_to_www_and_nowhere_else(monkeypatch, start, target, kept):
    sent = {}

    def send(self, request, **kwargs):
        sent[request.url.partition('@')[0] if 'evil' in request.url else request.url] = 'Authorization' in request.headers
        r = requests.Response()
        r.url, r.request, r.raw, r.connection = request.url, request, io.BytesIO(b''), self
        r.status_code = 302 if request.url.endswith('/a') else 200
        if r.status_code == 302:
            r.headers['Location'] = target
        return r
    monkeypatch.setattr(requests.adapters.HTTPAdapter, 'send', send)
    monkeypatch.setattr(http_client, 'is_private', lambda url: False)
    http_client.get('https://u:p@%s/a' % start, retries=1)
    assert list(sent.values()) == [True, kept]
