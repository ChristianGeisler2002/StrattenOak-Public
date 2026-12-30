import json
from pathlib import Path
import shutil
import tempfile
import unittest

from stratten_oak.configuration import ConfigurationError,load_config

ROOT=Path(__file__).resolve().parent.parent

class ConfigurationTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        base=Path(self.temp.name);self.root=base/'backend';(self.root/'config').mkdir(parents=True)
        for name in ('app','storage_layout','policy','roles','local_development','office_scene','providers'):
            shutil.copy2(ROOT/'config'/f'{name}.json',self.root/'config'/f'{name}.json')
        for path in (self.root/'config').glob('*.json'):
            text=path.read_text(encoding='utf-8-sig')
            # Config paths use the sandbox's project root, preserving structure.
            text=text.replace('D:\\\\StrattenOak',str(base).replace('\\','\\\\'))
            path.write_text(text,encoding='utf-8')
    def edit(self,name,update):
        path=self.root/'config'/f'{name}.json';data=json.loads(path.read_text());update(data);path.write_text(json.dumps(data))
    def test_one_immutable_snapshot_has_shared_roots_and_default_provider(self):
        config=load_config(self.root)
        self.assertEqual(config.state_root,self.root.parent/'runtime')
        self.assertEqual(config.secrets_root,self.root.parent/'runtime/secrets')
        self.assertEqual(config.make_provider().name,'ollama')
        self.assertEqual(len(config.fingerprint),64)
        with self.assertRaises(TypeError):config.local['state_root']='elsewhere'
    def test_malformed_duplicate_and_nonfinite_json_are_denied(self):
        path=self.root/'config/app.json'
        for text in ('{','{"schema_version":1,"schema_version":1}','{"value":NaN}'):
            path.write_text(text)
            with self.subTest(text=text),self.assertRaises(ConfigurationError):load_config(self.root)
    def test_missing_manifest_fails_without_fallback(self):
        (self.root/'config/providers.json').unlink()
        with self.assertRaises(ConfigurationError):load_config(self.root)
    def test_runtime_path_mismatch_and_enable_flags_are_denied(self):
        self.edit('local_development',lambda data:data.update(state_root=str(self.root.parent/'other')))
        with self.assertRaises(ConfigurationError):load_config(self.root)
    def test_cloud_configuration_cannot_enable_spending(self):
        self.edit('providers',lambda data:data.update(cloud_enabled=True))
        with self.assertRaises(ConfigurationError):load_config(self.root)
    def test_cross_manifest_quota_mismatch_is_denied(self):
        self.edit('roles',lambda data:data['roles']['A1'].update(daily_input_max=999999))
        with self.assertRaises(ConfigurationError):load_config(self.root)
