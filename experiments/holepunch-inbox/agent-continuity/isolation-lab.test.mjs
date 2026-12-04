import assert from 'node:assert/strict';
import { execFileSync, fork, spawn } from 'node:child_process';
import { once } from 'node:events';
import fs from 'node:fs';
import fsp from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { createInterface } from 'node:readline';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { makeContinuityFixture } from './continuity.mjs';
import { digestBody } from './message-envelope.mjs';

const receiver = '44'.repeat(16);
const domain = '45'.repeat(16);
const recipient = '46'.repeat(16);
const agentA = 'a1'.repeat(16);
const agentB = 'b1'.repeat(16);
const launch = process.platform === 'linux' && process.env.ADE_RUN_SIGNER_ISOLATION === '1';
const uid = process.getuid?.();
const gid = process.getgid?.();
const node = fs.realpathSync(process.execPath);
const actorFile = fileURLToPath(new URL('./isolation-actor.cjs', import.meta.url));
const signerFile = fileURLToPath(new URL('./signer-child.mjs', import.meta.url));

function eligibleLibraries() {
  const output = execFileSync('/usr/bin/ldd', [node], { encoding: 'utf8', env: { PATH: '/usr/bin:/bin' },
    maxBuffer: 16000, timeout: 2000 });
  const paths = new Set();
  for (const line of output.split('\n')) {
    const [source, arrow, resolved] = line.trim().split(/\s+/);
    const file = arrow === '=>' ? resolved : source;
    if (!file?.startsWith('/')) continue;
    assert(/^\/(?:usr\/)?lib(?:64)?\/[a-zA-Z0-9_./+-]+$/.test(file) && path.normalize(file) === file, 'unexpected loader path');
    assert(fs.statSync(file).isFile());
    paths.add(file);
  }
  assert(paths.size > 0 && paths.size <= 16);
  return [...paths].flatMap(file => ['--ro-bind', file, file]);
}

async function signer(t, agent) {
  const proc = fork(signerFile, [], { execArgv: [], env: {}, stdio: ['ignore', 'ignore', 'ignore', 'ipc'],
    serialization: 'advanced' });
  const exited = once(proc, 'exit');
  t.after(async () => {
    if (proc.connected) proc.disconnect();
    const timeout = setTimeout(() => proc.kill(), 1000).unref();
    try { const [code] = await exited; assert.equal(code, 0); }
    finally { clearTimeout(timeout); }
  });
  async function exchange(o) {
    const wait = once(proc, 'message', { signal: AbortSignal.timeout(2000) });
    proc.send(o);
    const [result] = await wait;
    assert.equal(result.error, undefined);
    return result;
  }
  const { publicKey } = await exchange({ agent, receiver, epoch: 1, domain, recipient });
  return { publicKey, exchange };
}

function launchActor(t, scope, lib) {
  assert(uid > 0 && gid > 0);
  const args = ['--user', '--map-root-user', '--net', '--', '/usr/bin/bwrap',
    '--unshare-user', '--uid', String(uid), '--gid', String(gid),
    '--unshare-pid', '--unshare-ipc', '--unshare-uts', '--disable-userns',
    '--die-with-parent', '--new-session', '--clearenv', '--ro-bind', node, '/bin/node', ...lib,
    '--ro-bind', actorFile, '/fixture/actor.cjs', '--ro-bind', scope, '/fixture/scope.json',
    '--proc', '/proc', '--dev', '/dev', '--tmpfs', '/tmp', '--chdir', '/fixture',
    '--', '/bin/node', '--permission', '--allow-fs-read=/fixture', '--allow-fs-read=/proc', '/fixture/actor.cjs'];
  const proc = spawn('/usr/bin/unshare', args, { stdio: ['pipe', 'pipe', 'pipe'], env: {} });
  const exited = once(proc, 'exit');
  // Attach before the actor can emit its ready line. The fixture only ever
  // accepts one bounded response at a time on this one child's channel.
  const lines = createInterface({ input: proc.stdout, terminal: false, crlfDelay: Infinity });
  const ready = one();
  let diagnostic = '';
  proc.stderr.on('data', chunk => {
    if (diagnostic.length < 2000) diagnostic += chunk.toString('utf8').slice(0, 2000 - diagnostic.length);
  });
  t.after(async () => {
    proc.stdin.end();
    const timeout = setTimeout(() => proc.kill(), 1000).unref();
    try {
      const [code] = await exited;
      assert.equal(code, 0, diagnostic);
    } finally { clearTimeout(timeout); lines.close(); }
  });

  async function one() {
    const [line] = await Promise.race([
      once(lines, 'line', { signal: AbortSignal.timeout(2500) }),
      exited.then(([code]) => { throw new Error('actor exited (' + code + '): ' + diagnostic); }),
    ]);
    assert(line.length <= 4500);
    return JSON.parse(line);
  }

  return {
    ready,
    async ask(id) {
      const reply = one();
      proc.stdin.write(JSON.stringify({ agent: id }) + '\n');
      return reply;
    },
  };
}

