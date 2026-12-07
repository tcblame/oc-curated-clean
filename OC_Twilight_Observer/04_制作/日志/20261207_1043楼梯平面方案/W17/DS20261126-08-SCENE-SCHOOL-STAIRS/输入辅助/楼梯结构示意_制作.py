"""Geometry-only plan for a model input. This is not a comic image."""
from PIL import Image, ImageDraw
from pathlib import Path
p=Path(__file__).parent
im=Image.new('RGB',(900,900),'#f5f4ef'); d=ImageDraw.Draw(im)
# Rectangular landing at [160,350] x [260,450]. Both adjacent sides are fully open.
d.rectangle((160,260,350,450), fill='#ecdba4')
d.rectangle((160,450,350,690), fill='#afd2e1')
d.rectangle((350,260,650,450), fill='#c6d7aa')
d.rectangle((650,260,800,450), fill='#f8d89a')
ink='#2b3743'
d.line([(160,690),(160,260),(800,260),(800,450),(350,450),(350,690)],fill=ink,width=6,joint='curve')
for y in range(450,691,30): d.line([(160,y),(350,y)],fill='#46677a',width=4)
for x in range(350,651,37): d.line([(x,260),(x,450)],fill='#5c704b',width=4)
d.line([(350,260),(350,450)],fill='#5c704b',width=5)
d.line([(650,260),(650,450)],fill='#5c704b',width=5)
# Landing north side is closed; the one threshold lies beyond the end of the green flight.
d.line([(157,254),(350,254)], fill='#294153', width=15)
door='#a26d32'
d.line([(723,263),(723,299)],fill=door,width=12)
d.line([(723,408),(723,448)],fill=door,width=12)
d.line([(725,302),(725,405)],fill='#e6b959',width=5)
route='#9d2743'
d.line([(255,675),(255,355),(760,355)],fill=route,width=9,joint='curve')
d.polygon([(772,355),(751,342),(751,368)],fill=route)
im.save(p/'楼梯空间辅助示意_非漫画原图.png')
