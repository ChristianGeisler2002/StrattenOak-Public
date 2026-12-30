"""Foundation initialization; no agents, provider calls or recovery transitions."""
from .database import initialize_databases

def initialize_foundation(config):
    result=initialize_databases(config.state_root)
    base=config.state_root.parent
    for relative in config.app['directories'].values():
        (base/relative).mkdir(parents=True,exist_ok=True)
    for role in config.roles['roles']:
        (base/config.app['directories']['role_data']/role).mkdir(parents=True,exist_ok=True)
    return result
