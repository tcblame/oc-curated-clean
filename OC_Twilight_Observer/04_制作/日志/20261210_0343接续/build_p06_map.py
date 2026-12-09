from pathlib import Path
from PIL import Image
import hashlib,json,datetime
s=Path('/workspace/shared/dec06review/1209-p06-panel-composite/DS20261126-05-P06_v027_PANEL_COMPOSITE.png')
b=s.read_bytes(); img=Image.open(s).convert('RGB')
digest=lambda x:hashlib.sha256(x).hexdigest()
git=lambda x:hashlib.sha1(f'blob {len(x)}\0'.encode()+x).hexdigest()
assert digest(b)=='d1f59182701bfba2596ee5c10bf1c5e193a6b7961670df51ba45ae051f4019ff' and img.size==(1024,1536)
row={660:(306,315),661:(303,316),662:(300,316),663:(293,316),664:(288,316),665:(287,317),666:(285,317),667:(283,318),668:(282,318),669:(282,318),670:(282,310),671:(282,305),672:(282,305),673:(286,304),674:(288,302),675:(293,301)}
keep={(275,672),(286,674),(296,675),(300,676),(306,677),(320,677),(309,673),(313,674),(318,671),(332,674)}
items=[]
for y,(x0,x1) in row.items():
 sy=657+(y-660)//5
 for x in range(x0,x1):
  if (x,y) in keep: continue
  sx=x+(1 if x<308 else 0)
  rgb=img.getpixel((sx,sy))
  assert rgb[2]>rgb[0]+12 and max(rgb)<150, (x,y,sx,sy,rgb)
  if img.getpixel((x,y))!=rgb:
   items.append(dict(target_x=x,target_y=y,donor_x=sx,donor_y=sy,rgb=rgb))
out=Path('/workspace/shared/dec06review/1210-hour0343')
j=out/'P06_v027_G1篮内候选逐像素映射_未执行.jsonl'
j.write_text(''.join(json.dumps(v,ensure_ascii=False,separators=(',',':'))+'\n' for v in items))
mapping=j.read_bytes()
facts={'image_id':'DS20261126-05-P06','work_order_id':'READER-20261206-LAUNDRY-P06','status':'proposed_mapping_pending_independent_geometry_review_and_formal_route','base':{'version':'v027','bytes':len(b),'sha256':digest(b),'git_blob':git(b),'width':img.width,'height':img.height,'release_id':474711194,'asset_id':853826543},'created_at':datetime.datetime.now(datetime.timezone.utc).isoformat(),'mapping':{'path':j.name,'bytes':len(mapping),'sha256':digest(mapping),'git_blob':git(mapping),'changed_target_count_if_applied':len(items),'target_bbox_half_open':[min(v['target_x'] for v in items),min(v['target_y'] for v in items),max(v['target_x'] for v in items)+1,max(v['target_y'] for v in items)+1],'donor_bbox_half_open':[min(v['donor_x'] for v in items),min(v['donor_y'] for v in items),max(v['donor_x'] for v in items)+1,max(v['donor_y'] for v in items)+1],'donor_same_png':True},'protected_anchors':[dict(x=x,y=y,rgb=img.getpixel((x,y))) for x,y in sorted(keep)],'model_call_count':0,'png_writes':0,'execution_note':'Same-image neighbor RGB only. No composite executed; independent scrutiny must reject or revise edges crossing near lip, basket structure or wrist. Shoe checker cannot accept this G1 route.'}
(out/'P06_v027_G1篮内候选映射事实_未执行.json').write_text(json.dumps(facts,ensure_ascii=False,indent=2)+'\n')
print(json.dumps(facts,ensure_ascii=False))
