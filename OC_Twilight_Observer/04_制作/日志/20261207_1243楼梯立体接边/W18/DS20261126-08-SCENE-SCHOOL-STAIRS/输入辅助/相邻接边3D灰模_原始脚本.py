"""Technical 3D guide for the stairs reference: two adjoining full-width edges.
No panel, no model art, not a historical input or an approved generation request.
"""
import struct,hashlib,json
from pathlib import Path
import numpy as np
from PIL import Image
W,H=880,1100
out=Path.cwd()
# Shared southeast platform corner is (2,0,1.4). South first flight runs +Y then
# east second flight +X. Space is a cutaway with no rail crossing a walkable join.
projection_camera=np.array([14.,-18.,23.])
N=projection_camera/np.linalg.norm(projection_camera)
U=np.cross(np.array([0.,0.,1.]),N); U/=np.linalg.norm(U)
V=np.cross(N,U)
T=np.array([2.6,-.65,1.10])
S=96
def project(v):
 d=np.array(v)-T
 return np.array([W/2+S*d@U,H*.49-S*d@V,d@N])
pix=np.full((H,W,3),(239,240,242),dtype='uint8'); z=np.full((H,W),-np.inf)
def tri(points,color):
 a,b,c=np.array([project(p) for p in points]); xl=max(0,int(min(a[0],b[0],c[0]))); yl=max(0,int(min(a[1],b[1],c[1])))
 xh=min(W,int(max(a[0],b[0],c[0]))+2);yh=min(H,int(max(a[1],b[1],c[1]))+2)
 if xl>=xh or yl>=yh:return
 x,y=np.meshgrid(np.arange(xl,xh)+.5,np.arange(yl,yh)+.5)
 k=(b[1]-c[1])*(a[0]-c[0])+(c[0]-b[0])*(a[1]-c[1])
 if abs(k)<1e-10:return
 s=((b[1]-c[1])*(x-c[0])+(c[0]-b[0])*(y-c[1]))/k
 t=((c[1]-a[1])*(x-c[0])+(a[0]-c[0])*(y-c[1]))/k; u=1-s-t
 zz=a[2]*s+b[2]*t+c[2]*u; zg=z[yl:yh,xl:xh]
 good=(s>=-1e-7)&(t>=-1e-7)&(u>=-1e-7)&(zz>zg)
 zg[good]=zz[good];pix[yl:yh,xl:xh][good]=color
def quad(points,c):
 tri(points[:3],c); tri([points[0],points[2],points[3]],c)
def box(x,y,a,b,z0,z1,shade=203):
 P=[(x,y,z0),(a,y,z0),(a,b,z0),(x,b,z0),(x,y,z1),(a,y,z1),(a,b,z1),(x,b,z1)]
 for v,offset in (((0,1,5,4),-36),((1,2,6,5),-75),((2,3,7,6),-48),((3,0,4,7),-60),((4,5,6,7),0)):
  g=max(0,min(255,shade+offset));quad([P[i] for i in v],(g,g,min(255,g+3)))
box(0,0,2,2,.98,1.4)
box(0,-3.20,2,-2.64,1.15,2.60,204)
for j in range(6):
 y0=-.44*(6-j);y1=-.44*(5-j);zt=2.60-j*.2
 box(0,y0,2,y1,1.15,zt,202);box(0,y1-.035,2,y1,zt-.017,zt+.001,165)
for j in range(7):
 x0=2+.40*j;x1=2+.40*(j+1);zt=1.20-j*.17
 box(x0,0,x1,2,-.18,zt,202);box(x1-.035,0,x1,2,zt-.017,zt+.001,165)
box(4.8,0,5.75,2,-.18,0,207)
# Exit portal as two posts and a header facing the bottom flat; no closed wall.
box(5.70,-.02,5.83,.17,0,1.67,160);box(5.70,1.83,5.83,2.02,0,1.67,160)
box(5.70,-.02,5.83,2.02,1.67,1.84,175)
raw=out/'学校楼梯相邻边_3D空间样图_非模型未启用.png'
Image.fromarray(pix).save(raw)
b=raw.read_bytes()
log=dict(kind='orthographic_depth_buffered_geometry_study_only',dimensions=[W,H],bytes=len(b),sha256=hashlib.sha256(b).hexdigest(),
 shared_landing={'top_z':1.4,'south_incoming_edge':[[0,0,1.4],[2,0,1.4]],'east_outgoing_edge':[[2,0,1.4],[2,2,1.4]],'orthogonality_degrees':90,'endpoint_in_common':[2,0,1.4]},
 test='Both edge vectors have dot product zero. This is a cutaway technical geometry source, not an approved input, archived native output, or image release.')
(out/'stairs-graybox-identity.json').write_text(json.dumps(log,ensure_ascii=False,indent=2)+'\n')
print(json.dumps(log,ensure_ascii=False))
