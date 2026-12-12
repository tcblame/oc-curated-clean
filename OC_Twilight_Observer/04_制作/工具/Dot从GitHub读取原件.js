// 在代码编排工具中调用此函数；fetchFile返回GitHub工具原回执，runCommand返回{exit_code,output}。
// 不打印索引、分片或任何编码数据；只把最终短回执交回对话。
async function restoreGitMaterial({fetchFile, runCommand, entryId, workspace, sourceBlob, bridgePath = 'OC_Twilight_Observer/04_制作/素材读取桥接'}) {
  const begin = 'OC_GIT_TEXT_BRIDGE_V1_BEGIN\n', end = '\nOC_GIT_TEXT_BRIDGE_V1_END';
  const quote = s => "'" + String(s).replace(/'/g, "'\\''") + "'";
  if (!workspace.startsWith('/') || !/^[a-zA-Z0-9][a-zA-Z0-9_-]{0,79}$/.test(entryId)) throw Error('工作路径或原件ID不符');
  function base64Ascii(s) {
    const alphabet = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/';
    let bits = 0, n = 0, out = '';
    for (const c of s.replace(/\s+/g, '')) {
      if (c === '=') break;
      const v = alphabet.indexOf(c); if (v < 0) throw Error('GitHub编码内容不符');
      bits = (bits << 6) | v; n += 6;
      if (n >= 8) {n -= 8; out += String.fromCharCode((bits >>> n) & 255);}
    }
    return out;
  }
  function unwrap(value, depth = 0) {
    if (depth > 12 || value == null) return null;
    if (typeof value === 'string') {
      const start = value.indexOf(begin), stop = value.indexOf(end, start + begin.length);
      if (start >= 0 && stop >= 0) {
        try {const obj = JSON.parse(value.slice(start + begin.length, stop)); if (obj.schema === 1) return obj;} catch {}
      }
      try {return unwrap(JSON.parse(value), depth + 1);} catch {return null;}
    }
    if (typeof value === 'object') {
      if (value.isError === true) throw Error('GitHub工具返回错误，保留原回执再核对');
      if (value.encoding === 'base64' && typeof value.content === 'string') {
        const result = unwrap(base64Ascii(value.content), depth + 1); if (result) return result;
      }
      for (const item of Object.values(value)) {const result = unwrap(item, depth + 1); if (result) return result;}
    }
    return null;
  }
  const read = async path => {
    const value = unwrap(await fetchFile(path));
    if (!value) throw Error('未收到完整兼容文本：' + path);
    return value;
  };
  const index = await read(bridgePath + '/读取索引.txt');
  const entry = index.entries[entryId];
  if (index.kind !== 'index' || !entry || (sourceBlob && sourceBlob !== entry.source_git_blob)) throw Error('索引与当前原件不符');
  const local = workspace + '/' + bridgePath;
  const runner = workspace + '/OC_Twilight_Observer/04_制作/工具/GitHub原件读取桥接.py';
  async function command(cmd) {
    const result = await runCommand(cmd);
    if (result.exit_code !== 0) throw Error('云电脑命令未完成或失败，停止并保留短回执');
    return result.output;
  }
  async function write(path, text) {
    const py = 'from pathlib import Path;import sys;p=Path(sys.argv[1]);p.parent.mkdir(parents=True,exist_ok=True);p.write_text(sys.argv[2],encoding="ascii")';
    // 每次最多约100KB，低于单个shell参数上限；完整正文不经模型手抄。
    await command('python3 -c ' + quote(py) + ' ' + quote(path) + ' ' + quote(text));
  }
  const wrap = obj => begin + JSON.stringify(obj).replace(/[\u007f-\uffff]/g, c => '\\u' + c.charCodeAt(0).toString(16).padStart(4,'0')) + end + '\n';
  await write(local + '/读取索引.txt', wrap(index));
  // Python源码可能含中文，使用JSON转义串由Python安全解码写入。
  const py = 'from pathlib import Path;import json,sys;p=Path(sys.argv[1]);p.parent.mkdir(parents=True,exist_ok=True);p.write_text(json.loads(sys.argv[2]),encoding="utf-8")';
  const source = JSON.stringify(index.restore_program).replace(/[\u007f-\uffff]/g,c=>'\\u'+c.charCodeAt(0).toString(16).padStart(4,'0'));
  await command('python3 -c ' + quote(py) + ' ' + quote(runner) + ' ' + quote(source));
  let cursor = 0;
  async function worker() {
    while (cursor < entry.parts.length) {
      const number = cursor++, part = entry.parts[number];
      if (part.path.startsWith('/') || part.path.split('/').includes('..')) throw Error('分片路径越界');
      const obj = await read(bridgePath + '/' + part.path);
      if (obj.kind !== 'part' || obj.entry !== entryId || obj.number !== number || obj.data.length !== part.chars) throw Error('分片截断或混版');
      await write(local + '/' + part.path, wrap(obj));
    }
  }
  await Promise.all([worker(), worker(), worker()]);
  const output = await command('python3 ' + quote(runner) + ' restore --repo-root ' + quote(workspace) + ' --bridge-dir ' + quote(local) + ' --id ' + quote(entryId) + ' --expected-git-blob ' + quote(entry.source_git_blob));
  if (entryId === 'production_manifest') {
    const manifest = await restoreManifestParts({fetchFile, command, quote, workspace, entry, base64Ascii});
    if (manifest) return {entryId, parts: entry.parts.length + manifest.parts, sourceGitBlob: entry.source_git_blob, result: manifest.result};
  }
  return {entryId,parts:entry.parts.length,sourceGitBlob:entry.source_git_blob,result:output};
}

// 工作目录中的清单读取模块须来自 fetchFile 绑定的同一生产提交。
async function restoreManifestParts({fetchFile, command, quote, workspace, entry, base64Ascii}) {
  const productionDir = 'OC_Twilight_Observer/04_制作';
  const partPrefix = productionDir + '/清单分块/';
  const digestPattern = /^[0-9a-f]{64}$/;
  const python = [
    'import hashlib, importlib, json, os, pathlib, re, sys, tempfile',
    'action, workspace, source, blob, *args = sys.argv[1:]',
    'root = pathlib.Path(workspace).resolve()',
    'production = root / "OC_Twilight_Observer" / "04_制作"',
    'manifest = production / "漫画生产清单.json"',
    'parts = production / "清单分块"',
    'loader = production / "工具" / "漫画清单存储.py"',
    'def contained(path):',
    '    if path.resolve() != path or not path.is_relative_to(root):',
    '        sys.exit("清单路径越界或含符号链接")',
    '    return path',
    'def git_blob(raw):',
    '    return hashlib.sha1(b"blob " + str(len(raw)).encode() + bytes(1) + raw).hexdigest()',
    'if action == "probe":',
    '    if source != manifest.relative_to(root).as_posix():',
    '        print("legacy")',
    '        sys.exit()',
    '    with contained(manifest).open("rb") as index_file:',
    '        raw = index_file.read(524289)',
    '    if len(raw) > 524288:',
    '        if b"oc-comic-manifest-index-v1" in raw:',
    '            sys.exit("清单索引过大")',
    '        print("legacy")',
    '        sys.exit()',
    '    try:',
    '        obj = json.loads(raw)',
    '    except ValueError:',
    '        if b"oc-comic-manifest-index-v1" in raw:',
    '            sys.exit("清单索引 JSON 损坏")',
    '        obj = None',
    '    if not isinstance(obj, dict) or obj.get("format") != "oc-comic-manifest-index-v1":',
    '        print("legacy")',
    '        sys.exit()',
    'if not contained(loader).is_file():',
    '    if action == "probe":',
    '        print("missing_loader")',
    '        sys.exit()',
    '    sys.exit("缺少固定生产提交的漫画清单存储.py")',
    'sys.path.insert(0, str(loader.parent))',
    'codec = importlib.import_module(loader.stem)',
    'def index_raw():',
    '    raw = contained(manifest).read_bytes()',
    '    if not codec.is_index(raw) or git_blob(raw) != blob:',
    '        sys.exit("清单索引与固定提交不符")',
    '    return raw',
    'def part_path(digest):',
    '    if not re.fullmatch("[0-9a-f]{64}", digest):',
    '        sys.exit("分块路径无效")',
    '    return contained(parts / (digest + ".txt"))',
    'def verify_part(target, cached):',
    '    if cached.stat().st_size > 524288:',
    '        raise ValueError("清单分块过大")',
    '    codec.decode_part(target.relative_to(root).as_posix(), cached.read_bytes())',
    'if action == "probe":',
    '    print(len(codec.part_names(index_raw())))',
    'elif action == "missing":',
    '    start = int(args[0])',
    '    names = sorted(codec.part_names(index_raw()))[start:start + 12]',
    '    missing = []',
    '    for name in names:',
    '        digest = pathlib.PurePosixPath(name).stem',
    '        target = part_path(digest)',
    '        if name != target.relative_to(root).as_posix():',
    '            sys.exit("分块路径与清单不符")',
    '        try:',
    '            verify_part(target, target)',
    '        except (OSError, ValueError):',
    '            missing.append(digest)',
    '    print(json.dumps(missing))',
    'elif action == "start":',
    '    contained(parts).mkdir(parents=True, exist_ok=True)',
    '    with tempfile.NamedTemporaryFile(dir=parts, prefix=".received-", delete=False) as received:',
    '        received.write(args[0].encode("ascii"))',
    '        print(pathlib.Path(received.name).name)',
    'elif action in ("append", "install", "discard"):',
    '    if not re.fullmatch(r"\\.received-[a-z0-9_]{8}", args[0]):',
    '        sys.exit("分块临时文件名无效")',
    '    received = contained(parts / args[0])',
    '    if action == "append":',
    '        with received.open("ab") as stream:',
    '            stream.write(args[1].encode("ascii"))',
    '    elif action == "install":',
    '        target = part_path(args[1])',
    '        verify_part(target, received)',
    '        os.replace(received, target)',
    '    else:',
    '        received.unlink(missing_ok=True)',
    'elif action == "finish":',
    '    before = index_raw()',
    '    logical = codec.read_bytes(manifest)',
    '    if index_raw() != before:',
    '        sys.exit("清单索引在恢复期间发生变化")',
    '    print(json.dumps({"path":str(manifest),"bytes":len(logical),"sha256":hashlib.sha256(logical).hexdigest(),',
    '                      "logical_git_blob":git_blob(logical),"source_git_blob":blob,"chunked":True}, ensure_ascii=False))',
    '    print(manifest)',
  ].join('\n');
  const invoke = (action, ...args) => command(
    ['python3', '-B', '-c', python, action, workspace, entry.source_path, entry.source_git_blob, ...args].map(quote).join(' ')
  );
  const probe = (await invoke('probe')).trim();
  if (probe === 'legacy') return null;
  if (probe === 'missing_loader') throw Error('工作目录缺少与固定生产提交一致的漫画清单存储.py');
  const count = Number(probe);
  if (!/^\d+$/.test(probe) || count < 1 || count > 4096) throw Error('清单索引分块数量不符');
  function decodeReply(value, depth = 0) {
    if (depth > 12 || value == null) return null;
    if (typeof value === 'string') {
      const data = value.trim();
      if (data.length <= 524288 && /^[A-Za-z0-9+/]+={0,2}$/.test(data)) return data;
      try {value = JSON.parse(value);} catch {return null;}
    }
    if (typeof value !== 'object' || value == null) return null;
    if (value.isError === true) throw Error('GitHub工具返回错误，保留原回执再核对');
    if (value.encoding === 'base64' && typeof value.content === 'string') {
      return decodeReply(base64Ascii(value.content), depth + 1);
    }
    for (const item of Array.isArray(value) ? value : [value.content, value.text, value.structuredContent]) {
      const data = decodeReply(item, depth + 1);
      if (data) return data;
    }
    return null;
  }
  async function restorePart(digest) {
    if (!digestPattern.test(digest)) throw Error('清单分块摘要不符');
    const encoded = decodeReply(await fetchFile(partPrefix + digest + '.txt'));
    if (!encoded) throw Error('清单分块缺失或截断：' + digest);
    // Bash 的 -c 命令本身也是单个参数，留出脚本、路径和引号的空间。
    const size = 96 * 1024;
    const temporary = (await invoke('start', encoded.slice(0, size))).trim();
    if (!/^\.received-[a-z0-9_]{8}$/.test(temporary)) throw Error('清单分块临时文件回执无效');
    try {
      for (let offset = size; offset < encoded.length; offset += size) {
        await invoke('append', temporary, encoded.slice(offset, offset + size));
      }
      await invoke('install', temporary, digest);
    } finally {
      await invoke('discard', temporary);
    }
  }
  for (let offset = 0; offset < count; offset += 12) {
    const missing = JSON.parse((await invoke('missing', offset)).trim());
    for (let start = 0; start < missing.length; start += 3) {
      const results = await Promise.allSettled(missing.slice(start, start + 3).map(restorePart));
      const failure = results.find(result => result.status === 'rejected');
      if (failure) throw failure.reason;
    }
  }
  return {parts: count, result: await invoke('finish')};
}

// 标准代码编排环境的一次调用入口：工具名取自真实工具表，不经聊天中转素材正文。
async function restoreMaterialWithAvailableTools({fixedRef, entryId, sourceBlob, workspace = '/mnt/data/comic_git_materials'}) {
  if (typeof fixedRef !== 'string' || !/^[0-9a-f]{40}$/.test(fixedRef)) throw Error('先取得本轮真实GitHub分支头，固定40位提交');
  if (typeof entryId !== 'string' || !/^[a-zA-Z0-9][a-zA-Z0-9_-]{0,79}$/.test(entryId)) throw Error('原件ID不符');
  if (typeof sourceBlob !== 'string' || !/^[0-9a-f]{40}$/.test(sourceBlob)) throw Error('需要当前固定提交中原件的40位Git blob');
  const github = ALL_TOOLS.filter(t => /github.*fetch$/.test(t.name) && typeof tools[t.name] === 'function');
  const shell = ALL_TOOLS.filter(t => /(^|__)exec_command$/.test(t.name) && typeof tools[t.name] === 'function');
  if (github.length !== 1 || shell.length !== 1) throw Error('请依据当前工具签名封装fetchFile/runCommand，再调用restoreGitMaterial；不要打印编码正文');
  const fetchFile = path => tools[github[0].name]({url:'https://github.com/tcblame/oc-curated/blob/' + fixedRef + '/' + path.split('/').map(encodeURIComponent).join('/')});
  const runCommand = cmd => tools[shell[0].name]({cmd,yield_time_ms:30000,max_output_tokens:600});
  return restoreGitMaterial({fetchFile,runCommand,entryId,workspace,sourceBlob});
}

async function restoreP07WithAvailableTools({fixedRef, workspace}) {
  return restoreMaterialWithAvailableTools({fixedRef,workspace,entryId:'p07_v018',sourceBlob:'ad882ed926e9c9014f82691310c65251277e72f8'});
}

// 材料分支与生产分支分别固定。执行包内程序前用生产分支的源码 blob 核对入口。
async function restoreP02HistoryWithAvailableTools({
  productionRef, materialRef, packageBlob, loaderBlob, workspace = '/mnt/data/p02_prompt_history'
}) {
  for (const value of [productionRef, materialRef, packageBlob, loaderBlob]) {
    if (typeof value !== 'string' || !/^[0-9a-f]{40}$/.test(value)) throw Error('需要完整的生产与材料提交及两个 Git blob');
  }
  const base = workspace + '/' + productionRef;
  await restoreMaterialWithAvailableTools({
    fixedRef: materialRef, entryId: 'p02_prompt_history', sourceBlob: packageBlob, workspace: base
  });
  const shells = ALL_TOOLS.filter(t => /(^|__)exec_command$/.test(t.name) && typeof tools[t.name] === 'function');
  const quoteArg = s => "'" + String(s).replace(/'/g, "'\\''") + "'";
  const py = [
    'import hashlib,json,pathlib,subprocess,sys,tempfile,zipfile',
    'base, revision, loader = sys.argv[1:]',
    'package = pathlib.Path(base) / "P02只读历史.pyz"',
    'with zipfile.ZipFile(package) as z:',
    '    entries = [i for i in z.infolist() if i.filename == "__main__.py"]',
    '    if len(entries) != 1 or entries[0].file_size > 1024*1024: sys.exit("运行入口无效")',
    '    source = z.read(entries[0])',
    'oid = hashlib.sha1(b"blob " + str(len(source)).encode() + bytes(1) + source).hexdigest()',
    'if oid != loader: sys.exit("运行入口与生产提交不符")',
    'dest = tempfile.mkdtemp(prefix="checkout-",dir=base)',
    'subprocess.run([sys.executable,str(package),"restore","--expected-tip",revision,"--dest",dest],check=True)',
    'print(json.dumps({"repo_root":dest,"production_ref":revision}))'
  ].join('\n');
  const cmd = ['python3', '-c', py, base, productionRef, loaderBlob].map(quoteArg).join(' ');
  let restored = await tools[shells[0].name]({cmd, yield_time_ms: 30000, max_output_tokens: 600});
  let output = restored.output || '';
  const poller = ALL_TOOLS.find(t => /(^|__)write_stdin$/.test(t.name) && typeof tools[t.name] === 'function');
  while (restored.exit_code == null && restored.session_id && poller) {
    restored = await tools[poller.name]({session_id: restored.session_id, chars: '', yield_time_ms: 30000, max_output_tokens: 600});
    output += restored.output || '';
  }
  if (restored.exit_code !== 0) throw Error('P02 只读历史还原失败：' + output.slice(-800));
  const result = JSON.parse(output.trim().split('\n').pop());
  if (result.production_ref !== productionRef || !result.repo_root.startsWith(base + '/checkout-')) throw Error('还原结果不符');
  return result;
}
