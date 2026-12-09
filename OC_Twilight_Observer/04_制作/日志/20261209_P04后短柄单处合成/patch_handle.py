from pathlib import Path
import json,hashlib
from datetime import datetime,timezone
from PIL import Image
P=Path('.').resolve();frozen=json.loads((P/'v015_远短柄左脚_冻结.json').read_bytes())
base=P.parent/'DS20261126-05-P04_v014_模型原图.png';out=P/'DS20261126-05-P04_v015_PANEL_COMPOSITE.png'
def ids(data):return {'bytes':len(data),'sha256':hashlib.sha256(data).hexdigest(),'git_blob':hashlib.sha1(f'blob {len(data)}\0'.encode()+data).hexdigest()}
raw=base.read_bytes()
assert ids(raw)=={k:frozen['source'][k] for k in ids(raw)}
p=Image.open(base);assert p.mode=='RGB' and p.size==(1024,1536)
orig=p.copy();changed=p.copy()
# Each targeted pixel takes an exact color sampled from the existing handle or its
# shadow inside the same original bag. The near handle's edge is excluded.
mapping={
(971,1231):(971,1230),
(970,1232):(970,1230),(971,1232):(970,1229),(972,1232):(971,1230),(973,1232):(972,1228),
(972,1233):(967,1225),(973,1233):(971,1229),(974,1233):(972,1230),
(971,1234):(970,1230),(972,1234):(966,1225),(973,1234):(967,1225),(974,1234):(972,1227),
(972,1235):(970,1228),(973,1235):(967,1225),(974,1235):(970,1230),(975,1235):(972,1230),
(972,1236):(970,1227),(973,1236):(966,1225),(974,1236):(967,1225),(975,1236):(972,1229),
(973,1237):(970,1228),(974,1237):(970,1230),(975,1237):(971,1229)
}
x0,y0,x1,y1=frozen['frozen_matte_half_open'];assert all(x0<=x<x1 and y0<=y<y1 for x,y in mapping)
delta=[]
for (x,y),source in mapping.items():
 c=orig.getpixel(source);a=orig.getpixel((x,y))
 if a!=c:
  changed.putpixel((x,y),c);delta.append({'target':[x,y],'sample':list(source),'before':a,'after':c})
assert delta
changed.save(out,format='PNG',compress_level=9)
review=Image.open(out);assert review.size==orig.size and review.mode==orig.mode
actual={(j%1024,j//1024) for j,(a,b) in enumerate(zip(orig.getdata(),review.getdata(),strict=True)) if a!=b}
assert actual=={tuple(i['target']) for i in delta}
assert all(review.getpixel(tuple(a['target']))==orig.getpixel(tuple(a['sample'])) for a in delta)
mask=Image.new('L',orig.size)
for pos in actual:mask.putpixel(pos,255)
maskf=P/'v015_实际二值掩膜.png';mask.save(maskf)
m=tuple(mask.getbbox());assert m==(x0,y0,x1,y1),m
maps=P/'v015_逐点来源映射.json';maps.write_text(json.dumps(delta,ensure_ascii=False,indent=2)+'\n')
rec={**frozen,'frozen_at':(P/'v015_frozen_at_utc.txt').read_text().strip(),'created_at':datetime.now(timezone.utc).isoformat().replace('+00:00','Z'),'output':dict(version='v015',file=out.name,**ids(out.read_bytes()),width=1024,height=1536),'mask':dict(file=maskf.name,**ids(maskf.read_bytes()),white_values=[0,255],nonzero_pixel_count=len(actual),bbox_half_open=m),'map':dict(file=maps.name,**ids(maps.read_bytes())),'actual_script':dict(file='patch_handle.py',**ids((P/'patch_handle.py').read_bytes())),'pixel_diff':{'changed_rgb_pixels':len(actual),'outside_mask_changes':0,'outside_half_open_bbox_changes':0,'unchanged_exact_rgb_pixels':1024*1536-len(actual),'frame_dimensions_unchanged':True},'release_eligible':False,'review_status':'pending_independent_full_image_review'}
(P/frozen['record_filename']).write_text(json.dumps(rec,ensure_ascii=False,indent=2)+'\n')
for lab,im in [('before',orig),('after',review)]:
 im.crop((939,1209,1006,1250)).resize((804,492),Image.Resampling.NEAREST).save(P/f'{lab}_诊断局部.png')
print(json.dumps({k:rec[k] for k in ('output','mask','pixel_diff','created_at')},ensure_ascii=False))
