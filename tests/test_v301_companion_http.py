import http.client
import json
import os
import threading
from types import SimpleNamespace
import pytest
from companion_server import CompanionHandler, CompanionServer
from dashboard_server import DashboardAlreadyRunning


@pytest.fixture
def http_server():
    server = CompanionServer(('127.0.0.1', 0), CompanionHandler)
    server.bridge_token = 'test-token'
    server.bridge = SimpleNamespace(submit=lambda p: {'status': 'submitted'}, list=lambda: [])
    thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
    try:
        yield server
    finally:
        if thread.is_alive():
            server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def request(server, method='POST', path='/bridge/orders', body='{}', headers=None):
    conn = http.client.HTTPConnection('127.0.0.1', server.server_address[1], timeout=3)
    conn.request(method, path, body=body, headers=headers or {})
    response = conn.getresponse(); data = response.read(); code = response.status
    conn.close(); return code, data


def test_missing_token_denied(http_server):
    assert request(http_server)[0] == 403


@pytest.mark.parametrize('headers', [{'Origin': 'https://evil.example'}, {'Origin': 'null'}, {'Host': 'evil.example'}])
def test_foreign_origin_or_host_denied(http_server, headers):
    headers.update({'X-Solomon-Bridge': 'test-token', 'Content-Type': 'application/json'})
    assert request(http_server, headers=headers)[0] == 403


def test_authenticated_json_accepted(http_server):
    code, body = request(http_server, headers={'X-Solomon-Bridge': 'test-token', 'Content-Type': 'application/json'})
    assert code == 202 and json.loads(body)['status'] == 'submitted'


def test_wrong_content_type_and_oversize_rejected(http_server):
    assert request(http_server, headers={'X-Solomon-Bridge': 'test-token'})[0] == 400
    assert request(http_server, body=' ' * 32001, headers={'X-Solomon-Bridge': 'test-token', 'Content-Type': 'application/json'})[0] == 400


def test_read_bridge_requires_token(http_server):
    assert request(http_server, 'GET', '/bridge/status')[0] == 403


def test_console_static_served(http_server):
    assert request(http_server, 'GET', '/')[0] == 403        # v3.2.0: the console needs a session
    code, body = request(http_server, 'GET', '/', headers={'Cookie': 'director_session=test-token'})
    assert code == 200 and 'AI DEV 작업실'.encode() in body
    assert request(http_server, 'GET', '/console.js')[0] == 200


@pytest.mark.skipif(os.name != 'posix', reason='POSIX socket address reuse')
def test_companion_can_restart_but_cannot_bind_twice(http_server):
    address = http_server.server_address
    assert request(http_server, 'GET', '/')[0] == 403
    with pytest.raises(DashboardAlreadyRunning):
        CompanionServer(address, CompanionHandler)
    http_server.shutdown()
    http_server.server_close()
    with CompanionServer(address, CompanionHandler) as restarted:
        assert restarted.server_address == address
