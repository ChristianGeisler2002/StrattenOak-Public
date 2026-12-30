"""Provider wire contracts and admission use synthetic transports only."""
from copy import deepcopy
import unittest
from unittest.mock import Mock, patch

from stratten_oak.providers import (AnthropicProvider, DEFAULT_LOCAL_MODEL, GenerationRequest,
    GenerationResult, OllamaProvider, OpenAIProvider, ProviderDenied, cloud_json, make_provider)


def ollama_wire():
    return {'model': DEFAULT_LOCAL_MODEL, 'prompt': 'Synthetic fixture', 'raw': True,
            'format': {'type': 'object'}, 'stream': False, 'think': False, 'keep_alive': 0,
            'options': {'num_ctx': 1024, 'num_predict': 96, 'num_thread': 2,
                        'num_gpu': 0, 'temperature': 0, 'seed': 7}}


def openai_response():
    return {'model': 'fixture-openai', 'status': 'completed',
            'output': [{'type': 'message', 'role': 'assistant',
                        'content': [{'type': 'output_text', 'text': 'Synthetic answer'}]}],
            'usage': {'input_tokens': 20, 'output_tokens': 4,
                      'input_tokens_details': {'cached_tokens': 10}}}


def anthropic_response():
    return {'model': 'fixture-anthropic', 'type': 'message', 'role': 'assistant',
            'stop_reason': 'end_turn', 'content': [{'type': 'text', 'text': 'Synthetic answer'}],
            'usage': {'input_tokens': 10, 'cache_creation_input_tokens': 3,
                      'cache_read_input_tokens': 7, 'output_tokens': 4}}


