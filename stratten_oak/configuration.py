"""One validated configuration snapshot shared by desktop, CLI and backend."""
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
from types import MappingProxyType

from .ledger import ROLE_TOKEN_CAPS

FILES={'app':'app.json','storage':'storage_layout.json','policy':'policy.json',
       'roles':'roles.json','local':'local_development.json','office':'office_scene.json','providers':'providers.json'}

class ConfigurationError(ValueError):
    pass

def _pairs(pairs):
    result={}
    for key,value in pairs:
        if key in result:raise ConfigurationError('DUPLICATE_CONFIGURATION_KEY')
        result[key]=value
    return result

def _read(path):
    try:
        if path.stat().st_size>1024*1024:raise ConfigurationError('CONFIGURATION_TOO_LARGE')
        value=json.loads(path.read_text(encoding='utf-8-sig'),object_pairs_hook=_pairs,
            parse_constant=lambda value:(_ for _ in ()).throw(ConfigurationError('NONFINITE_CONFIGURATION_VALUE')))
    except (OSError,ValueError,RecursionError):
        raise ConfigurationError('CONFIGURATION_UNAVAILABLE_OR_INVALID') from None
    if type(value) is not dict:raise ConfigurationError('CONFIGURATION_OBJECT_REQUIRED')
    return value

def _freeze(value):
    if isinstance(value,dict):return MappingProxyType({key:_freeze(item) for key,item in value.items()})
    if isinstance(value,list):return tuple(_freeze(item) for item in value)
    return value

def _path(value):
    if type(value) is not str or not value or '..' in Path(value).parts or value.startswith(('\\\\','//')):
        raise ConfigurationError('CONFIGURATION_PATH_INVALID')
    path=Path(value)
    if not path.is_absolute():raise ConfigurationError('CONFIGURATION_PATH_INVALID')
    return path.resolve()

@dataclass(frozen=True)
class AppConfig:
    root: Path
    app: object
    storage: object
    policy: object
    roles: object
    local: object
    office: object
    providers: object
    fingerprint: str

    @property
    def state_root(self):return Path(self.local['state_root'])
    @property
    def secrets_root(self):return Path(self.storage['archive_root'])/self.app['directories']['secrets']

    def make_provider(self,*,transport=None,credential_getter=None,admission_check=None):
        from .providers import make_provider
        name=self.providers['default'];selected=self.providers['providers'][name]
        return make_provider(name,model=selected['model'],transport=transport,
            cloud_enabled=self.providers['cloud_enabled'] is True and self.policy['spending_enabled'] is True,
            credential_getter=credential_getter,admission_check=admission_check)

def load_config(project_root):
    root=Path(project_root).resolve()
    manifests={name:_read(root/'config'/filename) for name,filename in FILES.items()}
    app,storage,policy,roles,local,office,providers=(manifests[name] for name in FILES)
    try:
        if any(type(value['schema_version']) is not int or value['schema_version']!=1 for value in (app,storage,roles,providers)):
            raise ConfigurationError('CONFIGURATION_SCHEMA_UNSUPPORTED')
        base=_path(storage['archive_root']);runtime=_path(local['state_root'])
        expected={'project_root':root,'future_runtime_state':base/'runtime','local_models_root':base/'ollama',
            'viewer_cache_root':base/'viewer-runtime','agent_output_archive':base/'agent-output',
            'backup_archive':base/'backups','office_scene':root/'presentation/scenes/Agent_Ant_Farm_v2.blend',
            'sanitized_scene_export':root/'presentation/export','desktop_launcher':base/'desktop/launch.pyw'}
        if not root.is_relative_to(base):raise ConfigurationError('BACKEND_OUTSIDE_PROJECT_STORAGE')
        for key,value in expected.items():
            if _path(storage[key])!=value.resolve():raise ConfigurationError('INCONSISTENT_STORAGE_CONFIGURATION')
        if runtime!=base/'runtime' or _path(local['data_root'])!=base/'ollama' or _path(local['viewer_data_root'])!=base/'viewer-runtime':
            raise ConfigurationError('INCONSISTENT_RUNTIME_CONFIGURATION')
        if _path(policy['storage']['requested_project_path'])!=root or _path(policy['storage']['archive_project_path'])!=base:
            raise ConfigurationError('INCONSISTENT_POLICY_STORAGE')
        if storage['volumes']['source']!=storage['volumes']['archive']:
            raise ConfigurationError('INCONSISTENT_VOLUME_BINDING')
        for flag in ('live_enabled','external_actions_enabled','telegram_enabled','spending_enabled'):
            if policy[flag] is not False:raise ConfigurationError('UNSUPPORTED_PHASE1_ENABLE_FLAG')
        if local['paid_or_cloud_routes_enabled'] is not False or providers['cloud_enabled'] is not False or providers['allow_fallback'] is not False:
            raise ConfigurationError('UNSUPPORTED_CLOUD_ENABLE_FLAG')
        if set(roles['roles'])!=set(ROLE_TOKEN_CAPS) or set(policy['daily_token_limits'])!=set(ROLE_TOKEN_CAPS):
            raise ConfigurationError('ROLE_CONFIGURATION_INVALID')
        for role,(inputs,outputs) in ROLE_TOKEN_CAPS.items():
            if (roles['roles'][role]['daily_input_max'],roles['roles'][role]['daily_output_max'])!=(inputs,outputs):
                raise ConfigurationError('ROLE_QUOTA_MISMATCH')
            if policy['daily_token_limits'][role]!={'input':inputs,'output':outputs}:raise ConfigurationError('POLICY_QUOTA_MISMATCH')
        if set(providers['providers'])!={'ollama','openai','anthropic'} or providers['default']!='ollama':
            raise ConfigurationError('DEFAULT_PROVIDER_UNAVAILABLE')
        selected=providers['providers']['ollama']
        if selected['enabled'] is not True or selected['model']!=local['model']:
            raise ConfigurationError('LOCAL_PROVIDER_CONFIGURATION_MISMATCH')
        if any(providers['providers'][name]['enabled'] is not False for name in ('openai','anthropic')):
            raise ConfigurationError('UNSUPPORTED_CLOUD_ENABLE_FLAG')
        if local['private_endpoint']!='http://127.0.0.1:11435':raise ConfigurationError('LOCAL_ENDPOINT_CONFIGURATION_INVALID')
        if local['maximum_context_tokens']!=1024 or local['maximum_output_tokens']!=96 or local['maximum_threads']!=2:
            raise ConfigurationError('LOCAL_LIMIT_CONFIGURATION_INVALID')
        if type(app['database_schema_version']) is not int or app['database_schema_version']!=1:
            raise ConfigurationError('DATABASE_SCHEMA_UNSUPPORTED')
        if app['directories']!={'secrets':'runtime/secrets','imports':'runtime/imports','role_data':'runtime/roles','temp':'runtime/temp'}:
            raise ConfigurationError('DIRECTORY_CONFIGURATION_INVALID')
        if app['desktop']!={'status_poll_ms':1000,'health_poll_ms':15000}:
            raise ConfigurationError('DESKTOP_CONFIGURATION_INVALID')
    except (KeyError,TypeError,AttributeError):
        raise ConfigurationError('CONFIGURATION_FIELDS_INVALID') from None
    fingerprint=hashlib.sha256(json.dumps(manifests,sort_keys=True,separators=(',',':'),allow_nan=False).encode()).hexdigest()
    return AppConfig(root=root,**{key:_freeze(value) for key,value in manifests.items()},fingerprint=fingerprint)
