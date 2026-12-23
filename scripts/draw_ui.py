"""生成桌面工具栏图标和 Windows 应用图标。仅修改图标时需要 Pillow。"""
from PIL import Image, ImageDraw
from pathlib import Path

OUT = Path(__file__).resolve().parents[1] / 'assets'
S = 12
INK = '#445774'
A = '#2364d8'
WHITE = '#ffffff'
def draw(kind, color=INK):
    im=Image.new("RGBA",(24*S,24*S))
    d=ImageDraw.Draw(im)
    def pos(values):
        return tuple(round(i*S) for i in values)
    def rect(box,r=2,fill=None,outline=color,w=1.7):
        d.rounded_rectangle(pos(box),S*r,fill,outline,round(w*S))
    def circle(box,fill=None,outline=color,w=1.8):
        d.ellipse(pos(box),fill,outline,round(w*S))
    def path(*points,c=color,w=1.8):
        d.line(pos(points),fill=c,width=round(w*S),joint="curve")
        for x,y in (points[:2],points[-2:]):
            circle([x-w/2,y-w/2,x+w/2,y+w/2],c,None)
    if kind=="logo":
        rect((0,0,24,24),5,'#377eff',None)
        for y in (5.25,13):
            rect((4,y,20,y+5.8),1.45,WHITE,None)
            circle((6,y+2,7.8,y+3.8),'#1d55c4',None)
            path(12,y+2.9,17.5,y+2.9,c='#4e92ff',w=1.1)
    if kind=='disk':
        rect((2,4,22,20),3,'#e7f0ff',color)
        path(3,13,21,13)
        path(16,16.5,18,16.5)
    if kind=='folder':
        d.polygon(pos([1,5,9,5,12,8,23,8,23,20,1,20]),'#e8a333')
        rect((1,4,10,12),2,'#e8a333',None)
        rect((1,8,23,21),2,'#f7bf53',None)
    if kind=='file':
        rect((4,2,20,22))
        path(8,9,16,9)
        path(8,13,16,13)
        path(8,17,13,17)
    if kind=='cloud':
        for inset,fill in [(0,color),(1.75,'#e2f4f4')]:
            for x,y,r in [(6,14,5.4),(11.5,10.8,6.6),(17.4,13.7,5.7)]:
                r-=inset
                circle((x-r,y-r,x+r,y+r),fill,None)
            rect((6,12,17.5,19.4-inset),0,fill,None)
    if kind=='compare':
        rect((3,3,15,15))
        rect((9,9,21,21),2,'#162c49')
    if kind=='down':
        path(12,3,12,15)
        path(7,10,12,15,17,10)
        path(3,15,3,20,21,20,21,15)
    if kind=='database':
        path(4,6,4,18)
        path(20,6,20,18)
        for y in [9,15]:
            d.arc(pos((3.2,y,20.8,y+6)),0,180,fill=color,width=round(S*1.7))
        circle((3.2,2.2,20.8,9))
    if kind=='lens':
        circle((3,3,16.5,16.5))
        path(15,15,21,21,w=2)
    if kind=='open':
        path(10,5,4,5,4,20,19,20,19,14)
        path(13,3,21,3,21,11)
        path(20,4,11,13)
    if kind=='refresh':
        d.arc(pos((3,3,21,21)),0,295,fill=color,width=round(S*1.8))
        path(14,1.9,17.5,4.5,14.8,8.5)
    if kind=='copy':
        rect((8,8,21,22))
        path(5,16,3,16,3,2,16,2,16,5)
    if kind=='edit':
        path(4,20,5,15,16,4,20,8,9,19,4,20)
        path(13.5,6.5,17.5,10.5)
    if kind=='plus':
        path(12,5,12,19,w=2)
        path(5,12,19,12,w=2)
    if kind=='tree':
        rect((3,3,11,9),1)
        rect((13,14,21,20),1)
        path(6,9,6,17,13,17)
    return im

items=[('disk',A),('folder',None),('cloud','#158177'),('file',INK),('compare',WHITE),
       ('down',WHITE),('database',WHITE),('lens','#667690'),('open',INK),('refresh',INK),
       ('copy',INK),('edit',INK),('plus',WHITE),('tree',INK),('plus',A),('database',A)]
strip=Image.new('RGBA',(36+24*len(items),36))
for i,(name,c) in enumerate(items):
    strip.paste(draw(name,c).resize((20,20),Image.Resampling.LANCZOS),(38+i*24,8))
logo=draw('logo')
strip.paste(logo.resize((36,36),Image.Resampling.LANCZOS),(0,0))
strip.save(OUT/'ui_icons.png')
logo.resize((256,256),Image.Resampling.LANCZOS).save(OUT/'硬盘索引库.ico',sizes=[(s,s) for s in (16,24,32,48,64,128,256)])
