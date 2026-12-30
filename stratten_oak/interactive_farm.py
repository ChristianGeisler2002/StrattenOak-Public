"""Interactive view of the owner's existing farm artwork; no new environment."""
import math
from pathlib import Path
import time
import tkinter as tk

OFFICES={
 'A1':(.500,.185,.694,.296),
 'A2':(.500,.296,.694,.389),
 'A3':(.500,.389,.694,.485),
 'A4':(.500,.485,.694,.592)}
COLORS={'A1':'#5aa7ff','A2':'#57d3a1','A3':'#ff9565','A4':'#b29bff'}
ZOOMS=(1/3,1/2,1.0,2.0)


def office_at(u,v):
    if type(u) not in (int,float) or type(v) not in (int,float) or not math.isfinite(u) or not math.isfinite(v):return None
    for role,(x0,y0,x1,y1) in OFFICES.items():
        if x0<=u<x1 and y0<=v<y1:return role
    return None


class Presence:
    """A fictional greeting from in-widget pointer presence, never surveillance."""
    def __init__(self):self.inside=False;self.hover=None;self.last_role=None;self.last_seen=-1e20;self.arrived=-1e20

    def update(self,inside,role=None,*,now=None):
        now=time.monotonic() if now is None else now
        if type(inside) is not bool or role not in (*OFFICES,None):raise ValueError('INVALID_LOCAL_PRESENCE')
        was_inside=self.inside
        if inside and not self.inside:self.arrived=now
        self.inside=inside;self.hover=role if inside else None
        if inside and role is not None:self.last_role=role
        if inside or was_inside:self.last_seen=now

    def levels(self,*,now=None):
        now=time.monotonic() if now is None else now
        fade=1.0 if self.inside else max(0.0,1.0-(now-self.last_seen)/2.5)
        greeting=max(0.0,1.0-(now-self.arrived)/3.5)
        focused=self.hover if self.inside else self.last_role
        return {role:round(min(1.0,max(0.0,fade*(1.0 if focused==role else .7*greeting))),3) for role in OFFICES}