class ProviderTests(unittest.TestCase):
    def test_default_selection_is_local_and_never_falls_back_to_cloud(self):
        provider=make_provider(transport=Mock())
        self.assertIsInstance(provider,OllamaProvider)
        self.assertEqual(provider.model,DEFAULT_LOCAL_MODEL)
        for name in ('unknown','https://example.invalid','',None,[]):
            with self.subTest(name=name),self.assertRaises(ProviderDenied):make_provider(name)
        for name in ('openai','anthropic'):
            with self.subTest(name=name),self.assertRaisesRegex(ProviderDenied,'MODEL_REQUIRED'):
                make_provider(name)

    def test_ollama_wire_bridge_preserves_response_and_private_transport(self):
        response={'model':DEFAULT_LOCAL_MODEL,'done':True,'response':'{}','prompt_eval_count':3,'eval_count':2}
        transport=Mock(return_value=response)
        payload=ollama_wire()
        self.assertIs(OllamaProvider(transport=transport).generate_wire(payload),response)
        transport.assert_called_once_with('POST','/api/generate',payload,timeout=60)

    def test_local_probe_rejects_tools_unbounded_options_streaming_or_remote_models(self):
        transport=Mock();provider=OllamaProvider(transport=transport)
        changes=({'tools':[{}]},{'model':'other-model'},{'stream':True},{'think':True},{'keep_alive':'5m'},
                 {'format':'json'},{'prompt':'x'*17000})
        for change in changes:
            with self.subTest(change=change),self.assertRaises(ProviderDenied):
                provider.generate_wire(ollama_wire()|change)
        for key,value in (('num_ctx',8192),('num_predict',1000),('num_thread',True),('num_gpu',1)):
            payload=ollama_wire();payload['options'][key]=value
            with self.subTest(key=key),self.assertRaises(ProviderDenied):provider.generate_wire(payload)
        transport.assert_not_called()

    def test_local_result_is_normalized_with_cached_usage_and_bounded_request(self):
        transport=Mock(return_value={'model':DEFAULT_LOCAL_MODEL,'done':True,'response':'Synthetic answer',
            'prompt_eval_count':10,'prompt_eval_cached_count':2,'eval_count':4})
        result=OllamaProvider(transport=transport).generate(GenerationRequest('Synthetic prompt',system='Synthetic system'))
        self.assertEqual(result,GenerationResult('ollama',DEFAULT_LOCAL_MODEL,'Synthetic answer',12,4))
        payload=transport.call_args.args[2]
        self.assertEqual(payload['prompt'],'Synthetic system\n\nSynthetic prompt')
        self.assertEqual(payload['options']['num_gpu'],0)
        self.assertFalse(payload['stream']);self.assertFalse(payload['think'])
        self.assertEqual(payload['keep_alive'],0)

    def test_missing_or_boolean_usage_does_not_become_a_successful_result(self):
        for usage in ({'prompt_eval_count':True,'eval_count':4},{'prompt_eval_count':2},
                      {'prompt_eval_count':-1,'eval_count':4}):
            response={'model':DEFAULT_LOCAL_MODEL,'done':True,'response':'Synthetic'}|usage
            with self.subTest(usage=usage),self.assertRaisesRegex(ProviderDenied,'USAGE_INVALID'):
                OllamaProvider(transport=Mock(return_value=response)).generate(GenerationRequest('Synthetic'))

    def test_cloud_disabled_before_admission_credentials_or_transport(self):
        for adapter,model in ((OpenAIProvider,'fixture-openai'),(AnthropicProvider,'fixture-anthropic')):
            transport=Mock();admit=Mock(return_value=True);credentials=Mock(return_value='fixture-token-value')
            provider=adapter(model=model,transport=transport,admission_check=admit,credential_getter=credentials)
            with self.assertRaisesRegex(ProviderDenied,'CLOUD_PROVIDERS_DISABLED'):
                provider.generate(GenerationRequest('Synthetic prompt'))
            admit.assert_not_called();credentials.assert_not_called();transport.assert_not_called()

    def test_activation_still_requires_explicit_admission_and_stored_credential(self):
        transport=Mock();credentials=Mock(return_value='fixture-token-value')
        for admission in (None,lambda request:False,lambda request:1):
            provider=OpenAIProvider(model='fixture-openai',cloud_enabled=True,transport=transport,
                admission_check=admission,credential_getter=credentials)
            with self.assertRaisesRegex(ProviderDenied,'ADMISSION_REQUIRED'):
                provider.generate(GenerationRequest('Synthetic'))
        credentials.assert_not_called();transport.assert_not_called()
        for key in (None,'short','fixture-token\nvalue'):
            provider=OpenAIProvider(model='fixture-openai',cloud_enabled=True,transport=transport,
                admission_check=lambda request:True,credential_getter=lambda name:key)
            with self.assertRaisesRegex(ProviderDenied,'CREDENTIAL_REQUIRED'):
                provider.generate(GenerationRequest('Synthetic'))
        transport.assert_not_called()

    def test_openai_responses_wire_uses_no_storage_or_tools_and_does_not_double_count_cache(self):
        transport=Mock(return_value=openai_response());credentials=Mock(return_value='fixture-token-value')
        provider=make_provider('openai',model='fixture-openai',cloud_enabled=True,transport=transport,
            admission_check=lambda request:True,credential_getter=credentials)
        result=provider.generate(GenerationRequest('Synthetic prompt',system='Synthetic system'))
        self.assertEqual(result,GenerationResult('openai','fixture-openai','Synthetic answer',20,4))
        host,path,payload,headers=transport.call_args.args
        self.assertEqual((host,path),('api.openai.com','/v1/responses'))
        self.assertFalse(payload['store']);self.assertEqual(payload['tools'],[])
        self.assertEqual(payload['tool_choice'],'none');self.assertEqual(payload['max_output_tokens'],96)
        self.assertEqual(payload['instructions'],'Synthetic system')
        self.assertNotIn('previous_response_id',payload)
        self.assertIn('Authorization',headers);credentials.assert_called_once_with('openai')

    def test_anthropic_messages_wire_and_cache_accounting_match_common_result(self):
        transport=Mock(return_value=anthropic_response())
        provider=make_provider('anthropic',model='fixture-anthropic',cloud_enabled=True,transport=transport,
            admission_check=lambda request:True,credential_getter=lambda name:'fixture-token-value')
        result=provider.generate(GenerationRequest('Synthetic prompt',system='Synthetic system'))
        self.assertEqual(result,GenerationResult('anthropic','fixture-anthropic','Synthetic answer',20,4))
        host,path,payload,headers=transport.call_args.args
        self.assertEqual((host,path),('api.anthropic.com','/v1/messages'))
        self.assertEqual(headers['anthropic-version'],'2026-10-21')
        self.assertEqual(payload['max_tokens'],96);self.assertNotIn('tools',payload)
        self.assertEqual(payload['messages'],[{'role':'user','content':'Synthetic prompt'}])

    def test_cloud_tool_calls_missing_usage_and_incomplete_outputs_are_rejected(self):
        for change in ({'status':'incomplete'},{'usage':None},
                       {'output':[{'type':'function_call','name':'shell'}]},
                       {'model':'unexpected-model'}):
            provider=OpenAIProvider(model='fixture-openai',cloud_enabled=True,
                transport=Mock(return_value=openai_response()|change),admission_check=lambda request:True,
                credential_getter=lambda name:'fixture-token-value')
            with self.subTest(change=change),self.assertRaises(ProviderDenied):
                provider.generate(GenerationRequest('Synthetic'))
        response=anthropic_response();response['content']=[{'type':'tool_use','name':'shell'}]
        provider=AnthropicProvider(model='fixture-anthropic',cloud_enabled=True,
            transport=Mock(return_value=response),admission_check=lambda request:True,
            credential_getter=lambda name:'fixture-token-value')
        with self.assertRaises(ProviderDenied):provider.generate(GenerationRequest('Synthetic'))

    def test_transport_failure_is_sanitized_and_never_retried(self):
        transport=Mock(side_effect=RuntimeError('Private synthetic detail'))
        provider=OpenAIProvider(model='fixture-openai',cloud_enabled=True,transport=transport,
            admission_check=lambda request:True,credential_getter=lambda name:'fixture-token-value')
        with self.assertRaisesRegex(ProviderDenied,'^PROVIDER_TRANSPORT_FAILED$'):
            provider.generate(GenerationRequest('Synthetic'))
        self.assertEqual(transport.call_count,1)

    def test_credentials_and_prompt_text_are_not_exposed_in_errors_or_object_representations(self):
        request=GenerationRequest('Private synthetic prompt',system='Private synthetic system')
        self.assertNotIn('Private',repr(request))
        self.assertNotIn('Private',repr(GenerationResult('ollama',DEFAULT_LOCAL_MODEL,'Private answer',1,1)))
        provider=OpenAIProvider(model='fixture-openai',cloud_enabled=True,transport=Mock(),
            admission_check=lambda request:True,credential_getter=Mock(side_effect=RuntimeError('Private secret detail')))
        with self.assertRaisesRegex(ProviderDenied,'^PROVIDER_CREDENTIAL_UNAVAILABLE$'):
            provider.generate(request)
        provider.transport.assert_not_called()

    def test_request_and_model_validation_happen_before_dispatch(self):
        for request in (GenerationRequest(''),GenerationRequest('x'*17000),
                        GenerationRequest('Synthetic',max_output_tokens=True),
                        GenerationRequest('Synthetic',max_output_tokens=10000),
                        GenerationRequest('Synthetic',context_tokens=True)):
            transport=Mock()
            with self.subTest(request=request),self.assertRaises(ProviderDenied):
                OllamaProvider(transport=transport).generate(request)
            transport.assert_not_called()
        for model in ('https://example.invalid','bad\nmodel','',None):
            with self.subTest(model=model),self.assertRaises(ProviderDenied):OllamaProvider(model=model)

    def test_cloud_transport_rejects_arbitrary_endpoints_without_opening_a_connection(self):
        with patch('stratten_oak.providers.http.client.HTTPSConnection') as connection:
            with self.assertRaisesRegex(ProviderDenied,'ENDPOINT_DENIED'):
                cloud_json('example.invalid','/other',{}, {})
            connection.assert_not_called()


if __name__=='__main__':
    unittest.main()
