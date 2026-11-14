from pathlib import Path
import subprocess,os,sys,json,shutil,time
manifest=Path(sys.argv[1]);message=sys.argv[2];root=Path(sys.argv[3])if len(sys.argv)>3 else Path('/mnt/d/th/oc');base=Path('/mnt/d/th/oc-review-runtime/20261114/commit-work');base.mkdir(exist_ok=True)
paths=sorted(set(json.loads(manifest.read_text())));assert paths and all(not Path(p).is_absolute()and '..'not in Path(p).parts for p in paths)
def git(*args,env=None,data=None,check=True):
 r=subprocess.run(['git','-c','core.autocrlf=true','-c','diff.renames=false','--literal-pathspecs',*args],cwd=root,env=env,input=data,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
 if check and r.returncode:raise RuntimeError(r.stderr.decode(errors='replace')or r.stdout.decode(errors='replace'))
 return r
head=git('rev-parse','HEAD').stdout.decode().strip();original_entries=git('ls-files','--stage','-z').stdout;staged=[x.decode()for x in git('diff','--cached','--name-only','-z').stdout.split(b'\0')if x];assert not set(staged).intersection(paths),'Target already staged before task; separate patch needed'
index_path=Path(git('rev-parse','--git-path','index').stdout.decode().strip());index_path=index_path if index_path.is_absolute()else root/index_path
tmp=base/f'index-{os.getpid()}';shutil.copy2(index_path,tmp);env=dict(os.environ,GIT_INDEX_FILE=str(tmp));head_entries={}
for raw in git('ls-tree','-r','-z','HEAD').stdout.split(b'\0'):
 if raw:
  meta,p=raw.split(b'\t',1);mode,kind,oid=meta.split();head_entries[p.decode()]=(mode,oid)
def set_entries(table,targets):
 data=b''
 for p in targets:
  mode,oid=table.get(p,(b'0',b'0'*40));data+=mode+b' '+oid+b'\t'+p.encode()+b'\0'
 if data:git('update-index','-z','--index-info',env=env,data=data)
original_table={}
for raw in original_entries.split(b'\0'):
 if raw:
  meta,p=raw.split(b'\t',1);mode,oid,stage=meta.split();assert stage==b'0','Unmerged index';original_table[p.decode()]=(mode,oid)
set_entries(head_entries,staged)
existing=[p for p in paths if(root/p).is_file()];deleted=[p for p in paths if not(root/p).exists()and p in head_entries]
if existing:
 pf=base/f'paths-{os.getpid()}';pf.write_bytes(b'\0'.join(p.encode()for p in existing)+b'\0');git('add','--sparse','--pathspec-from-file='+str(pf),'--pathspec-file-nul',env=env)
if deleted:git('update-index','--force-remove','-z','--stdin',env=env,data=b'\0'.join(p.encode()for p in deleted)+b'\0')
changed={x.decode()for x in git('diff','--cached','--name-only','-z',env=env).stdout.split(b'\0')if x};assert changed<=set(paths),(changed-set(paths))
if not changed:print('NO_CHANGES');tmp.unlink();sys.exit(0)
git('diff','--cached','--check','--diff-filter=ACMRTUXB',env=env);print(git('diff','--cached','--stat','--diff-filter=ACMRTUXB',env=env).stdout.decode().splitlines()[-1],flush=True);print('Pure deletion paths checked exactly:',len([p for p in git('diff','--cached','--name-only','--diff-filter=D','-z',env=env).stdout.split(b'\0')if p]),flush=True)
git('commit','--quiet','-m',message,env=env);print('Local commit written; hooks executed normally',flush=True)
new=git('rev-parse','HEAD').stdout.decode().strip();assert git('rev-parse','HEAD^').stdout.decode().strip()==head
actual={x.decode()for x in git('diff-tree','--no-commit-id','--name-only','-r','HEAD','-z').stdout.split(b'\0')if x};assert actual==changed
assert git('ls-files','--stage','-z').stdout==original_entries,'Real staged entries changed concurrently; commit exists, index not overwritten'
set_entries(original_table,staged)
lock=index_path.with_name('index.lock');fd=os.open(lock,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600)
try:
 with os.fdopen(fd,'wb')as f:
  with tmp.open('rb')as src:shutil.copyfileobj(src,f)
 os.replace(lock,index_path)
finally:
 if lock.exists():lock.unlink()
remaining={x.decode()for x in git('diff','--cached','--name-only','-z').stdout.split(b'\0')if x};assert remaining==set(staged),(remaining,staged)
print('Verified commit',new[:8],'exact files',len(changed),'unrelated staged paths preserved',staged,flush=True)
print(git('show','--stat=90,60,5','--diff-filter=ACMRTUXB','--oneline','HEAD').stdout.decode(),flush=True)
print(git('status','--short').stdout.decode(),flush=True)
tmp.unlink()
