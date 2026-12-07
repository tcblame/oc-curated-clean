"""Create a new technical projection; no source image, no model output."""
import json,hashlib
from pathlib import Path
import subprocess
p=Path.cwd()
parts=['<svg xmlns="http://www.w3.org/2000/svg" width="1000" height="1120" viewBox="0 0 1000 1120">','<rect width="1000" height="1120" fill="#f5f4ef"/>']
def xy(v):
 x,y,z=v;return (535+114*x+4*y-42*z,270+108*y-62*z+4*x)
def face(v,color):
 points=' '.join(f'{x:.2f},{y:.2f}' for x,y in map(xy,v))
 parts.append(f'<polygon points="{points}" fill="{color}" stroke="#686966" stroke-width="1.7" stroke-linejoin="round"/>')
def top(x0,y0,x1,y1,z,c):face([(x0,y0,z),(x1,y0,z),(x1,y1,z),(x0,y1,z)],c)
def xface(x,y0,y1,z0,z1,c):face([(x,y0,z0),(x,y1,z0),(x,y1,z1),(x,y0,z1)],c)
def yface(y,x0,x1,z0,z1,c):face([(x0,y,z0),(x1,y,z0),(x1,y,z1),(x0,y,z1)],c)
# Plan: platform [0,2]x[0,2]; shared corner [0,2]. Left descent moves
# +x and lower descent moves +y. A flat beyond the last tread meets the gate.
dz=.19
xbreak=[-3.02,-2.28,-1.71,-1.14,-.57,0]
ylower=[2,2.58,3.16,3.74,4.32,4.90]
zplat=5*dz
for j in range(5):
 z=zplat+(5-j)*dz
 top(xbreak[j],0,xbreak[j+1],2,z,'#c9cbc0')
 xface(xbreak[j+1],0,2,z-dz,z,'#a3a69b')
top(0,0,2,2,zplat,'#dedfd1')
for j in range(5):
 z=zplat-(j+1)*dz
 yface(ylower[j],0,2,z,z+dz,'#a5aba2')
 top(0,ylower[j],2,ylower[j+1],z,'#c2c8bd')
# Last tread and ground match in elevation; draw one unbroken horizontal zone.
parts.pop()
top(0,ylower[-2],2,6.75,0,'#d8dacd')
# Exterior threshold at same height. No nearby rails, so all landing edges remain visible.
top(0,6.75,2,7.48,0,'#e7e1cf')
for a,b in [(0,.17),(1.83,2)]:
 yface(6.75,a,b,0,1.43,'#8d988d')
yface(6.75,0,2,1.43,1.62,'#9ca496')
parts.append('</svg>')
a='\n'.join(parts)+'\n';(p/'near-overhead-geometry.svg').write_text(a)
subprocess.run(["inkscape","near-overhead-geometry.svg","--export-filename=near-overhead-geometry.png"],check=True)
b=(p/'near-overhead-geometry.png').read_bytes()
key=dict(kind='technical_composition_reference_new_synthetic_no_source_edit',platform_edges=[[[0,0,zplat],[0,2,zplat]],[[0,2,zplat],[2,2,zplat]]],shared_corner=[0,2,zplat],axes_dot_product=0,rises=[5,5],tread_increment_m=dz,exit_plane_z=0,bytes=len(b),sha256=hashlib.sha256(b).hexdigest(),git_blob=hashlib.sha1(f'blob {len(b)}\0'.encode()+b).hexdigest(),image_is_not_a_model_output=True)
(p/'near-overhead-geometry.json').write_text(json.dumps(key,ensure_ascii=False,indent=2)+'\n')
print(json.dumps(key))
