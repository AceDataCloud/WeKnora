"""Verify native MCP setup with ten exact inventories in the stable Lite API."""

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import runpy
import secrets
import sys
import tempfile
from threading import Thread


HERE = Path(__file__).parent
ROOT = Path(sys.argv[1]).resolve()
RESULT = Path(sys.argv[3]).resolve()
WebUI = runpy.run_path(str(HERE / 'weknora-host-fixture.py'))['WebUI']
PRODUCTS = json.loads((HERE / 'weknora-media-inventories.json').read_bytes())
METADATA = {row['slug']: row for row in PRODUCTS}
TOKENS = {row['slug']: secrets.token_hex(18) for row in PRODUCTS}
CALLS = []


class Fixture(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def reply(self, body, status=200):
        raw = json.dumps(body).encode() if body is not None else b''
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        self.reply(None, 405)

    def do_POST(self):
        slug = self.path.strip('/').split('/')[0]
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        method = body.get('method')
        has_expected_key = slug in TOKENS and self.headers.get('Authorization') == 'Bearer ' + TOKENS[slug]
        CALLS.append({'service': slug, 'method': method, 'correct_bearer': has_expected_key})
        if not has_expected_key:
            self.reply({'error': 'synthetic credentials required'}, 401)
            return
        data = METADATA[slug]
        if method == 'initialize':
            result = {'protocolVersion': body['params']['protocolVersion'], 'capabilities': {'tools': {}},
                      'serverInfo': {'name': data['hosted_server_name'], 'version': 'fixture'}}
        elif method == 'tools/list':
            result = {'tools': [{'name': name, 'description': 'Synthetic tool discovery fixture',
                                 'inputSchema': {'type': 'object'}} for name in data['tools']]}
        elif method == 'notifications/initialized':
            self.reply(None, 202)
            return
        else:
            self.reply({'error': 'fixture supports tool discovery only'}, 400)
            return
        self.reply({'jsonrpc': '2.0', 'id': body['id'], 'result': result})


def visible_data(ui, method, path, body=None):
    result = ui.request(method, path, body)
    for token in TOKENS.values():
        assert token not in json.dumps(result), 'MCP credential echoed to client'
    return result


def main():
    server = ThreadingHTTPServer(('127.0.0.1', 0), Fixture)
    worker = Thread(target=server.serve_forever, daemon=True)
    worker.start()
    report = {'source_ref': (ROOT / 'source-ref.txt').read_text().strip(), 'version': (ROOT / 'version.txt').read_text().strip(),
              'cases': [], 'real_tool_calls': 0, 'paid_calls': 0}
    try:
        with tempfile.TemporaryDirectory() as work_path:
            work = Path(work_path)
            for name in ('config', 'migrations'):
                (work / name).symlink_to(ROOT / name, target_is_directory=True)
            ui = WebUI(work)
            login = {'email': 'weknora-mcp-fixture@example.com', 'password': 'Fixture1-' + secrets.token_hex(10)}
            with ui.running():
                ui.request('POST', '/auth/register', {'username': 'weknora-mcp-fixture', **login}, expect=201)
                ui.token = ui.request('POST', '/auth/login', login)['token']
                assert ui.request('GET', '/system/info')['data']['edition'] == 'lite'
                initial_services = ui.request('GET', '/mcp-services')['data'] or []
                assert all(row['name'] not in {x['name'] for x in PRODUCTS} for row in initial_services)
                for product in PRODUCTS:
                    slug = product['slug']
                    url = f'http://127.0.0.1:{server.server_port}/{slug}/mcp'
                    created = visible_data(ui, 'POST', '/mcp-services', {'name': product['name'], 'url': url,
                        'transport_type': 'http-streamable',
                        'auth_config': {'auth_type': 'api_key', 'api_key_header': 'Authorization'}})['data']
                    base = '/mcp-services/' + created['id']
                    denied = visible_data(ui, 'POST', base + '/test', {})['data']
                    assert not denied['success'], slug
                    visible_data(ui, 'PUT', base + '/credentials', {'api_key': 'Bearer ' + TOKENS[slug]})
                    accepted = visible_data(ui, 'POST', base + '/test', {})['data']
                    assert accepted['success'], (slug, accepted)
                    listed = visible_data(ui, 'GET', base + '/tools')['data']
                    assert {row['name'] for row in listed} == set(product['tools']), (slug, listed)
                    report['cases'].append({'slug': slug, 'service_id': created['id'], 'native_name': created['name'],
                                            'tool_names': sorted(row['name'] for row in listed),
                                            'before_credentials_failed': True, 'after_credentials_connected': True})

            with ui.running():
                ui.token = ui.request('POST', '/auth/login', login)['token']
                for row in report['cases']:
                    path = '/mcp-services/' + row['service_id']
                    stored = visible_data(ui, 'GET', path)['data']
                    assert stored['name'] == row['native_name'] and stored['auth_config']['auth_type'] == 'api_key'
                    assert stored['auth_config']['api_key_header'] == 'Authorization'
                    listed = visible_data(ui, 'GET', path + '/tools')['data']
                    assert sorted(tool['name'] for tool in listed) == row['tool_names']
                    row['connected_after_restart'] = True

        assert len(report['cases']) == len(PRODUCTS) == 10
        assert all(any(call['service'] == row['slug'] and call['correct_bearer'] and call['method'] == 'tools/list'
                       for call in CALLS) for row in report['cases'])
        observed_methods = {row['method'] for row in CALLS}
        assert observed_methods <= {'server/discover', 'initialize', 'tools/list', 'notifications/initialized',
                                    'resources/list', 'prompts/list'}, observed_methods
        report['fixture_metadata_requests'] = len(CALLS)
        report['fixture_request_methods'] = sorted(observed_methods)
        report['bearer_credentials_redacted'] = True
        report['released_ui_credential_strategy'] = 'api_key Authorization header with a Bearer value'
        report['sqlite_records_persisted_after_restart'] = True
        RESULT.write_text(json.dumps(report, indent=2) + '\n')
        print(json.dumps({'cases': len(report['cases']), 'fixture_metadata_requests': len(CALLS), 'paid_calls': 0}))
    finally:
        server.shutdown()
        server.server_close()
        worker.join()


if __name__ == '__main__':
    main()
