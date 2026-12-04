"""Run explicitly with image8's Jiuwen venv; no server, cloud or model calls.

Uses installed native HTTP parsing and AgentRequest construction, not stubs.
Keep this separate from the dependency-free host HTTP guard tests.
"""
import json
import unittest

from http_auth import AgentHTTPAuth, HEADER, REQUEST_ID, SERVICE_ID


class NativeHTTPIdentityTests(unittest.IsolatedAsyncioTestCase):
    async def test_gateway_tenant_control_and_authenticated_default_restoration(self):
        from starlette.requests import Request
        from jiuwenswarm.server.agent_http_routes import (
            collect_params, request_context, wants_stream,
        )
        from jiuwenswarm.server.agent_http_server import build_agent_request

        params = {'query': '合成身份检查', 'enable_streaming': True,
                  'nested': {'retained': [0, False, '']}}
        raw_body = json.dumps(params, ensure_ascii=False).encode('utf-8')
        token = 'private-native-identity-fixture-token'
        headers = [
            (HEADER, token.encode('ascii')),
            (b'x-request-id', b'gateway-request'),
            (REQUEST_ID, b'caller-request'),
            (b'x-service-id', b'gateway-service'),
            (SERVICE_ID, b'default'),
            (b'x-session-id', b'header-session'),
            (b'x-channel-id', b'web'),
            (b'x-agent-id', b'fixture-agent'),
            (b'x-workspace-key', b'fixture-workspace'),
            (b'x-user-id', b'fixture-user'),
            (b'x-bot-id', b'fixture-bot'),
            (b'content-type', b'application/json'),
            (b'accept', b'text/event-stream'),
        ]
        for path_session in (None, 'path-session'):
            with self.subTest(path_session=path_session):
                scope = dict(type='http', http_version='1.1', method='POST',
                             scheme='http', path='/api/v1/chat/fixture',
                             query_string=b'', headers=list(headers),
                             path_params={} if path_session is None else
                             {'session_id': path_session})
                observed = []
                reads = []

                async def application(actual_scope, receive, send):
                    request = Request(actual_scope, receive)
                    self.assertEqual(await request.body(), raw_body)
                    body = await collect_params(request)
                    ctx = request_context(request)
                    native = build_agent_request(
                        method='chat.send', params=body, request_id=ctx.request_id,
                        session_id=ctx.session_id, channel_id=ctx.channel_id,
                        user_id=ctx.user_id, routing=ctx.routing,
                        tenant_ids=ctx.tenant_ids, request_ext=ctx.request_ext,
                        is_stream=wants_stream(request, body),
                    )
                    observed.append((ctx, native))

                async def receive():
                    reads.append(True)
                    return dict(type='http.request', body=raw_body, more_body=False)

                async def no_response(event):
                    self.fail('authenticated native parsing unexpectedly rejected the request')

                # Native parsing ignores the ARIES headers until the guard
                # restores them: this is the actual gateway collision control.
                await application(scope, receive, no_response)
                guard = AgentHTTPAuth(application, token)
                await guard(scope, receive, no_response)
                self.assertEqual(reads, [True, True])
                original, restored = observed
                self.assertEqual(original[0].tenant_ids['service_id'], 'gateway-service')
                self.assertEqual(original[1].service_id, 'gateway-service')
                self.assertEqual(original[1].request_id, 'gateway-request')
                self.assertEqual(restored[0].tenant_ids['service_id'], 'default')
                self.assertEqual(restored[1].service_id, 'default')
                self.assertEqual(restored[1].request_id, 'caller-request')

                expected_params = dict(scope['path_params'], **params)
                for ctx, native in observed:
                    self.assertEqual(ctx.session_id, path_session or 'header-session')
                    self.assertEqual(native.session_id, ctx.session_id)
                    self.assertEqual(native.channel_id, 'web')
                    self.assertEqual(native.agent_id, 'fixture-agent')
                    self.assertEqual(native.workspace_key, 'fixture-workspace')
                    self.assertEqual(native.req_method.value, 'chat.send')
                    self.assertEqual(native.params, expected_params)
                    self.assertTrue(native.is_stream)
                    self.assertEqual(native.metadata, {
                        'user_id': 'fixture-user', 'routing': {'bot_id': 'fixture-bot'},
                    })
                self.assertEqual(scope['headers'], headers)
                self.assertEqual(original[0].routing, restored[0].routing)
                self.assertEqual(original[0].request_ext, restored[0].request_ext)


if __name__ == '__main__':
    unittest.main()
