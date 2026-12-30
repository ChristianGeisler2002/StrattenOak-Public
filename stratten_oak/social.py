"""Ephemeral app-pointer reactions, with no authority over business work."""
from datetime import datetime,timezone
import math
import re

ROLES=('A1','A2','A3','A4')


def validate_presence(payload,*,now=None):
    now=now or datetime.now(timezone.utc)
    expected={'schema_version','epoch','seq','at','source','visitors_present','hover_role','excitement'}
    if type(payload) is not dict or set(payload)!=expected:raise ValueError('PRESENCE_SCHEMA_INVALID')
    if type(payload['schema_version']) is not int or payload['schema_version']!=1 or payload['source']!='APP_POINTER_ONLY':raise ValueError('PRESENCE_SOURCE_INVALID')
    if type(payload['epoch']) is not str or not re.fullmatch('[0-9a-f]{32}',payload['epoch']) or type(payload['seq']) is not int or payload['seq']<1:raise ValueError('PRESENCE_SEQUENCE_INVALID')
    if type(payload['visitors_present']) is not bool or payload['hover_role'] not in (*ROLES,None):raise ValueError('PRESENCE_ENUM_INVALID')
    if not payload['visitors_present'] and payload['hover_role'] is not None:raise ValueError('PRESENCE_INCONSISTENT')
    if type(payload['at']) is not str:raise ValueError('PRESENCE_TIME_INVALID')
    at=datetime.fromisoformat(payload['at'])
    if at.tzinfo is None or not -2<=(now-at).total_seconds()<=5:raise ValueError('PRESENCE_STALE')
    if type(payload['excitement']) is not dict or set(payload['excitement'])!=set(ROLES):raise ValueError('PRESENCE_ROLES_INVALID')
    for value in payload['excitement'].values():
        if type(value) not in (int,float) or not 0<=value<=1 or not math.isfinite(value):raise ValueError('PRESENCE_LEVEL_INVALID')
    return payload
