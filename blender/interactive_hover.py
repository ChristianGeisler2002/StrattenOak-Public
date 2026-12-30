"""Mouse hover/report overlay for the owner's original native Blender offices."""
import json,time
from datetime import datetime,timezone
from pathlib import Path
import bpy
import blf
from bpy_extras import view3d_utils

ROOT=Path(__file__).resolve().parent.parent
ACTORS={'AGENT_A1_Default':'A1','AGENT_A2_Squint':'A2','AGENT_A3_Mustache':'A3','AGENT_A4_Pixel_shades':'A4'}
HOVER={'role':None,'last_seen':0.0,'x':20,'y':100,'reports':{},'reports_at':0.0}


def role_for_object(obj):
    for _ in range(12):
        if obj is None:return None
        if obj.name in ACTORS:return ACTORS[obj.name]
        room=obj.get('home_room')
        if room in ('A1','A2','A3','A4'):return room
        for role in ('A1','A2','A3','A4'):
            if obj.name.startswith((role+' ',role+'_','ROOM_'+role+'_')):return role
        obj=obj.parent
    return None


def refresh_reports():
    try:
        with (ROOT/'presentation/export/office_reports.json').open('rb') as stream:wire=stream.read(16385)
        if len(wire)>16384:return
        data=json.loads(wire)
        if type(data) is not dict or data.get('schema_version')!=1:return
        at=datetime.fromisoformat(data.get('at',''))
        if at.tzinfo is None or not -2<=(datetime.now(timezone.utc)-at).total_seconds()<=30:
            HOVER['reports']={};return
        roles=data.get('roles')
        if type(roles) is not dict or set(roles)!=set(ACTORS.values()):return
        filtered={}
        for role,row in roles.items():
            if type(row) is not dict:raise ValueError()
            filtered[role]={}
            for period in ('daily','weekly'):
                counts=row.get(period)
                if type(counts) is not dict:raise ValueError()
                filtered[role][period]={}
                for key in ('offline_check','local_model_pass','local_model_review','input_tokens','output_tokens'):
                    value=counts.get(key)
                    if type(value) is not int or not 0<=value<=10**9:raise ValueError()
                    filtered[role][period][key]=value
        HOVER['reports']=filtered
        HOVER['reports_at']=time.monotonic()
    except (OSError,ValueError,TypeError,RecursionError):HOVER['reports']={}


def draw_report():
    role=HOVER['role']
    if role is None or time.monotonic()-HOVER['last_seen']>2:return
    rows=HOVER['reports'].get(role) if time.monotonic()-HOVER['reports_at']<=30 else None
    lines=[role+' · personal office report','Happy you are here!']
    if rows:
        for title,period in [('TODAY','daily'),('THIS WEEK (Mon–Sun)','weekly')]:
            row=rows[period]
            lines += [title,f'Offline checks: {row["offline_check"]}',
                f'Local tests: {row["local_model_pass"]} passed / {row["local_model_review"]} review',
                f'Input/output tokens: {row["input_tokens"]}/{row["output_tokens"]}']
    else:lines+=['Reports not available yet.']
    lines+=['Original work screens contain demo data.']
    font=0;blf.size(font,13)
    for index,line in enumerate(lines):
        blf.position(font,HOVER['x']+18,max(20,HOVER['y']-index*19),0)
        blf.color(font,1.0,.94,.72,1.0);blf.draw(font,line)


class SO_OT_hover_office(bpy.types.Operator):
    bl_idname='stratten_oak.hover_office'
    bl_label='Interactive original office'

    def invoke(self,context,event):
        self.alive=True
        self.handler=bpy.types.SpaceView3D.draw_handler_add(draw_report,(),'WINDOW','POST_PIXEL')
        context.window_manager.modal_handler_add(self)
        bpy.app.driver_namespace['_STRATTEN_OAK_HOVER_OPERATOR']=self
        return {'RUNNING_MODAL'}

    def modal(self,context,event):
        if not self.alive:return {'CANCELLED'}
        if context.area and context.area.type=='VIEW_3D' and event.type=='MOUSEMOVE' and context.region_data:
            point=(event.mouse_region_x,event.mouse_region_y)
            origin=view3d_utils.region_2d_to_origin_3d(context.region,context.region_data,point)
            direction=view3d_utils.region_2d_to_vector_3d(context.region,context.region_data,point)
            hit,_,_,_,obj,_=context.scene.ray_cast(context.evaluated_depsgraph_get(),origin,direction,distance=1000)
            HOVER.update(role=role_for_object(obj) if hit else None,last_seen=time.monotonic(),x=point[0],y=point[1])
            context.area.tag_redraw()
        return {'PASS_THROUGH'}  # Native scroll/orbit/room controls remain intact.

    def cancel(self,context=None):
        self.alive=False
        if getattr(self,'handler',None):
            bpy.types.SpaceView3D.draw_handler_remove(self.handler,'WINDOW');self.handler=None
        HOVER['role']=None


def start():
    previous=bpy.app.driver_namespace.get('_STRATTEN_OAK_HOVER_OPERATOR')
    if previous:previous.cancel()
    old=getattr(bpy.types,SO_OT_hover_office.__name__,None)
    if old:bpy.utils.unregister_class(old)
    bpy.utils.register_class(SO_OT_hover_office)
    for window in bpy.context.window_manager.windows:
        for area in window.screen.areas:
            if area.type=='VIEW_3D':
                region=next(r for r in area.regions if r.type=='WINDOW')
                with bpy.context.temp_override(window=window,area=area,region=region):
                    bpy.ops.stratten_oak.hover_office('INVOKE_DEFAULT')
                return