class FarmView(tk.Frame):
    def __init__(self,parent,image_path,report_provider,*,on_presence=None,height=490):
        super().__init__(parent,bg='#1a2130')
        self.report_provider=report_provider;self.on_presence=on_presence
        self.presence=Presence();self.hover_role=None;self.tooltip=None;self.tooltip_after=None
        self.dead=False;self.view_scale=ZOOMS[0]
        self.offset=[0.0,0.0];self.drag=None;self.fitted=False;self.overview=True
        self.base=tk.PhotoImage(file=str(image_path));self.scaled=None
        ppm=self.base.data(format='ppm').split(b'\n',3)
        self.pixels=ppm[3]
        self.viewport=(0,0)
        controls=tk.Frame(self,bg='#1a2130');controls.pack(fill='x')
        for label,command in [('−',lambda:self.zoom(-1)),('+',lambda:self.zoom(1)),('Whole farm',self.fit)]:
            tk.Button(controls,text=label,command=command,bg='#2a354b',fg='#edf2fc',relief='flat',padx=10).pack(side='left',padx=3,pady=3)
        tk.Label(controls,text='Wheel: zoom  ·  drag: pan  ·  double-click: enter room',bg='#1a2130',fg='#a5b2c9',font=('Segoe UI',9)).pack(side='left',padx=8)
        self.canvas=tk.Canvas(self,height=height,bg='#865534',bd=0,relief='flat',highlightthickness=0,cursor='hand2')
        self.canvas.pack(fill='both',expand=True)
        self.canvas.bind('<Configure>',self.configured)
        self.canvas.bind('<MouseWheel>',lambda event:self.zoom(1 if event.delta>0 else -1,event.x,event.y))
        self.canvas.bind('<Button-4>',lambda event:self.zoom(1,event.x,event.y))
        self.canvas.bind('<Button-5>',lambda event:self.zoom(-1,event.x,event.y))
        self.canvas.bind('<Enter>',self.motion);self.canvas.bind('<Motion>',self.motion)
        self.canvas.bind('<Leave>',self.leave)
        self.canvas.bind('<ButtonPress-1>',self.press)
        self.canvas.bind('<B1-Motion>',self.pan)
        self.canvas.bind('<ButtonRelease-1>',lambda event:setattr(self,'drag',None))
        self.canvas.bind('<Double-Button-1>',self.enter_room)
        self.bind('<Destroy>',self.destroyed,add='+')
        self.animation=self.after(120,self.animate)

    @property
    def scale(self):return self.view_scale

    def configured(self,event):
        if event.width<=10 or event.height<=10:return
        old_width,old_height=self.viewport
        center=self.point(old_width/2,old_height/2)
        self.viewport=(event.width,event.height)
        if self.overview or not self.fitted:
            self.fit();self.fitted=True
        else:
            self.view_scale=max(self.scale,self.cover_scale())
            self.offset=[event.width/2-center[0]*self.base.width()*self.scale,
                         event.height/2-center[1]*self.base.height()*self.scale]
            self.render()

    def viewport_image(self):
        """Sample one visible crop with the same scale for both axes.

        Only viewport pixels are allocated, even when zoomed into a room.
        Brick and rooms always come from the same original coordinates.
        """
        width=max(1,self.canvas.winfo_width());height=max(1,self.canvas.winfo_height())
        bw,bh=self.base.width(),self.base.height()
        ox,oy=self.offset
        columns=[3*max(0,min(bw-1,int((x-ox)/self.scale))) for x in range(width)]
        rows=[];cache={};stride=self.base.width()*3
        for y in range(height):
            sy=max(0,min(bh-1,int((y-oy)/self.scale)))
            if sy not in cache:
                row=self.pixels[sy*stride:(sy+1)*stride]
                cache[sy]=b''.join(row[x:x+3] for x in columns)
            rows.append(cache[sy])
        return tk.PhotoImage(master=self,data=f'P6\n{width} {height}\n255\n'.encode()+b''.join(rows),format='ppm')

    def cover_scale(self):
        # A single proportional image fills the preview by cropping, never
        # by stretching or repeating brickwork behind the original scene.
        return max(max(1,self.canvas.winfo_width())/self.base.width(),
                   max(1,self.canvas.winfo_height())/self.base.height())

    def clamp_offset(self):
        width,height=self.base.width()*self.scale,self.base.height()*self.scale
        self.offset=[min(0,max(self.canvas.winfo_width()-width,self.offset[0])),
                     min(0,max(self.canvas.winfo_height()-height,self.offset[1]))]

    def fit(self):
        self.overview=True
        self.view_scale=self.cover_scale()
        self.offset=[(self.canvas.winfo_width()-self.base.width()*self.scale)/2,
                     (self.canvas.winfo_height()-self.base.height()*self.scale)/2]
        self.render()

    def render(self):
        self.view_scale=max(self.scale,self.cover_scale())
        self.clamp_offset()
        self.scaled=self.viewport_image()
        self.canvas.delete('farm-image')
        self.canvas.create_image(0,0,image=self.scaled,anchor='nw',tags='farm-image')
        self.canvas.tag_lower('farm-image')
        self.hide_tooltip()

    def zoom(self,direction,x=None,y=None):
        minimum=self.cover_scale()
        levels=sorted({s for s in ZOOMS if s>=minimum}|{minimum*factor for factor in (1,1.5,2,3,4)})
        choices=[s for s in levels if s>self.scale+1e-9] if direction>0 else [s for s in levels if s<self.scale-1e-9]
        if not choices:return
        new_scale=choices[0] if direction>0 else choices[-1]
        x=self.canvas.winfo_width()/2 if x is None else x;y=self.canvas.winfo_height()/2 if y is None else y
        u=(x-self.offset[0])/self.scale;v=(y-self.offset[1])/self.scale
        self.overview=False;self.view_scale=new_scale
        self.offset=[x-u*self.scale,y-v*self.scale];self.render()

    def point(self,x,y):return ((x-self.offset[0])/(self.base.width()*self.scale),(y-self.offset[1])/(self.base.height()*self.scale))

    def screen_point(self,u,v):return (self.offset[0]+u*self.base.width()*self.scale,self.offset[1]+v*self.base.height()*self.scale)

    def motion(self,event):
        role=office_at(*self.point(event.x,event.y))
        self.presence.update(True,role)
        if self.on_presence:self.on_presence(True,role)
        if role!=self.hover_role:
            self.hover_role=role;self.hide_tooltip()
            if role:
                self.tooltip_after=self.after(350,lambda r=role,x=event.x_root,y=event.y_root:self.show_report(r,x,y))

    def leave(self,event=None):
        self.presence.update(False);self.hover_role=None;self.hide_tooltip()
        if self.on_presence:self.on_presence(False,None)

    def press(self,event):self.drag=(event.x,event.y,self.offset[0],self.offset[1]);self.hide_tooltip()

    def pan(self,event):
        if self.drag:
            self.overview=False
            x,y,ox,oy=self.drag;self.offset=[ox+event.x-x,oy+event.y-y]
            self.render()

    def enter_room(self,event):
        role=office_at(*self.point(event.x,event.y))
        if role:self.focus_office(role)

    def focus_office(self,role):
        if role not in OFFICES:return
        x0,y0,x1,y1=OFFICES[role];self.view_scale=max(ZOOMS[-1],self.cover_scale()*1.5);self.overview=False
        self.offset=[self.canvas.winfo_width()/2-(x0+x1)/2*self.base.width()*self.scale,
                     self.canvas.winfo_height()/2-(y0+y1)/2*self.base.height()*self.scale]
        self.render();self.presence.update(True,role)

    def show_report(self,role,x,y):
        self.tooltip_after=None
        if self.dead or self.hover_role!=role:return
        self.tooltip=tk.Toplevel(self);self.tooltip.overrideredirect(True)
        self.tooltip.configure(bg=COLORS[role]);self.tooltip.attributes('-topmost',True)
        try:body=self.report_provider(role)
        except Exception:body='This office report is temporarily unavailable.'
        tk.Label(self.tooltip,text=body,bg='#182335',fg='#eef3ff',font=('Segoe UI',9),justify='left',padx=12,pady=10).pack(padx=2,pady=2)
        self.tooltip.update_idletasks()
        left=min(x+18,self.winfo_screenwidth()-self.tooltip.winfo_reqwidth()-10)
        top=min(y+18,self.winfo_screenheight()-self.tooltip.winfo_reqheight()-40)
        self.tooltip.geometry(f'+{max(0,left)}+{max(0,top)}')

    def hide_tooltip(self):
        if self.tooltip_after:
            self.after_cancel(self.tooltip_after);self.tooltip_after=None
        if self.tooltip:
            self.tooltip.destroy();self.tooltip=None

    def animate(self):
        if self.dead:return
        self.canvas.delete('social')
        levels=self.presence.levels();now=time.monotonic()
        for role,level in levels.items():
            if level<=0:continue
            x0,y0,x1,y1=OFFICES[role]
            left,top=self.screen_point(x0,y0);right,bottom=self.screen_point(x1,y1)
            color=COLORS[role];pulse=2+2*level*(.5+.5*math.sin(now*7))
            self.canvas.create_rectangle(left,top,right,bottom,outline=color,width=pulse,tags='social')
            # Celebration belongs to the existing mascot's room. No fake work
            # status or invented replacement character is drawn.
            cx,cy=self.screen_point((x0+x1)/2,y0+(y1-y0)*.52)
            for i in range(3):
                angle=now*2+i*math.tau/3
                x=cx+math.cos(angle)*18*level;y=cy-18+math.sin(angle)*7
                self.canvas.create_text(x,y,text='✦',fill='#ffe9a1',font=('Segoe UI',max(9,int(12*level))),tags='social')
            if role==self.presence.hover:
                self.canvas.create_text(cx,cy-36,text='Happy you’re here!',fill='#fff0bf',font=('Segoe UI',10,'bold'),tags='social')
        self.animation=self.after(120 if any(levels.values()) else 250,self.animate)

    def destroyed(self,event):
        if event.widget is not self:return
        self.dead=True;self.hide_tooltip()
        try:self.after_cancel(self.animation)
        except tk.TclError:pass
