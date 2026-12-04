"""The HTTP guard rejects before body dispatch and preserves streaming frames."""
import unittest

from http_auth import AgentHTTPAuth, HEADER, REQUEST_ID, SERVICE_ID


class HTTPAuthTests(unittest.IsolatedAsyncioTestCase):
    async def test_missing_wrong_and_duplicate_tokens_never_dispatch_or_read_body(self):
        async def forbidden(*args):
            self.fail('unauthenticated request reached the application or body reader')
        guard = AgentHTTPAuth(forbidden, 'private-fixture-token' * 2)
        for headers in ([], [(HEADER, b'wrong')], [(HEADER, guard.token), (HEADER, guard.token)]):
            sent = []
            async def send(event):
                sent.append(event)
            await guard({'type': 'http', 'headers': headers}, forbidden, send)
            self.assertEqual(sent[0]['status'], 401)
            self.assertEqual(sent[1]['body'], b'unauthorized')

    async def test_authorized_request_preserves_body_and_streamed_frames(self):
        expected = [
            {'type': 'http.response.start', 'status': 200, 'headers': [(b'content-type', b'text/event-stream')]},
            {'type': 'http.response.body', 'body': b'data: first\n\n', 'more_body': True},
            {'type': 'http.response.body', 'body': b'data: second\n\n', 'more_body': False},
        ]
        body = {'type': 'http.request', 'body': b'exact request', 'more_body': False}
        received = []
        delivered = []
        async def receive():
            received.append(True)
            return body
        async def send(event):
            delivered.append(event)
        async def application(scope, real_receive, real_send):
            self.assertIs(await real_receive(), body)
            for event in expected:
                await real_send(event)
                self.assertIs(delivered[-1], event)
        guard = AgentHTTPAuth(application, 'private-fixture-token' * 2)
        await guard({'type': 'http', 'headers': [(HEADER, guard.token)]}, receive, send)
        self.assertEqual(received, [True])
        self.assertEqual(delivered, expected)

    async def test_native_lifespan_passes_through(self):
        called = []
        async def app(scope, receive, send):
            called.append(scope)
        scope = {'type': 'lifespan'}
        await AgentHTTPAuth(app, 'private-fixture-token' * 2)(scope, None, None)
        self.assertEqual(called, [scope])

    async def test_authenticated_identity_survives_gateway_rewrite_without_mutating_scope(self):
        delivered = []
        async def app(scope, receive, send):
            delivered.append(scope)
        guard = AgentHTTPAuth(app, 'private-fixture-token' * 2)
        headers = [(HEADER, guard.token), (b'x-request-id', b'gateway-generated'),
                   (REQUEST_ID, b'aries-call-1'), (b'x-session-id', b'native-session')]
        scope = {'type': 'http', 'headers': headers}
        await guard(scope, None, None)
        self.assertEqual(delivered[0]['headers'], [(HEADER, guard.token),
                         (b'x-session-id', b'native-session'), (b'x-request-id', b'aries-call-1')])
        self.assertIs(scope['headers'], headers)
        self.assertEqual(headers[1], (b'x-request-id', b'gateway-generated'))

    async def test_ambiguous_application_identity_never_dispatches(self):
        async def forbidden(*args):
            self.fail('ambiguous identity dispatched')
        guard = AgentHTTPAuth(forbidden, 'private-fixture-token' * 2)
        for extra in ([(REQUEST_ID, b'')], [(REQUEST_ID, b'one'), (REQUEST_ID, b'two')],
                      [(SERVICE_ID, b'')], [(SERVICE_ID, b'one'), (SERVICE_ID, b'two')]):
            sent = []
            async def send(event):
                sent.append(event)
            await guard({'type': 'http', 'headers': [(HEADER, guard.token)] + extra}, forbidden, send)
            self.assertEqual(sent[0]['status'], 400)

    async def test_cloud_service_header_does_not_select_another_native_tenant(self):
        delivered = []
        async def app(scope, receive, send):
            delivered.append(scope)
        guard = AgentHTTPAuth(app, 'private-fixture-token' * 2)
        headers = [(HEADER, guard.token), (b'X-Service-Id', b'cloud-sandbox-route'),
                   (SERVICE_ID, b'default'), (b'x-agent-id', b'default'),
                   (b'x-workspace-key', b'default'), (REQUEST_ID, b'caller-session'),
                   (b'x-request-id', b'cloud-request')]
        scope = {'type': 'http', 'headers': headers}
        await guard(scope, None, None)
        actual = dict(delivered[0]['headers'])
        self.assertEqual(actual[b'x-service-id'], b'default')
        self.assertEqual(actual[b'x-request-id'], b'caller-session')
        self.assertEqual(actual[b'x-agent-id'], b'default')
        self.assertEqual(actual[b'x-workspace-key'], b'default')
        self.assertNotIn(SERVICE_ID, actual)
        self.assertNotIn(REQUEST_ID, actual)
        self.assertIs(scope['headers'], headers)
        self.assertEqual(headers[1], (b'X-Service-Id', b'cloud-sandbox-route'))


if __name__ == '__main__':
    unittest.main()
