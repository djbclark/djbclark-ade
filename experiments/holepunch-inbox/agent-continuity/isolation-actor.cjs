// Synthetic isolated actor. It has only its own scope file and the
// supervisor's explicit stdin/stdout record channel; no signer IPC handle.
'use strict';
const fs = require('node:fs');
const readline = require('node:readline');
const scope = JSON.parse(fs.readFileSync('/fixture/scope.json', 'utf8'));
const namespaces = Object.fromEntries(['user', 'mnt', 'pid', 'ipc', 'net'].map(key =>
  [key, fs.readlinkSync('/proc/self/ns/' + key)]));
const interfaces = fs.readFileSync('/proc/net/dev', 'utf8').trim().split('\n').slice(2).filter(Boolean)
  .map(line => line.split(':')[0].trim());
const routes = fs.readFileSync('/proc/net/route', 'utf8').trim().split('\n').slice(1).filter(Boolean).length;
const status = fs.readFileSync('/proc/self/status', 'utf8');

function ownDescriptors() {
  const counts = { stdio: 0, internals: 0, extra: 0 };
  for (const name of fs.readdirSync('/proc/self/fd')) {
    let target;
    try { target = fs.readlinkSync('/proc/self/fd/' + name); }
    catch (error) { if (error?.code === 'ENOENT') continue; throw error; }
    if (+name < 3 && /^(pipe|socket):\[\d+\]$/.test(target)) counts.stdio++;
    else if (/^(anon_inode:\[[a-z_]+\]|pipe:\[\d+\]|\/dev\/null)$/.test(target)) counts.internals++;
    else counts.extra++;
  }
  return counts;
}

function emit(row) { process.stdout.write(JSON.stringify(row) + '\n'); }
emit({
  type: 'ready',
  agent: scope.agent,
  namespaces,
  uid: process.getuid(),
  capEffZero: /^CapEff:\s*0+$/m.test(status),
  noNewPrivs: /^NoNewPrivs:\s*1$/m.test(status),
  childAllowed: process.permission.has('child'),
  mounts: fs.readFileSync('/proc/self/mountinfo', 'utf8').trim().split('\n')
    .map(line => line.split(' ')[4]),
  fixture: fs.readdirSync('/fixture'),
  procCount: fs.readdirSync('/proc').filter(name => /^\d+$/.test(name)).length,
  fds: ownDescriptors(),
  interfaces,
  routes,
  env: Object.keys(process.env).sort(),
  fixtureWorkingDirectory: process.cwd() === '/fixture' && process.env.PWD === '/fixture',
});

const input = readline.createInterface({ input: process.stdin, terminal: false, crlfDelay: Infinity });
forAwaitRequests().catch(() => { process.exitCode = 1; });
async function forAwaitRequests() {
  for await (const line of input) {
    if (line.length > 120) throw new Error('bad fixture command');
    const o = JSON.parse(line);
    if (!o || Object.keys(o).length !== 1 || !/^[0-9a-f]{32}$/.test(o.agent)) {
      throw new Error('bad fixture command');
    }
    emit({ type: 'request', agent: o.agent, body: 'One ordinary synthetic question.' });
  }
}