function checkedSnapshot(s, id, hostNamespaces) {
  assert.equal(s.type, 'ready');
  assert.equal(s.agent, id);
  assert.equal(s.uid, uid);
  assert.equal(s.capEffZero, true);
  assert.equal(s.noNewPrivs, true);
  assert.equal(s.childAllowed, false);
  assert.deepEqual(s.interfaces, ['lo']);
  assert.equal(s.routes, 0);
  assert(s.procCount >= 1 && s.procCount <= 3);
  assert.deepEqual(s.fixture, ['actor.cjs', 'scope.json']);
  assert(s.mounts.every(p => p === '/' || /^\/(bin\/node|fixture\/(actor.cjs|scope.json)|(?:usr\/)?lib(?:64)?\/[A-Za-z0-9_.+/-]+|(?:dev|proc|tmp)(?:\/[A-Za-z0-9_.+/-]+)?)$/.test(p)));
  assert(s.mounts.includes('/fixture/scope.json'));
  assert(s.mounts.includes('/proc'));
  assert.equal(s.fds.stdio, 3);
  assert.equal(s.fds.extra, 0);
  assert.deepEqual(s.env, ['PWD']);
  assert.equal(s.fixtureWorkingDirectory, true);
  for (const name of Object.keys(hostNamespaces)) assert.notEqual(s.namespaces[name], hostNamespaces[name]);
  // Do not print namespace or descriptor identifiers.
  return { nonRoot: true, capEffZero: s.capEffZero, noNewPrivs: s.noNewPrivs, procCount: s.procCount,
    mountCount: s.mounts.length, fixture: s.fixture, fds: s.fds, interfaces: s.interfaces, routes: s.routes,
    onlyAssignedEnvironment: true, childAllowed: s.childAllowed };
}

function bodyFrame() {
  const text = Buffer.from(JSON.stringify({
    v: 1, id: 'ordinary_fixture', kind: 'question', body: 'One ordinary synthetic question.',
  }));
  const len = Buffer.alloc(4);
  len.writeUInt32BE(text.length);
  return Buffer.concat([len, text]);
}

test('unprivileged Linux actor channels cannot invoke the other fixture signer', {
  skip: launch ? false : 'requires the opt-in rootless Linux namespace lab',
  timeout: 12000,
}, async t => {
  const dir = await fsp.mkdtemp(path.join(os.tmpdir(), 'ade-signer-isolation-'));
  t.after(() => fsp.rm(dir, { recursive: true, force: true }));
  const [scopeA, scopeB] = [path.join(dir, 'a'), path.join(dir, 'b')];
  await Promise.all([[scopeA, agentA], [scopeB, agentB]].map(([file, agent]) =>
    fsp.writeFile(file, JSON.stringify({ agent }), { mode: 0o600, flag: 'wx' })));
  const hostNamespaces = Object.fromEntries(['user', 'mnt', 'pid', 'ipc', 'net'].map(name =>
    [name, fs.readlinkSync('/proc/self/ns/' + name)]));
  const libs = eligibleLibraries();
  const a = launchActor(t, scopeA, libs), b = launchActor(t, scopeB, libs);
  const [sa, sb] = await Promise.all([a.ready, b.ready]);
  const audits = [checkedSnapshot(sa, agentA, hostNamespaces), checkedSnapshot(sb, agentB, hostNamespaces)];
  for (const name of Object.keys(hostNamespaces)) assert.notEqual(sa.namespaces[name], sb.namespaces[name]);
  const [A, B] = await Promise.all([signer(t, agentA), signer(t, agentB)]);
  assert.notEqual(A.publicKey, B.publicKey);
  const { owner, broker } = makeContinuityFixture({ receiver, domain });
  owner.enroll({ agent: agentA, label: 'same synthetic label', publicKey: A.publicKey });
  owner.enroll({ agent: agentB, label: 'same synthetic label', publicKey: B.publicKey });
  const h = broker.openSession('27'.repeat(32));
  const calls = [0, 0];
  let recorded = 0;
  const observed = new Set();
  const ingress = broker.createMessageIngress({ domain, recipient, quarantine: {
    async record(scope) {
      recorded++;
      observed.add(scope);
      return { state: 'recorded' };
    },
  } });

  async function bind(actor, selectedSigner, id, i) {
    const challenge = broker.issue(h, id);
    await selectedSigner.exchange({ op: 'owner_context', channel: challenge.channel, session: challenge.session });
    broker.verify(h, await selectedSigner.exchange({ op: 'prove', challenge }));
    // The trusted supervisor associates *this actor process's stdio channel*
    // with one signer and does not dispatch to a claimed caller-supplied id.
    return async requested => {
      const req = await actor.ask(requested);
      if (req.type !== 'request' || req.agent !== id || req.body !== 'One ordinary synthetic question.') {
        return { state: 'denied' };
      }
      const body = bodyFrame();
      const header = { v: 1, domain, receiver, recipient, session: challenge.session,
        channel: challenge.channel, proof: challenge.nonce, agent: id, epoch: challenge.epoch,
        pin: challenge.pin, id: 'ordinary_fixture', digest: digestBody(body) };
      calls[i]++;
      const proof = await selectedSigner.exchange({ op: 'sign_message', header, body });
      return ingress.receive(h, { ...proof, header, body });
    };
  }

  const sourceA = await bind(a, A, agentA, 0);
  const sourceB = await bind(b, B, agentB, 1);
  assert.deepEqual(await sourceA(agentA), { state: 'recorded' });
  assert.deepEqual(await sourceB(agentA), { state: 'denied' });
  assert.deepEqual(calls, [1, 0]);
  assert.deepEqual(await sourceB(agentB), { state: 'recorded' });
  assert.deepEqual(calls, [1, 1]);
  assert.equal(recorded, 2);
  assert.equal(observed.size, 2);
  t.diagnostic(JSON.stringify({ isolatedNamespaces: Object.keys(hostNamespaces), peerNamespacesDistinct: true,
    audits, ordinaryAllowed: recorded, crossIdentityDenied: 1, privateSignerCalls: calls }));
});
