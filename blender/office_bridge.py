"""Reviewed one-way status bridge for the owner's original office scene.

Launch explicitly with --factory-startup --disable-autoexec. This script creates
no scene objects, materials, cameras, rigs or geometry. No network or threads.
"""
from datetime import datetime,timezone
import hashlib
import json
from pathlib import Path
import sys
import types
import time
import math

import bpy

ROOT=Path(__file__).resolve().parent.parent
sys.path.insert(0,str(ROOT))
from stratten_oak.scene import SceneConsumer,SceneDenied,LABELS,validate
from stratten_oak.social import validate_presence
from blender import interactive_hover as hover

ACTORS={'A1':'AGENT_A1_Default','A2':'AGENT_A2_Squint','A3':'AGENT_A3_Mustache','A4':'AGENT_A4_Pixel_shades'}
NAMES={'A1':'Career Hunter','A2':'Funding Scout','A3':'Opportunity Radar','A4':'Supervisor'}
STATE={'consumer':None,'last_digest':None,'phase':{r:'STALE' for r in ACTORS},'status':'STALE'}
ORIGINAL=types.ModuleType('stratten_oak_original_farm_viewer')


def stop_native_animation():
    for window in bpy.context.window_manager.windows:
        if window.screen.is_animation_playing:
            with bpy.context.temp_override(window=window,screen=window.screen):
                bpy.ops.screen.animation_cancel(restore_frame=False)


def freeze():
    stop_native_animation()
    for role,name in ACTORS.items():
        actor=bpy.data.objects.get(name)
        if actor:
            actor['activity']=0.0;actor['productivity']=0.0;actor['status']='STALE'
            actor['visitor_excitement']=0.0
            actor.update_tag()
    STATE['status']='STALE';STATE['phase']={r:'STALE' for r in ACTORS}


def tick():
    try:
        file=ROOT/'presentation/export/scene_snapshot.json'
        with file.open('rb') as stream:wire=stream.read(16385)
        if len(wire)>16384:raise SceneDenied('SNAPSHOT_TOO_LARGE')
        snapshot=json.loads(wire)
        validate(snapshot,now=datetime.now(timezone.utc))
        current=STATE['consumer']
        if current is None:
            current=SceneConsumer(snapshot['epoch']);STATE['consumer']=current
        # Re-reading the same complete snapshot is allowed while still fresh;
        # a lower sequence/session change freezes until explicit reconnection.
        if snapshot['seq']>current.last_sequence:
            current.accept(snapshot,now=datetime.now(timezone.utc))
            STATE['last_digest']=hashlib.sha256(wire).hexdigest()
        elif snapshot['seq']!=current.last_sequence or snapshot['epoch']!=current.epoch:
            raise SceneDenied('SNAPSHOT_REPLAY')
        elif hashlib.sha256(wire).hexdigest()!=STATE['last_digest']:
            raise SceneDenied('SNAPSHOT_CHANGED_WITHOUT_SEQUENCE')
        working=any(e['phase']=='WORKING' for e in snapshot['roles'])
        paused=any(e['phase'] in ('PAUSED','STALE','OFFLINE') for e in snapshot['roles'])
        if working or paused:
            stop_native_animation()
            bpy.context.scene.frame_set(1)
        excitement={role:0.0 for role in ACTORS}
        try:
            with (ROOT/'presentation/export/social_snapshot.json').open('rb') as stream:social_wire=stream.read(4097)
            if len(social_wire)<=4096:
                social=validate_presence(json.loads(social_wire))
                if social['epoch']==snapshot['epoch']:excitement.update(social['excitement'])
        except (OSError,ValueError,TypeError,KeyError,RecursionError):pass
        native_role=hover.HOVER['role']
        if native_role in ACTORS and time.monotonic()-hover.HOVER['last_seen']<2:
            excitement[native_role]=1.0
        for entry in snapshot['roles']:
            role=entry['role_id'];actor=bpy.data.objects.get(ACTORS[role])
            if actor is None or actor.get('home_room')!=role:
                raise SceneDenied('ACTOR_BINDING_MISMATCH')
            active=entry['phase']=='WORKING'
            social_level=excitement[role] if entry['phase'] not in ('PAUSED','OFFLINE','STALE') else 0.0
            actor['visitor_excitement']=social_level
            # Reuse the mascot's original expression/bob controls; greetings
            # never change its logical work status, productivity or quotas.
            actor['activity']=1.0 if active else social_level*(.62+.35*math.sin(time.monotonic()*8)**2)
            actor['productivity']=1.0 if active else 0.0
            actor['status']=entry['phase'];actor.update_tag()
            STATE['phase'][role]=entry['phase']
        STATE['status']='LOCAL_DEV'
        hover.refresh_reports()
    except (OSError,ValueError,TypeError,KeyError,RecursionError):freeze()
    for screen in bpy.data.screens:
        for area in screen.areas:
            if area.type=='VIEW_3D':area.tag_redraw()
    return .25 if hover.HOVER['role'] else 1.0


