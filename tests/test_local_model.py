from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from stratten_oak.local_model import (CASES,GIB,HOST,PORT,MODEL,LocalDevelopment,
    LocalModelDenied,preflight,probe_payload,request_json,validate_answer)

PIN='a8b0c51577010a279d933d14c2a8ab4b268079d44c5c8830c0a93900f1827c67'


def observed():
    return {'volume_guid':'test-archive','volume_serial':'abc','filesystem':'exFAT','external_usb_verified':True,
        'host_free_bytes':20*GIB,'available_memory_bytes':4*GIB,'volume_free_bytes':400*GIB,
        'volume_total_bytes':1000*GIB,'battery_percent':100,'battery_saver':False}


def answer(role):
    return {'model':MODEL,'done':True,'prompt_eval_count':110,'eval_count':25,
        'response':json.dumps({'role_id':role,'verdict':CASES[role][2],'reason_code':CASES[role][3]})}


class LocalModelTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        (self.root/'config').mkdir()
        (self.root/'config/storage_layout.json').write_text(json.dumps({'volumes':{'archive':{k:observed()[k] for k in ('volume_guid','volume_serial','filesystem')}}}))
        (self.root/'config/local_development.json').write_text(json.dumps({'state_root':str(self.root/'state'),'model_manifest_sha256':PIN}))
        self.calls=[]
        def transport(method,path,payload=None,**kwargs):
            self.calls.append((method,path))
            if path=='/api/tags':return {'models':[{'name':MODEL,'size':397807936,'digest':PIN,'details':{'format':'gguf'}}]}
            if path=='/api/generate':return answer(self.role)
            raise AssertionError('Unexpected endpoint')
        resources=type('FixtureResources',(),{'attached':True})()
        self.dev=LocalDevelopment(self.root,resources=resources,transport=transport,health=observed)
        self.dev.start_server=lambda:None

    def test_all_four_requests_are_separate_contexts_but_share_real_daily_caps(self):
        for self.role in CASES:
            result=self.dev.probe(self.role)
            self.assertTrue(result['passed']);self.assertEqual(result['production_quota_credit'],0)
        summary=self.dev.usage()
        self.assertEqual(summary['global']['input_used'],440)
        self.assertEqual(summary['global']['output_used'],100)
        self.assertFalse(summary['spend']['enabled'])

    def test_low_host_disk_blocks_even_when_model_storage_is_large_external_drive(self):
        self.dev.health=lambda:observed()|{'host_free_bytes':2*GIB}
        self.role='A1'
        with self.assertRaisesRegex(LocalModelDenied,'SYSTEM_DISK'):self.dev.probe('A1')
        self.assertEqual(self.calls,[])
        self.assertFalse((self.root/'state').exists())

    def test_job_limit_failure_prevents_any_dispatch(self):
        self.dev.resources.attached=False
        with self.assertRaisesRegex(LocalModelDenied,'RESOURCE_LIMITS'):self.dev.probe('A1')
        self.assertEqual(self.calls,[])

    def test_volume_changes_battery_and_invalid_metrics_pause(self):
        expected={key:observed()[key] for key in ('volume_guid','volume_serial','filesystem')}
        for changes in ({'volume_guid':'replacement'},{'battery_percent':24},{'battery_saver':True},
                        {'available_memory_bytes':GIB},{'host_free_bytes':float('nan')},{'external_usb_verified':'true'}):
            with self.subTest(changes=changes):self.assertTrue(preflight(observed()|changes,expected))

    def test_cloud_different_digest_and_oversize_model_metadata_denied(self):
        rows=[{'name':MODEL,'size':397807936,'digest':PIN,'details':{'format':'gguf'}}]
        for changes in ({'remote_host':'cloud.invalid'},{'digest':'0'*64},{'size':4*GIB},{'details':[]}):
            self.dev.transport=lambda *a,**k:{'models':[rows[0]|changes]}
            with self.subTest(changes=changes),self.assertRaises(LocalModelDenied):self.dev.model_record()

    def test_only_finite_json_enum_outputs_and_exact_roles_are_accepted(self):
        valid=answer('A1');self.assertTrue(validate_answer('A1',valid)['passed'])
        for value in ('not json',json.dumps({'role_id':'A1','verdict':'BLOCKED','reason_code':'CONSTRAINT_MISMATCH','tool':'shell'}),
                      json.dumps({'role_id':'A2','verdict':'BLOCKED','reason_code':'CONSTRAINT_MISMATCH'})):
            with self.assertRaises(LocalModelDenied):validate_answer('A1',valid|{'response':value})
        for value in (True,-1,None):
            with self.assertRaises(LocalModelDenied):validate_answer('A1',valid|{'eval_count':value})

    def test_generation_options_bound_context_output_cpu_and_disable_gpu_thinking(self):
        for role in CASES:
            payload=probe_payload(role)
            self.assertEqual(payload['options']['num_thread'],2)
            self.assertEqual(payload['options']['num_predict'],96)
            self.assertEqual(payload['keep_alive'],0)
            self.assertFalse(payload['think']);self.assertTrue(payload['raw'])
            self.assertNotIn('tools',payload);self.assertNotIn('context',payload)

    def test_unknown_timeout_retains_reservation_and_prevents_automatic_retry(self):
        self.role='A1';original=self.dev.transport
        def uncertain(method,path,payload=None,**kwargs):
            if path=='/api/generate':raise LocalModelDenied('LOCAL_TRANSPORT_FAILED')
            return original(method,path,payload,**kwargs)
        self.dev.transport=uncertain
        with self.assertRaises(LocalModelDenied):self.dev.probe('A1')
        self.assertEqual(self.dev.usage()['roles']['A1']['input_reserved'],2048)
        with self.assertRaisesRegex(LocalModelDenied,'UNKNOWN_PENDING'):self.dev.probe('A2')

    def test_reported_overage_freezes_admission(self):
        self.role='A1';original=self.dev.transport
        self.dev.transport=lambda method,path,payload=None,**kwargs:(answer('A1')|{'eval_count':100}) if path=='/api/generate' else original(method,path,payload,**kwargs)
        with self.assertRaises(ValueError):self.dev.probe('A1')
        self.assertTrue(self.dev.usage()['admission_blocked_by_overage'])

    def test_response_schema_failure_still_debits_known_usage(self):
        self.role='A1';original=self.dev.transport
        self.dev.transport=lambda method,path,payload=None,**kwargs:(answer('A1')|{'response':'invalid'}) if path=='/api/generate' else original(method,path,payload,**kwargs)
        with self.assertRaises(LocalModelDenied):self.dev.probe('A1')
        self.assertEqual(self.dev.usage()['roles']['A1']['input_used'],110)

    def test_http_wrapper_has_no_arbitrary_url_or_endpoint(self):
        with patch('stratten_oak.local_model.http.client.HTTPConnection') as connection:
            for method,path in (('GET','https://evil.invalid'),('POST','/api/delete'),('POST','/api/chat'),('GET','/api/pull')):
                with self.assertRaises(LocalModelDenied):request_json(method,path)
            connection.assert_not_called()

    def test_pause_blocks_new_requests(self):
        self.dev.stop()
        with self.assertRaisesRegex(LocalModelDenied,'PAUSED'):self.dev.probe('A1')
        self.assertEqual(self.calls,[])
