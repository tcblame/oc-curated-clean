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
  return {entryId,parts:entry.parts.length,sourceGitBlob:entry.source_git_blob,result:output};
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