class SO_OT_reconnect(bpy.types.Operator):
    bl_idname='stratten_oak.reconnect'
    bl_label='Reconnect local status'
    def execute(self,context):STATE['consumer']=None;return {'FINISHED'}


class SO_PT_status(bpy.types.Panel):
    bl_idname='SO_PT_status'
    bl_label='Stratten Oak — local agent status'
    bl_space_type='VIEW_3D';bl_region_type='UI';bl_category='Agent Farm'
    def draw(self,context):
        layout=self.layout
        layout.label(text='Original office / local development')
        layout.label(text='Feed: '+STATE['status'])
        for role in ACTORS:
            box=layout.box();box.label(text=role+' — '+NAMES[role])
            phase=STATE['phase'][role]
            box.label(text=LABELS.get(phase,'Display feed stale'))
        layout.operator('stratten_oak.reconnect')
        layout.label(text='Original scene screens contain demo data.')
        layout.label(text='No real accounts, income or applications.')


def start():
    binding=json.loads((ROOT/'config/office_scene.json').read_text())
    expected=ROOT/'presentation/scenes/Agent_Ant_Farm_v2.blend'
    if Path(bpy.data.filepath).resolve()!=expected.resolve():raise RuntimeError('Unexpected office file')
    for role,name in ACTORS.items():
        actor=bpy.data.objects.get(name)
        if actor is None or actor.get('home_room')!=role:raise RuntimeError('Original mascot binding is incomplete')
    # Relink only the two known original media assets in memory. Never save over
    # the supplied .blend or follow arbitrary paths/names from a status message.
    permitted={'GTA_Chinatown_Wars_Original_Title.png':ROOT/'presentation/scenes/media/GTA_Chinatown_Wars_Original_Title.png',
               'Rick_Morty_0001.png':ROOT/'presentation/scenes/media/Rick_Morty_Loop/Rick_Morty_0001.png'}
    for name,path in permitted.items():
        image=bpy.data.images.get(name)
        if image is not None:image.filepath=str(path)
    viewer=ROOT/'blender/original/FARM_VIEWER.py'
    body=viewer.read_bytes()
    if hashlib.sha256(body).hexdigest()!=binding['reviewed_viewer_sha256']:
        raise RuntimeError('Reviewed original viewer changed')
    ORIGINAL.__file__=str(viewer);sys.modules[ORIGINAL.__name__]=ORIGINAL
    exec(compile(body,str(viewer),'exec'),ORIGINAL.__dict__)
    ORIGINAL.register()
    for cls in (SO_OT_reconnect,SO_PT_status):
        previous=getattr(bpy.types,cls.__name__,None)
        if previous:bpy.utils.unregister_class(previous)
        bpy.utils.register_class(cls)
    old_tick=bpy.app.driver_namespace.get('_STRATTEN_OAK_STATUS_TIMER')
    if old_tick and bpy.app.timers.is_registered(old_tick):bpy.app.timers.unregister(old_tick)
    bpy.app.timers.register(tick,first_interval=1.0)
    bpy.app.driver_namespace['_STRATTEN_OAK_STATUS_TIMER']=tick
    hover.start()


if __name__=='__main__':start()
