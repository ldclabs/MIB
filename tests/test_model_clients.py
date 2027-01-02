from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from mib_runner.model_clients import (
    GeminiGenerateContentClient,
    HttpJsonModelClient,
    build_model_client,
)
from mib_runner.same_model_agent import InvocationRecorder
from paths import TCP_BIND_AVAILABLE, TCP_BIND_REASON


class Handler(BaseHTTPRequestHandler):
    seen = []
    def do_POST(self):
        n = int(self.headers.get('Content-Length', '0'))
        payload = json.loads(self.rfile.read(n))
        Handler.seen.append(payload)
        body = json.dumps({
            'text': '{"type":"message","content":"ok"}',
            'usage': {'input_tokens': 10, 'output_tokens': 3},
            'metadata': {'test': True},
        }).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    def log_message(self, *args):
        pass


@pytest.mark.skipif(not TCP_BIND_AVAILABLE, reason=TCP_BIND_REASON)
def test_http_json_model_contract_is_stateless_request_shape():
    Handler.seen = []
    server = HTTPServer(('127.0.0.1', 0), Handler)
    th = threading.Thread(target=server.serve_forever, daemon=True)
    th.start()
    try:
        endpoint = f'http://127.0.0.1:{server.server_address[1]}/complete'
        c = HttpJsonModelClient(endpoint=endpoint, model_id='fixed-model')
        out = c.complete(
            messages=[{'role':'system','content':'s'},{'role':'user','content':'u'}],
            parameters={'temperature':0,'seed':7}, request_id='r1'
        )
        assert json.loads(out.text)['content'] == 'ok'
        assert out.usage['input_tokens'] == 10
        assert Handler.seen == [{
            'model':'fixed-model',
            'messages':[{'role':'system','content':'s'},{'role':'user','content':'u'}],
            'parameters':{'temperature':0,'seed':7},
            'request_id':'r1',
        }]
    finally:
        server.shutdown(); server.server_close()


