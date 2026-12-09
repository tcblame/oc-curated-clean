from pathlib import Path
from PIL import Image
import hashlib,json,datetime
s=Path('/workspace/shared/dec06review/1209-p06-panel-composite/DS20261126-05-P06_v027_PANEL_COMPOSITE.png')
b=s.read_bytes(); img=Image.open(s).convert('RGB')
digest=lambda x:hashlib.sha256(x).hexdigest()
git=lambda x:hashlib.sha1(f'blob {len(x)}\0'.encode()+x).hexdigest()
assert digest(b)=='d1f59182701bfba2596ee5c10bf1c5e193a6b7961670df51ba45ae051f4019ff' and img.size==(1024,1536)
row={660:(307,314),661:(304,315),662:(301,315),663:(294,315),664:(289,315),665:(288,316),666:(286,316),667:(284,317),668:(283,317),669:(283,316),670:(283,308),671:(281,304),672:(283,304),673:(286,302),674:(291,302),675:(297,301)}
keep={(275,672),(286,674),(296,675),(300,676),(306,677),(320,677),(309,673),(313,674),(318,671),(332,674)}
items=[]
for y,(x0,x1) in row.items():
 for x in range(x0,x1):
  if (x,y) in keep: continue
  # Lower-right fill samples from the intact blue-gray inside face, not near the pale lump.
  if y==675:
   sx=293+min(2,(x-297)//2); sy=675
  elif y>=669 and x>=300:
   sx=310+min(4,(x-300)//2); sy=min(674,y+1)
  else:
   sx=x+(1 if x<308 else 0); sy=657+(1 if y>=667 else 0)
  rgb=img.getpixel((sx,sy))
  if y!=675:
   assert rgb[2]>rgb[0]+12 and max(rgb)<175, (x,y,sx,sy,rgb)
  else:
   assert max(rgb)-min(rgb)<20 and 160<max(rgb)<194, (x,y,sx,sy,rgb)
  if img.getpixel((x,y))!=rgb:
   items.append(dict(target_x=x,target_y=y,donor_x=sx,donor_y=sy,rgb=rgb))
out=Path('/workspace/shared/dec06review/1210-hour0443')
j=out/'P06_v027_G1篮内候选逐像素映射C_未执行.jsonl'
j.write_text(''.join(json.dumps(v,ensure_ascii=False,separators=(',',':'))+'\n' for v in items))
mapping=j.read_bytes()
facts={'image_id':'DS20261126-05-P06','work_order_id':'READER-20261206-LAUNDRY-P06','status':'proposed_mapping_pending_independent_geometry_review_and_formal_route','base':{'version':'v027','bytes':len(b),'sha256':digest(b),'git_blob':git(b),'width':img.width,'height':img.height,'release_id':474711194,'asset_id':853826543},'created_at':datetime.datetime.now(datetime.timezone.utc).isoformat(),'mapping':{'path':j.name,'bytes':len(mapping),'sha256':digest(mapping),'git_blob':git(mapping),'changed_target_count_if_applied':len(items),'target_bbox_half_open':[min(v['target_x'] for v in items),min(v['target_y'] for v in items),max(v['target_x'] for v in items)+1,max(v['target_y'] for v in items)+1],'donor_bbox_half_open':[min(v['donor_x'] for v in items),min(v['donor_y'] for v in items),max(v['donor_x'] for v in items)+1,max(v['donor_y'] for v in items)+1],'donor_same_png':True},'protected_anchors':[dict(x=x,y=y,rgb=img.getpixel((x,y))) for x,y in sorted(keep)],'model_call_count':0,'png_writes':0,'execution_note':'Candidate C, no composite executed. Preserves original y676 highlight, y675 x<=296 and right wall. y675 x297–300 uses the same row neutral transition (x293–294), rather than dark blue fill. y674 x291–301 is the peach segment; y674 x<=290 and x>=302 unchanged. Added left slope points only (281,671),(282,671),(283,672),(286,673). Source part touching lip must be evaluated as a seam continuation rather than misreported as basket inner face. Independent review and appropriate route mandatory.'}
(out/'P06_v027_G1篮内候选映射C事实_未执行.json').write_text(json.dumps(facts,ensure_ascii=False,indent=2)+'\n')
print(json.dumps(facts,ensure_ascii=False))
