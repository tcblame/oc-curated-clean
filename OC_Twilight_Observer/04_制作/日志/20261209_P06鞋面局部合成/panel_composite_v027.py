from pathlib import Path
from PIL import Image,ImageDraw
import hashlib,json,io
import numpy as np
D=Path(__file__).resolve().parent
base=D.parent/'1209-next-four-live/DS20261126-05-P06_v022_模型原图.png'
donor=D.parent/'1209-r21-live/DS20261126-05-P06_v025_模型原图.png'
def ident(p):
 b=p.read_bytes()
 with Image.open(io.BytesIO(b)) as im: wh=list(im.size);mode=im.mode
 return dict(bytes=len(b),sha256=hashlib.sha256(b).hexdigest(),git_blob=hashlib.sha1(f'blob {len(b)}\0'.encode()+b).hexdigest(),dimensions=wh,mode=mode)
I=[ident(p) for p in [base,donor]]
assert [i['git_blob'] for i in I]==['633b92ed7f11838d37082bdde22bbcc358e7b9a6','7e5b8e09ae1f47d2ac9dee0127bd7603c399e04c']
A=np.asarray(Image.open(base));B=np.asarray(Image.open(donor));assert A.shape==B.shape==(1536,1024,3)
out=A.copy()
panels={'P1':[5,4,510,766],'P2':[516,4,1020,766],'P3':[5,772,510,1533],'P4':[516,772,1020,1533]}
shoes=[
 dict(label='远处朋友画面左鞋',vertices=[(61,1193),(63,1193),(66,1194),(69,1194),(72,1192),(73,1191),(74,1195),(75,1206),(74,1208),(70,1209),(64,1209),(61,1207),(60,1204),(61,1197)],source_dx=-1,source_dy=1),
 dict(label='远处朋友画面右鞋',vertices=[(80,1191),(83,1190),(88,1190),(89,1191),(89,1194),(91,1195),(91,1198),(92,1203),(94,1208),(94,1215),(92,1219),(89,1221),(82,1221),(77,1219),(75,1216),(76,1210),(77,1203),(78,1198),(79,1195)],source_dx=1,source_dy=0)
]
actual=np.zeros(A.shape[:2],bool);mm=[]
for shoe in shoes:
 shape=Image.new('1',(1024,1536));ImageDraw.Draw(shape).polygon(shoe['vertices'],fill=1)
 ys,xs=np.nonzero(np.asarray(shape));sy=ys+shoe['source_dy'];sx=xs+shoe['source_dx'];rgb=B[sy,sx].astype(int)
 # Source selection only. Reject lit near-white floor and orange skin; copy accepted donor pixels byte-for-byte.
 keep=(ys>=1191)&(rgb.max(1)<=225)&((rgb[:,0]-rgb[:,2])<=36)&((rgb[:,1]-rgb[:,2])<=26)
 ys,xs,sy,sx=ys[keep],xs[keep],sy[keep],sx[keep]
 assert (not actual[ys,xs].any()) and len(xs)>100
 out[ys,xs]=B[sy,sx];actual[ys,xs]=True
 def bbox(y,x):return [int(x.min()),int(y.min()),int(x.max())+1,int(y.max())+1]
 shoe.update(copied_pixels=len(xs),target_bbox_pixel_edges=bbox(ys,xs),donor_bbox_pixel_edges=bbox(sy,sx))
 mm.extend([[int(x),int(y),int(u),int(v)] for y,x,v,u in zip(ys,xs,sy,sx)])
diff=np.any(out!=A,axis=-1)
assert int(diff.sum())==int(actual.sum()) and np.array_equal(A[~actual],out[~actual])
for label,(x1,y1,x2,y2) in panels.items():
 if label!='P3': assert np.array_equal(A[y1:y2,x1:x2],out[y1:y2,x1:x2])
assert np.array_equal(A[1380:1532,8:135],out[1380:1532,8:135])
native=D/'DS20261126-05-P06_v027_PANEL_COMPOSITE.png';Image.fromarray(out).save(native,compress_level=6)
assert np.array_equal(np.asarray(Image.open(native)),out)
maskp=D/'v027_鞋面掩膜.png';Image.fromarray((actual*255).astype('uint8')).save(maskp)
difp=D/'v027_变更像素.png';Image.fromarray((diff*255).astype('uint8')).save(difp)
crop=(42,1155,113,1240); ci=Image.fromarray(out).crop(crop);ci.resize((ci.width*5,ci.height*5),Image.Resampling.NEAREST).save(D/'v027-shoes-visualization.png')
res=dict(image_id='DS20261126-05-P06',work_version='v027',route='PANEL_COMPOSITE',model_calls=0,model_event=None,mode='copy exact integer samples; no resize, interpolation, blending or repaint',base_v022=dict(**I[0],release_id=474639727,asset_id=853519737),donor_v025=dict(**I[1],release_id=474698661,asset_id=853776178),panel_bounds_half_open=panels,shoes=shoes,changed_pixels=int(diff.sum()),protected_pixels_identical=int((~actual).sum()),protected_outside_mask_diff_pixels=int((diff&~actual).sum()),P1_P2_P4_rgb_identical=True,P3_outside_masks_rgb_identical=True,foreground_Zhouyun_no_change=True,v027=ident(native),mask=ident(maskp),diff=ident(difp),pixel_map_coordinates='target_x,target_y,donor_x,donor_y (integer; upper-left origin)',pixel_map=mm)
(D/'v027_PANEL_COMPOSITE_零调用事实与差分.json').write_text(json.dumps(res,ensure_ascii=False,indent=2)+'\n')
print(json.dumps({k:v for k,v in res.items() if k!='pixel_map'},ensure_ascii=False,indent=2))