class GeminiHandler(BaseHTTPRequestHandler):
    seen: list[dict] = []
    responses: list[dict] = []

    def do_POST(self):
        n = int(self.headers.get('Content-Length', '0'))
        payload = json.loads(self.rfile.read(n))
        GeminiHandler.seen.append({
            'path': self.path,
            'api_key': self.headers.get('x-goog-api-key'),
            'request_id': self.headers.get('X-MIB-Request-ID'),
            'payload': payload,
        })
        resp = GeminiHandler.responses.pop(0) if GeminiHandler.responses else {
            'candidates': [{
                'content': {
                    'role': 'model',
                    'parts': [
                        {'thought': True, 'thoughtSignature': 'sig_abc', 'text': 'internal reasoning'},
                        {'text': '{"type":"message","content":"gemini-ok","value":null}'},
                    ],
                },
                'finishReason': 'STOP',
            }],
            'usageMetadata': {
                'promptTokenCount': 250,
                'cachedContentTokenCount': 150,
                'thoughtsTokenCount': 96,
                'candidatesTokenCount': 14,
                'totalTokenCount': 360,
            },
            'responseId': 'resp-123',
            'modelVersion': 'gemini-helium-001',
        }
        body = json.dumps(resp).encode('utf-8')
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.mark.skipif(not TCP_BIND_AVAILABLE, reason=TCP_BIND_REASON)
def test_gemini_generate_content_client_wire_contract_and_telemetry(monkeypatch):
    GeminiHandler.seen = []
    GeminiHandler.responses = [
        # Call 1: proto3 omits zero cachedContentTokenCount on initial cache miss
        {
            'candidates': [{
                'content': {
                    'role': 'model',
                    'parts': [
                        {'thought': True, 'thoughtSignature': 'sig_1', 'text': 'step 1'},
                        {'text': '{"type":"message","content":"first","value":null}'},
                    ],
                },
                'finishReason': 'STOP',
            }],
            'usageMetadata': {
                'promptTokenCount': 200,
                'thoughtsTokenCount': 80,
                'candidatesTokenCount': 12,
                'totalTokenCount': 292,
            },
            'responseId': 'g-1',
            'modelVersion': 'gemini-helium',
        },
        # Call 2: implicit cache hit + json_schema mode + multi-turn parse-repair assistant role
        {
            'candidates': [{
                'content': {
                    'role': 'model',
                    'parts': [
                        {'text': '{"type":"structured","content":null,"value":{"value":"42","status":"known","confidence":1.0}}'},
                    ],
                },
                'finishReason': 'STOP',
            }],
            'usageMetadata': {
                'promptTokenCount': 240,
                'cachedContentTokenCount': 180,
                'candidatesTokenCount': 20,
                'totalTokenCount': 260,
            },
            'responseId': 'g-2',
            'modelVersion': 'gemini-helium',
        },
    ]
    monkeypatch.setenv('TEST_GEMINI_API_KEY', 'unit-test-placeholder-token')
    server = HTTPServer(('127.0.0.1', 0), GeminiHandler)
    th = threading.Thread(target=server.serve_forever, daemon=True)
    th.start()
    try:
        base_url = f'http://127.0.0.1:{server.server_address[1]}/v1beta/models'
        client = build_model_client({
            'client': 'gemini_generate_content',
            'endpoint': base_url,
            'model_id': 'gemini-helium',
            'api_key_env': 'TEST_GEMINI_API_KEY',
            'thinking_config': {'thinking_level': 'low'},
        })
        assert client.identity() == {
            'client': 'gemini_generate_content',
            'model_id': 'gemini-helium',
            'endpoint': f'{base_url}/gemini-helium:generateContent',
        }

        out1 = client.complete(
            messages=[
                {'role': 'system', 'content': 'sys-A'},
                {'role': 'system', 'content': 'sys-B'},
                {'role': 'user', 'content': 'question 1'},
            ],
            parameters={
                'temperature': 0,
                'max_tokens': 4096,
                'seed': 12345,
                'response_format': {'type': 'json_object'},
            },
            request_id='req-1',
        )
        assert json.loads(out1.text)['content'] == 'first'
        assert 'step 1' not in out1.text
        assert out1.usage['input_tokens'] == 200
        assert out1.usage['cached_input_tokens'] == 0
        assert out1.usage['uncached_input_tokens'] == 200
        assert out1.usage['reasoning_tokens'] == 80
        assert out1.usage['visible_output_tokens'] == 12
        assert out1.usage['output_tokens'] == 92

        schema = {'type': 'object', 'properties': {'type': {'type': 'string'}}}
        out2 = client.complete(
            messages=[
                {'role': 'system', 'content': 'sys-A'},
                {'role': 'user', 'content': 'question 2'},
                {'role': 'assistant', 'content': 'bad json'},
                {'role': 'user', 'content': 'repair json'},
            ],
            parameters={
                'temperature': 0,
                'response_format': {'type': 'json_schema', 'json_schema': {'name': 'r', 'schema': schema}},
                'thinkingConfig': {'thinkingLevel': 'MEDIUM', 'includeThoughts': False},
            },
            request_id='req-2',
        )
        assert json.loads(out2.text)['value']['value'] == '42'
        assert out2.usage['input_tokens'] == 240
        assert out2.usage['cached_input_tokens'] == 180
        assert out2.usage['uncached_input_tokens'] == 60
        assert out2.usage['reasoning_tokens'] == 0
        assert out2.usage['visible_output_tokens'] == 20
        assert out2.usage['output_tokens'] == 20

        # Recorder aggregation must preserve complete non-null token_breakdown across mixed cache/thought calls
        rec = InvocationRecorder()
        rec.record_call({'usage': out1.usage})
        rec.record_call({'usage': out2.usage})
        tb = rec.summary()['token_breakdown']
        assert tb == {
            'uncached_input_tokens': 260.0,
            'cached_input_tokens': 180.0,
            'reasoning_tokens': 80.0,
            'visible_output_tokens': 32.0,
        }

        assert len(GeminiHandler.seen) == 2
        req1 = GeminiHandler.seen[0]
        assert req1['path'] == '/v1beta/models/gemini-helium:generateContent'
        assert req1['api_key'] == 'unit-test-placeholder-token'
        assert req1['request_id'] == 'req-1'
        assert req1['payload']['systemInstruction'] == {'parts': [{'text': 'sys-A\n\nsys-B'}]}
        assert req1['payload']['contents'] == [{'role': 'user', 'parts': [{'text': 'question 1'}]}]
        assert req1['payload']['generationConfig'] == {
            'temperature': 0.0,
            'maxOutputTokens': 4096,
            'seed': 12345,
            'responseMimeType': 'application/json',
            'thinkingConfig': {'thinkingLevel': 'LOW'},
        }

        req2 = GeminiHandler.seen[1]['payload']
        assert [c['role'] for c in req2['contents']] == ['user', 'model', 'user']
        assert req2['generationConfig']['responseMimeType'] == 'application/json'
        assert req2['generationConfig']['responseJsonSchema'] == schema
        assert req2['generationConfig']['thinkingConfig'] == {
            'thinkingLevel': 'MEDIUM',
            'includeThoughts': False,
        }
    finally:
        server.shutdown()
        server.server_close()


