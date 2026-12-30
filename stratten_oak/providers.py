"""Interchangeable, bounded text providers; activation/accounting stay with the broker.

Adapters never grant worker tools, choose fallback routes, retry an uncertain
request, or read credentials from the environment. Cloud dispatch additionally
requires explicit activation and a trusted admission callback. The caller must
reserve usage before dispatch, settle reported usage, and preserve UNKNOWN on
transport/schema failure. LocalDevelopment remains the local admission owner.

Wire contracts: docs.ollama.com/api/generate; developers.openai.com/api/reference/
resources/responses/methods/create; platform.claude.com/docs/en/api/messages/create.
"""
from dataclasses import dataclass, field
import http.client
import ipaddress
import json
import re
from typing import Protocol


DEFAULT_LOCAL_MODEL = 'qwen2.5:0.5b'
ENDPOINTS = {'openai': ('api.openai.com', '/v1/responses'),
             'anthropic': ('api.anthropic.com', '/v1/messages')}
MAX_WIRE_BYTES = 65536


class ProviderDenied(ValueError):
    pass


def _model(value):
    if type(value) is not str or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}', value):
        raise ProviderDenied('PROVIDER_MODEL_INVALID')
    return value


def _count(value):
    if type(value) is not int or not 0 <= value <= 10_000_000:
        raise ProviderDenied('PROVIDER_USAGE_INVALID')
    return value


@dataclass(frozen=True)
class GenerationRequest:
    prompt: str = field(repr=False)
    max_output_tokens: int = 96
    context_tokens: int = 1024
    system: str = field(default='', repr=False)

    def validate(self):
        if type(self.prompt) is not str or not self.prompt or type(self.system) is not str:
            raise ProviderDenied('PROVIDER_PROMPT_INVALID')
        if len((self.prompt + self.system).encode('utf-8')) > 16384:
            raise ProviderDenied('PROVIDER_PROMPT_LIMIT')
        if type(self.max_output_tokens) is not int or not 16 <= self.max_output_tokens <= 4096:
            raise ProviderDenied('PROVIDER_OUTPUT_LIMIT')
        if type(self.context_tokens) is not int or not 128 <= self.context_tokens <= 8192:
            raise ProviderDenied('PROVIDER_CONTEXT_LIMIT')
        if self.max_output_tokens > self.context_tokens:
            raise ProviderDenied('PROVIDER_CONTEXT_LIMIT')
        return self


@dataclass(frozen=True)
class GenerationResult:
    provider: str
    model: str
    text: str = field(repr=False)
    input_tokens: int
    output_tokens: int


class LLMProvider(Protocol):
    name: str
    model: str

    def generate(self, request: GenerationRequest) -> GenerationResult: ...


def _result(provider, model, text, input_tokens, output_tokens):
    if type(text) is not str or len(text.encode('utf-8')) > 32768:
        raise ProviderDenied('PROVIDER_OUTPUT_INVALID')
    return GenerationResult(provider, model, text, _count(input_tokens), _count(output_tokens))


def cloud_json(host, path, payload, headers, *, timeout=60, maximum=MAX_WIRE_BYTES):
    """One verified-TLS request to a fixed vendor endpoint; no redirect/retry."""
    if (host, path) not in ENDPOINTS.values():
        raise ProviderDenied('PROVIDER_ENDPOINT_DENIED')
    wire = json.dumps(payload, allow_nan=False).encode('utf-8')
    if len(wire) > MAX_WIRE_BYTES:
        raise ProviderDenied('PROVIDER_REQUEST_LIMIT')
    connection = http.client.HTTPSConnection(host, timeout=timeout)
    try:
        connection.connect()
        if not ipaddress.ip_address(connection.sock.getpeername()[0]).is_global:
            raise ProviderDenied('PROVIDER_PEER_DENIED')
        connection.request('POST', path, wire, {'Content-Type': 'application/json', **headers})
        response = connection.getresponse()
        if response.status != 200:
            raise ProviderDenied('PROVIDER_REQUEST_REJECTED')
        if response.getheader('Content-Type', '').split(';')[0].strip() != 'application/json':
            raise ProviderDenied('PROVIDER_CONTENT_TYPE_INVALID')
        data = response.read(maximum + 1)
        if len(data) > maximum:
            raise ProviderDenied('PROVIDER_RESPONSE_LIMIT')
        result = json.loads(data)
        if type(result) is not dict:
            raise ProviderDenied('PROVIDER_RESPONSE_INVALID')
        return result
    except ProviderDenied:
        raise
    except (OSError, ValueError, http.client.HTTPException):
        # Never expose response bodies, prompt text, or authentication headers.
        raise ProviderDenied('PROVIDER_TRANSPORT_FAILED') from None
    finally:
        connection.close()


