const assert = require('node:assert/strict');
const {execFileSync} = require('node:child_process');
const {createHash} = require('node:crypto');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const toolDir = path.join(__dirname, '..');
const reader = fs.readFileSync(path.join(toolDir, 'Dot从GitHub读取原件.js'), 'utf8');

test('已注册工具按固定提交还原非 P07 条目，拒绝版本不符的原件', async t => {
  const temp = fs.mkdtempSync(path.join(os.tmpdir(), 'dot-registered-tools-'));
  t.after(() => fs.rmSync(temp, {recursive: true, force: true}));
  const bridge = 'OC_Twilight_Observer/04_制作/素材读取桥接';
  const source = '参考图.png';
  const original = Buffer.from([0x89, 0x50, 0x4e, 0x47, 0, 0xff]);
  const sourceBlob = createHash('sha1').update('blob ' + original.length + '\0').update(original).digest('hex');
  fs.writeFileSync(path.join(temp, source), original);
  execFileSync('python3', [path.join(toolDir, 'GitHub原件读取桥接.py'), 'export',
    '--repo-root', temp, '--bridge-dir', path.join(temp, bridge), '--asset', 'ref_v002=' + source]);
  const fixedRef = 'a'.repeat(40);
  const prefix = 'https://github.com/tcblame/oc-curated/blob/' + fixedRef + '/';
  const fetched = [];
  const tools = {
    mcp__github__fetch: ({url}) => {
      assert.ok(url.startsWith(prefix));
      const file = decodeURIComponent(url.slice(prefix.length));
      fetched.push(file);
      return {content: [{type: 'text', text: fs.readFileSync(path.join(temp, file), 'utf8')}]};
    },
    exec_command: ({cmd}) => ({exit_code: 0, output: execFileSync('/bin/bash', ['-c', cmd], {encoding: 'utf8'})}),
  };
  const options = {entryId: 'ref_v002', sourceBlob, fixedRef, workspace: path.join(temp, 'restored')};
  const context = vm.createContext({tools, ALL_TOOLS: Object.keys(tools).map(name => ({name})), options});
  const run = () => vm.runInContext('restoreMaterialWithAvailableTools(options)', context);
  vm.runInContext(reader, context);
  const receipt = await run();
  assert.equal(receipt.entryId, options.entryId);
  assert.equal(receipt.sourceGitBlob, sourceBlob);
  assert.deepEqual(fs.readFileSync(path.join(options.workspace, source)), original);
  assert.equal(fetched.length, 1 + receipt.parts);
  options.sourceBlob = 'b'.repeat(40);
  fetched.length = 0;
  await assert.rejects(run, /索引与当前原件不符/);
  assert.deepEqual(fetched, [bridge + '/读取索引.txt']);
});

test('P02 只执行固定生产版本的还原程序，成功后返回独立目录', async t => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "dot-p02-'"));
  t.after(() => fs.rmSync(tmp, {recursive: true, force: true}));
  const blob = data => createHash('sha1').update('blob ' + data.length + '\0').update(data).digest('hex');
  const entry = ['import pathlib,sys', 'assert sys.argv[1] == "restore"',
    'assert sys.argv[2] == "--expected-tip" and sys.argv[3] == "a"*40',
    'assert sys.argv[4] == "--dest"', 'pathlib.Path(sys.argv[5], "checked").touch()'].join('\n');
  const packagePath = path.join(tmp, 'P02只读历史.pyz');
  execFileSync('python3', ['-c', 'import sys,zipfile\nwith zipfile.ZipFile(sys.argv[1],"w") as z: z.writestr("__main__.py",sys.argv[2])', packagePath, entry]);
  const bridge = 'OC_Twilight_Observer/04_制作/素材读取桥接';
  execFileSync('python3', [path.join(toolDir, 'GitHub原件读取桥接.py'), 'export', '--repo-root', tmp,
    '--bridge-dir', path.join(tmp, bridge), '--asset', 'p02_prompt_history=P02只读历史.pyz']);
  const options = {materialRef: 'b'.repeat(40), productionRef: 'a'.repeat(40), packageBlob: blob(fs.readFileSync(packagePath)),
    loaderBlob: blob(Buffer.from(entry)), workspace: path.join(tmp, 'cache')};
  const prefix = 'https://github.com/tcblame/oc-curated/blob/' + options.materialRef + '/';
  const tools = {
    mcp__github__fetch: ({url}) => {
      assert.ok(url.startsWith(prefix));
      return fs.readFileSync(path.join(tmp, decodeURIComponent(url.slice(prefix.length))), 'utf8');
    },
    exec_command: ({cmd}) => {
      const r = require('node:child_process').spawnSync('/bin/bash', ['-c', cmd], {encoding: 'utf8'});
      return {exit_code: r.status, output: r.stdout + r.stderr};
    }
  };
  const ctx = vm.createContext({tools, ALL_TOOLS: Object.keys(tools).map(name => ({name})), options});
  vm.runInContext(reader, ctx);
  const restore = () => vm.runInContext('restoreP02HistoryWithAvailableTools(options)', ctx);
  const result = await restore();
  assert.equal(result.production_ref, options.productionRef);
  assert.ok(fs.existsSync(path.join(result.repo_root, 'checked')));
  options.loaderBlob = 'f'.repeat(40);
  await assert.rejects(restore, /运行入口与生产提交不符/);
  assert.equal(fs.readdirSync(path.dirname(result.repo_root)).filter(n => n.startsWith('checkout-')).length, 1);
});
