"""Per-attempt HTTP authentication without buffering native HTTP/SSE traffic."""
import hmac
import json
import os
from pathlib import Path

HEADER = b'x-aries-agent-token'
REQUEST_ID = b'x-aries-request-id'
SERVICE_ID = b'x-aries-service-id'


class AgentHTTPAuth:
    def __init__(self, app, token):
        self.app = app
        self.token = token.encode('ascii')

    async def __call__(self, scope, receive, send):
        if scope['type'] == 'http':
            values = [value for name, value in scope.get('headers', []) if name.lower() == HEADER]
            if len(values) != 1 or not hmac.compare_digest(values[0], self.token):
                await send({'type': 'http.response.start', 'status': 401,
                            'headers': [(b'content-type', b'text/plain')]})
                await send({'type': 'http.response.body', 'body': b'unauthorized'})
                return
            for application_header, native_header in (
                    (REQUEST_ID, b'x-request-id'), (SERVICE_ID, b'x-service-id')):
                values = [value for name, value in scope.get('headers', [])
                          if name.lower() == application_header]
                if not values:
                    continue
                if len(values) != 1 or not values[0]:
                    await send({'type': 'http.response.start', 'status': 400, 'headers': []})
                    await send({'type': 'http.response.body', 'body': b'invalid application request identity'})
                    return
                # Provider routing headers are not Jiuwen request/tenant IDs.
                scope = {**scope, 'headers': [
                    (name, value) for name, value in scope.get('headers', [])
                    if name.lower() not in (native_header, application_header)
                ] + [(native_header, values[0])]}
        await self.app(scope, receive, send)


async def register_extensions(registry):
    from jiuwenswarm.server import agent_http_routes
    token = json.loads(Path(__file__).with_name('binding.json').read_text())['token']
    if not isinstance(token, str) or len(token) < 32 or not token.isascii():
        raise RuntimeError('invalid private Agent HTTP token')
    original = agent_http_routes.build_fastapi_app
    agent_http_routes.build_fastapi_app = lambda server: AgentHTTPAuth(original(server), token)
    # Native extension loading logs failures and continues. Keep HTTP disabled
    # until the guard is installed, so a failed load cannot open an anonymous API.
    os.environ['AGENT_HTTP_ENABLED'] = 'true'