class OllamaProvider:
    name = 'ollama'

    def __init__(self, *, model=DEFAULT_LOCAL_MODEL, transport=None):
        self.model = _model(model)
        if transport is None:
            from .local_model import request_json
            transport = request_json
        self.transport = transport

    def generate_wire(self, payload):
        """Preserve the existing metered probe response for settle/validation.

        This method performs no health admission or ledger mutation: callers
        retain the existing LocalDevelopment preflight and reservation path.
        """
        allowed = {'model', 'prompt', 'raw', 'format', 'stream', 'think', 'keep_alive', 'options'}
        if type(payload) is not dict or set(payload) - allowed or payload.get('model') != self.model:
            raise ProviderDenied('LOCAL_PROVIDER_PAYLOAD_INVALID')
        options = payload.get('options')
        if type(options) is not dict or set(options) != {'num_ctx', 'num_predict', 'num_thread', 'num_gpu', 'temperature', 'seed'}:
            raise ProviderDenied('LOCAL_PROVIDER_OPTIONS_INVALID')
        if (type(options['num_ctx']) is not int or not 128 <= options['num_ctx'] <= 1024
            or type(options['num_predict']) is not int or not 16 <= options['num_predict'] <= 96
            or options['num_thread'] != 2 or options['num_gpu'] != 0
            or options['temperature'] != 0 or options['seed'] != 7
            or any(type(options[k]) is not int for k in ('num_thread', 'num_gpu', 'temperature', 'seed'))):
            raise ProviderDenied('LOCAL_PROVIDER_OPTIONS_INVALID')
        if payload.get('stream') is not False or payload.get('think') is not False or payload.get('raw') is not True or type(payload.get('keep_alive')) is not int or payload['keep_alive'] != 0:
            raise ProviderDenied('LOCAL_PROVIDER_OPTIONS_INVALID')
        GenerationRequest(payload.get('prompt'), options['num_predict'], options['num_ctx']).validate()
        if 'format' in payload and type(payload['format']) is not dict:
            raise ProviderDenied('LOCAL_PROVIDER_FORMAT_INVALID')
        try:
            wire = json.dumps(payload, allow_nan=False).encode('utf-8')
        except (TypeError, ValueError, RecursionError):
            raise ProviderDenied('LOCAL_PROVIDER_PAYLOAD_INVALID') from None
        if len(wire) > MAX_WIRE_BYTES:
            raise ProviderDenied('PROVIDER_REQUEST_LIMIT')
        return self.transport('POST', '/api/generate', payload, timeout=60)

    def generate(self, request):
        if not isinstance(request, GenerationRequest):
            raise ProviderDenied('TYPED_PROVIDER_REQUEST_REQUIRED')
        request.validate()
        if request.context_tokens > 1024 or request.max_output_tokens > 96:
            raise ProviderDenied('LOCAL_PROVIDER_LIMIT')
        prompt = request.prompt if not request.system else request.system + '\n\n' + request.prompt
        payload = {'model': self.model, 'prompt': prompt, 'raw': True, 'stream': False,
                   'think': False, 'keep_alive': 0,
                   'options': {'num_ctx': request.context_tokens, 'num_predict': request.max_output_tokens,
                               'num_thread': 2, 'num_gpu': 0, 'temperature': 0, 'seed': 7}}
        response = self.generate_wire(payload)
        if type(response) is not dict or response.get('done') is not True or response.get('model') != self.model:
            raise ProviderDenied('PROVIDER_RESPONSE_INVALID')
        inputs = _count(response.get('prompt_eval_count')) + _count(response.get('prompt_eval_cached_count', 0))
        return _result(self.name, self.model, response.get('response'), inputs, response.get('eval_count'))


class _CloudProvider:
    def __init__(self, *, model, transport=None, cloud_enabled=False, credential_getter=None, admission_check=None):
        self.model = _model(model)
        self.transport = transport or cloud_json
        self.cloud_enabled = cloud_enabled
        self.credential_getter = credential_getter
        self.admission_check = admission_check

    def _dispatch(self, request, payload, extra_headers=None):
        if not isinstance(request, GenerationRequest):
            raise ProviderDenied('TYPED_PROVIDER_REQUEST_REQUIRED')
        request.validate()
        if self.cloud_enabled is not True:
            raise ProviderDenied('CLOUD_PROVIDERS_DISABLED')
        if not callable(self.admission_check) or self.admission_check(request) is not True:
            raise ProviderDenied('PROVIDER_ADMISSION_REQUIRED')
        if not callable(self.credential_getter):
            raise ProviderDenied('PROVIDER_CREDENTIAL_REQUIRED')
        try:
            key = self.credential_getter(self.name)
        except Exception:
            raise ProviderDenied('PROVIDER_CREDENTIAL_UNAVAILABLE') from None
        if type(key) is not str or not 8 <= len(key) <= 8192 or any(ord(c) < 33 or ord(c) > 126 for c in key):
            raise ProviderDenied('PROVIDER_CREDENTIAL_REQUIRED')
        host, path = ENDPOINTS[self.name]
        try:
            return self.transport(host, path, payload, {'Authorization': 'Bearer ' + key, **(extra_headers or {})}, timeout=60)
        except ProviderDenied:
            raise
        except Exception:
            raise ProviderDenied('PROVIDER_TRANSPORT_FAILED') from None


