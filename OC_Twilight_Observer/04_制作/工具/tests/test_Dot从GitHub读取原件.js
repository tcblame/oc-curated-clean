const assert = require('node:assert/strict');
const {execFileSync} = require('node:child_process');
const {createHash, randomBytes} = require('node:crypto');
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

test('固定提交恢复分块清单，仅获取变化或损坏的块，并核对逻辑原字节', async t => {
  const temp = fs.mkdtempSync(path.join(os.tmpdir(), 'dot-chunked-manifest-'));
  t.after(() => fs.rmSync(temp, {recursive: true, force: true}));
  const production = 'OC_Twilight_Observer/04_制作';
  const manifest = production + '/漫画生产清单.json';
  const bridge = production + '/素材读取桥接';
  const prefix = 'https://github.com/tcblame/oc-curated/blob/';
  const loader = path.join(toolDir, '漫画清单存储.py');
  const workspace = path.join(temp, 'restored');
  const targetLoader = path.join(workspace, production, '工具', path.basename(loader));
  const gitBlob = data => createHash('sha1').update('blob ' + data.length + '\0').update(data).digest('hex');
  const build = (ref, raw, previous, chunked = true) => {
    const server = path.join(temp, ref);
    const source = path.join(server, manifest);
    fs.mkdirSync(path.dirname(source), {recursive: true});
    fs.writeFileSync(source, raw);
    if (chunked) {
      execFileSync('python3', ['-B', '-c', [
        'import importlib, pathlib, sys',
        'root = pathlib.Path(sys.argv[2])',
        'sys.path.insert(0, sys.argv[1])',
        'codec = importlib.import_module("漫画清单存储")',
        'manifest = root / codec.MANIFEST',
        'index, parts = codec.encode(manifest.read_bytes())',
        'manifest.write_bytes(index)',
        'for name, data in parts.items():',
        '    target = root / name',
        '    target.parent.mkdir(parents=True, exist_ok=True)',
        '    target.write_bytes(data)',
      ].join('\n'), toolDir, server]);
    }
    if (previous) fs.cpSync(path.join(temp, previous, bridge), path.join(server, bridge), {recursive: true});
    execFileSync('python3', [path.join(toolDir, 'GitHub原件读取桥接.py'), 'export', '--repo-root', server,
      '--bridge-dir', path.join(server, bridge), '--asset', 'production_manifest=' + manifest]);
    return gitBlob(fs.readFileSync(source));
  };
  const raw = Buffer.from(JSON.stringify({made_up: randomBytes(600 * 1024).toString('base64')}) + '\n');
  const updated = Buffer.from(raw);
  updated[400000] = updated[400000] === 65 ? 66 : 65;
  const firstRef = 'a'.repeat(40);
  const nextRef = 'b'.repeat(40);
  const firstBlob = build(firstRef, raw);
  const nextBlob = build(nextRef, updated, firstRef);
  const fetched = [];
  let damageResponse;
  const options = {entryId: 'production_manifest', sourceBlob: firstBlob, fixedRef: firstRef, workspace};
  const tools = {
    mcp__github__fetch: ({url}) => {
      assert.ok(url.startsWith(prefix + options.fixedRef + '/'));
      const file = decodeURIComponent(url.slice(prefix.length + 41));
      const contents = fs.readFileSync(path.join(temp, options.fixedRef, file));
      fetched.push(file);
      if (file === damageResponse) return 'AAAA';
      if (file.includes('/清单分块/')) {
        return {content: [{type: 'text', text: JSON.stringify({encoding: 'base64', content: contents.toString('base64')})}]};
      }
      return contents.toString('utf8');
    },
    exec_command: ({cmd}) => {
      const result = require('node:child_process').spawnSync('/bin/bash', ['-c', cmd], {encoding: 'utf8'});
      assert.equal(result.error, undefined);
      return {exit_code: result.status, output: result.stdout + result.stderr};
    },
  };
  const context = vm.createContext({tools, ALL_TOOLS: Object.keys(tools).map(name => ({name})), options});
  vm.runInContext(reader, context);
  const run = () => vm.runInContext('restoreMaterialWithAvailableTools(options)', context);
  const blockFetches = () => fetched.filter(file => file.includes('/清单分块/'));
  await assert.rejects(run, /缺少与固定生产提交一致的漫画清单存储/);
  fs.mkdirSync(path.dirname(targetLoader), {recursive: true});
  fs.copyFileSync(loader, targetLoader);
  const first = await run();
  const firstBlocks = blockFetches();
  const parseReceipt = reply => JSON.parse(reply.result.split('\n')[0]);
  assert.equal(parseReceipt(first).logical_git_blob, gitBlob(raw));
  assert.equal(parseReceipt(first).source_git_blob, firstBlob);
  assert.ok(firstBlocks.length > 1);
  assert.ok(firstBlocks.some(file => fs.statSync(path.join(temp, firstRef, file)).size > 128 * 1024));
  fetched.length = 0;
  Object.assign(options, {fixedRef: nextRef, sourceBlob: nextBlob});
  const second = await run();
  assert.equal(parseReceipt(second).logical_git_blob, gitBlob(updated));
  assert.equal(parseReceipt(second).source_git_blob, nextBlob);
  assert.equal(blockFetches().length, 1);
  const changed = blockFetches()[0];
  assert.ok(!firstBlocks.includes(changed));
  const cached = path.join(workspace, changed);
  const cachedBytes = fs.readFileSync(cached);
  cachedBytes[0] = cachedBytes[0] === 65 ? 66 : 65;
  fs.writeFileSync(cached, cachedBytes);
  fetched.length = 0;
  damageResponse = changed;
  await assert.rejects(run, /命令未完成或失败/);
  assert.deepEqual(blockFetches(), [changed]);
  assert.deepEqual(fs.readFileSync(cached), cachedBytes);
  assert.ok(!fs.readdirSync(path.dirname(cached)).some(name => name.startsWith('.received-')));
  fetched.length = 0;
  damageResponse = undefined;
  assert.equal(parseReceipt(await run()).logical_git_blob, gitBlob(updated));
  assert.deepEqual(blockFetches(), [changed]);
  fs.unlinkSync(cached);
  const external = path.join(temp, 'outside-workspace.txt');
  fs.writeFileSync(external, 'do not overwrite');
  fs.symlinkSync(external, cached);
  fetched.length = 0;
  await assert.rejects(run, /命令未完成或失败/);
  assert.deepEqual(blockFetches(), []);
  assert.equal(fs.readFileSync(external, 'utf8'), 'do not overwrite');
  const legacyRef = 'c'.repeat(40);
  const legacy = Buffer.from('{"old":"single-file"}\n');
  Object.assign(options, {
    fixedRef: legacyRef,
    sourceBlob: build(legacyRef, legacy, undefined, false),
    workspace: path.join(temp, 'legacy')
  });
  fetched.length = 0;
  const old = await run();
  assert.equal(old.sourceGitBlob, gitBlob(legacy));
  assert.deepEqual(fs.readFileSync(path.join(options.workspace, manifest)), legacy);
  assert.deepEqual(blockFetches(), []);
});