def test_gemini_generate_content_security_and_error_guards(monkeypatch):
    # Reject URL query ?key=... credential leakage
    with pytest.raises(RuntimeError, match="query parameter 'key'"):
        GeminiGenerateContentClient(
            endpoint='https://generativelanguage.googleapis.com/v1beta/models?key=secret',
            model_id='gemini-helium',
        )
    # Reject non-TLS remote endpoint when api_key_env is configured
    monkeypatch.setenv('TEST_GEMINI_API_KEY', 'unit-test-placeholder-token')
    with pytest.raises(RuntimeError, match='use https'):
        GeminiGenerateContentClient(
            endpoint='http://example.com/v1beta/models',
            model_id='gemini-helium',
            api_key_env='TEST_GEMINI_API_KEY',
        )
    # Reject ambiguous auth headers
    with pytest.raises(RuntimeError, match='unambiguous'):
        GeminiGenerateContentClient(
            endpoint='https://generativelanguage.googleapis.com/v1beta/models',
            model_id='gemini-helium',
            api_key_env='TEST_GEMINI_API_KEY',
            headers={'x-goog-api-key': 'other'},
        )


@pytest.mark.skipif(not TCP_BIND_AVAILABLE, reason=TCP_BIND_REASON)
def test_gemini_generate_content_rejects_blocked_or_thought_only_responses():
    GeminiHandler.seen = []
    GeminiHandler.responses = [
        {'promptFeedback': {'blockReason': 'SAFETY'}},
        {
            'candidates': [{
                'content': {
                    'role': 'model',
                    'parts': [{'thought': True, 'text': 'ran out of budget thinking'}],
                },
                'finishReason': 'MAX_TOKENS',
            }],
        },
    ]
    server = HTTPServer(('127.0.0.1', 0), GeminiHandler)
    th = threading.Thread(target=server.serve_forever, daemon=True)
    th.start()
    try:
        endpoint = f'http://127.0.0.1:{server.server_address[1]}/v1beta/models/gemini-helium:generateContent'
        client = GeminiGenerateContentClient(endpoint=endpoint, model_id='gemini-helium')
        with pytest.raises(RuntimeError, match='prompt blocked: SAFETY'):
            client.complete(
                messages=[{'role': 'user', 'content': 'blocked'}],
                parameters={},
                request_id='r-block',
            )
        with pytest.raises(RuntimeError, match='no visible output text'):
            client.complete(
                messages=[{'role': 'user', 'content': 'exhausted'}],
                parameters={},
                request_id='r-empty',
            )
        with pytest.raises(ValueError, match='non-system message'):
            client.complete(
                messages=[{'role': 'system', 'content': 'only system'}],
                parameters={},
                request_id='r-sys',
            )
    finally:
        server.shutdown()
        server.server_close()