class OpenAIProvider(_CloudProvider):
    name = 'openai'

    def generate(self, request):
        if not isinstance(request, GenerationRequest):
            raise ProviderDenied('TYPED_PROVIDER_REQUEST_REQUIRED')
        request.validate()
        payload = {'model': self.model, 'input': request.prompt, 'max_output_tokens': request.max_output_tokens,
                   'stream': False, 'store': False, 'tools': [], 'tool_choice': 'none'}
        if request.system:
            payload['instructions'] = request.system
        response = self._dispatch(request, payload)
        if type(response) is not dict or response.get('status') != 'completed' or response.get('model') != self.model:
            raise ProviderDenied('PROVIDER_RESPONSE_INVALID')
        text = []
        output = response.get('output')
        if type(output) is not list or len(output) > 32:
            raise ProviderDenied('PROVIDER_RESPONSE_INVALID')
        for item in output:
            if type(item) is not dict:
                raise ProviderDenied('PROVIDER_RESPONSE_INVALID')
            if item.get('type') == 'reasoning':
                continue
            if item.get('type') != 'message' or item.get('role') != 'assistant' or type(item.get('content')) is not list:
                raise ProviderDenied('PROVIDER_TOOLS_NOT_ALLOWED')
            for block in item['content']:
                if type(block) is not dict or block.get('type') != 'output_text' or type(block.get('text')) is not str:
                    raise ProviderDenied('PROVIDER_OUTPUT_INVALID')
                text.append(block['text'])
        usage = response.get('usage')
        if type(usage) is not dict:
            raise ProviderDenied('PROVIDER_USAGE_INVALID')
        # Responses input_tokens already includes cached tokens: do not add them twice.
        return _result(self.name, self.model, ''.join(text), usage.get('input_tokens'), usage.get('output_tokens'))


class AnthropicProvider(_CloudProvider):
    name = 'anthropic'

    def generate(self, request):
        if not isinstance(request, GenerationRequest):
            raise ProviderDenied('TYPED_PROVIDER_REQUEST_REQUIRED')
        request.validate()
        payload = {'model': self.model, 'messages': [{'role': 'user', 'content': request.prompt}],
                   'max_tokens': request.max_output_tokens, 'stream': False}
        if request.system:
            payload['system'] = request.system
        response = self._dispatch(request, payload, {'anthropic-version': '2026-10-21'})
        if type(response) is not dict or response.get('type') != 'message' or response.get('role') != 'assistant' or response.get('model') != self.model or response.get('stop_reason') not in ('end_turn', 'max_tokens', 'stop_sequence'):
            raise ProviderDenied('PROVIDER_RESPONSE_INVALID')
        blocks = response.get('content')
        if type(blocks) is not list or len(blocks) > 32:
            raise ProviderDenied('PROVIDER_RESPONSE_INVALID')
        text = []
        for block in blocks:
            if type(block) is not dict or block.get('type') != 'text' or type(block.get('text')) is not str:
                raise ProviderDenied('PROVIDER_TOOLS_NOT_ALLOWED')
            text.append(block['text'])
        usage = response.get('usage')
        if type(usage) is not dict:
            raise ProviderDenied('PROVIDER_USAGE_INVALID')
        inputs = sum(_count(usage.get(key, 0)) for key in ('input_tokens', 'cache_creation_input_tokens', 'cache_read_input_tokens'))
        if 'input_tokens' not in usage:
            raise ProviderDenied('PROVIDER_USAGE_INVALID')
        return _result(self.name, self.model, ''.join(text), inputs, usage.get('output_tokens'))


def make_provider(name='ollama', *, model=None, transport=None, cloud_enabled=False, credential_getter=None, admission_check=None):
    """Explicit selection only; no cloud fallback and no embedded credentials."""
    if name == 'ollama':
        return OllamaProvider(model=model or DEFAULT_LOCAL_MODEL, transport=transport)
    adapters = {'openai': OpenAIProvider, 'anthropic': AnthropicProvider}
    if type(name) is not str or name not in adapters:
        raise ProviderDenied('UNKNOWN_LLM_PROVIDER')
    if model is None:
        raise ProviderDenied('PROVIDER_MODEL_REQUIRED')
    return adapters[name](model=model, transport=transport, cloud_enabled=cloud_enabled,
                          credential_getter=credential_getter, admission_check=admission_check)
