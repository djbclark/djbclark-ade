#!/usr/bin/env node
import assert from 'node:assert/strict';
import { mkdtemp, mkdir, rm } from 'node:fs/promises';
import { dirname, resolve } from 'node:path';
import { tmpdir } from 'node:os';
import { fileURLToPath } from 'node:url';
import { spawn } from 'node:child_process';
import { createInterface } from 'node:readline';
import { randomBytes } from 'node:crypto';
import { setTimeout as delay } from 'node:timers/promises';

const project = resolve(process.argv[2] ?? dirname(fileURLToPath(import.meta.url)));
const fixtureRoot = resolve(process.argv[3] ?? tmpdir());
const extraArgs = process.argv.slice(4);
assert(extraArgs.length === 0 || (extraArgs.length === 2 && extraArgs[0] === '--transport' && ['loopback-noise','loopback-udx'].includes(extraArgs[1])), 'expected no switch or --transport loopback-noise|loopback-udx');
const label = extraArgs.length ? 'explicit fixture ' + extraArgs.join(' ') : 'default transport';
const topic = randomBytes(32).toString('hex');
const live = new Set();
let counter = 0;
let directory;
const ms = Number(process.env.ADE_HOLEPUNCH_TEST_MS ?? '10000');
assert(Number.isInteger(ms) && ms >= 500 && ms <= 60_000);

function start(name, file, args = []) {
  const ps = spawn(process.execPath, [resolve(project, file), ...args, ...extraArgs], {cwd: project, stdio: 'pipe'});
  live.add(ps);
  let failure, stderr = '';
  const events = [];
  const read = createInterface({input: ps.stdout});
  ps.stderr.on('data', x => { stderr = (stderr + x.toString()).slice(-4000); });
  ps.stdin.on('error', e => { failure ??= e; });
  ps.on('error', e => { failure ??= e; });
  const exited = new Promise(done => ps.once('close', (code, signal) => {
    failure ??= new Error(name + ': stopped (' + code + '/' + signal + ') ' + stderr);
    live.delete(ps);
    read.close();
    done();
  }));
  read.on('line', l => {
    try {
      const v = JSON.parse(l);
      assert(v && typeof v === 'object' && !Array.isArray(v));
      events.push(v);
    } catch (e) { failure = new Error(name + ': invalid stdout NDJSON: ' + l + ' (' + e.message + ')'); }
  });
  async function receive(pred, label) {
    const until = Date.now() + ms;
    do {
      const i = events.findIndex(pred);
      if (i !== -1) return events.splice(i, 1)[0];
      if (failure) throw failure;
      await delay(15);
    } while (Date.now() < until);
    throw new Error(name + ': timed out waiting for ' + label + ' ' + stderr);
  }
  return {
    exited,
    kill: async () => {
      ps.kill('SIGKILL');
      await exited;
    },
    ready: () => receive(e => e.event === 'ready', 'ready'),
    call: (op, args = {}) => {
      if (failure) throw failure;
      const requestId = String(++counter);
      ps.stdin.write(JSON.stringify({requestId, op, ...args}) + '\n');
      return receive(e => e.requestId === requestId, op);
    }
  };
}
async function call(p, op, args) {
  const r = await p.call(op, args);
  assert.equal(r.ok, true, op + ': ' + JSON.stringify(r));
  return r;
}
async function messages(p, op, id) {
  const r = await call(p, op);
  assert(Array.isArray(r.messages));
  return r.messages.filter(m => m.id === id);
}
async function has(p, op, id, body, status) {
  const until = Date.now() + ms;
  let last;
  do {
    last = await messages(p, op, id);
    assert(last.length <= 1, 'duplicate ' + op + ': ' + id);
    if (last.length === 1) {
      assert.deepEqual(last[0].body, body, 'body mismatch: ' + id);
      if (last[0].status === status) return;
    }
    await delay(50);
  } while (Date.now() < until);
  assert.fail(op + ' ' + id + ' expected ' + status + ', last ' + JSON.stringify(last));
}
const pin = (p, q) => call(p, 'pair', {peerKey:q.keys.peerKey,feedKey:q.keys.feedKey});
const send = (p, id, body) => call(p, 'send', {id,body});
const received = (p, id, body, status) => has(p,'inbox',id,body,status);
const sent = (p, id, body, status) => has(p,'outbox',id,body,status);

async function peer(name, addr, oldKeys) {
  const p = start(name, 'peer.mjs', ['--store', resolve(directory,name),'--bootstrap',addr,'--topic',topic]);
  p.keys = await p.ready();
  for (const key of ['peerKey','feedKey']) {
    assert.match(p.keys[key], /^[0-9a-f]{64}$/);
    if (oldKeys) assert.equal(p.keys[key], oldKeys[key], name + ' changed ' + key + ' across hard restart');
  }
  return p;
}
try {
  console.log('TRANSPORT: ' + label);
  await mkdir(fixtureRoot, {recursive:true});
  directory = await mkdtemp(resolve(fixtureRoot,'ade-holepunch-fixture-'));
  const boot = start('bootstrap','bootstrap.mjs');
  const {bootstrap: addr} = await boot.ready();
  assert.match(addr,/^127\.0\.0\.1:[1-9][0-9]*$/);
  let a = await peer('a',addr);
  let b = await peer('b',addr);
  const aKeys = a.keys, bKeys = b.keys;
  assert.notEqual(aKeys.peerKey,bKeys.peerKey);
  assert.notEqual(aKeys.feedKey,bKeys.feedKey);
  // Seed durable peer IDs; turn B off before any pairing or content is sent.
  await b.kill();
  await pin(a,b);
  const ab='hello from A', back='hello from B';
  await send(a,'a1',ab);
  await sent(a,'a1',ab,'local');
  await send(a,'a1',ab);
  assert.equal((await messages(a,'outbox','a1')).length,1);
  const conflict = await a.call('send',{id:'a1',body:'different'});
  assert.equal(conflict.ok,false,'same id cannot be reused with changed body');
  await sent(a,'a1',ab,'local');
  // Kill/restart sender too, while recipient remains offline: local queue and pin persist.
  await a.kill();
  a = await peer('a',addr,aKeys);
  await sent(a,'a1',ab,'local');
  b = await peer('b',addr,bKeys);
  await pin(b,a);
  await received(b,'a1',ab,'recorded');
  await sent(a,'a1',ab,'recorded');
  // Join same topic as an unpinned peer; its inbox must not inherit either feed.
  const outsider = await peer('stranger',addr);
  await pin(outsider,a);
  await send(a,'a2','paired positive control');
  await received(b,'a2','paired positive control','recorded');
  await sent(a,'a2','paired positive control','recorded');
  assert.deepEqual(await messages(outsider,'inbox','a1'),[]);
  assert.deepEqual(await messages(outsider,'inbox','a2'),[]);
  assert.deepEqual(await messages(a,'inbox','a1'),[]);
  console.log('PASS: ordinary unpaired same-topic peer saw no messages (not a proof of transport link or hostile resistance)');
  await outsider.kill();
  await call(b,'processed',{id:'a1'});
  await received(b,'a1',ab,'processed');
  await sent(a,'a1',ab,'processed');
  await received(b,'a2','paired positive control','recorded'); // Other recorded work cannot auto-complete.
  await a.kill();
  await send(b,'b1',back);
  await sent(b,'b1',back,'local');
  await received(b,'a1',ab,'processed');
  await b.kill();
  b = await peer('b',addr,bKeys);
  await sent(b,'b1',back,'local');
  await received(b,'a1',ab,'processed');
  await received(b,'a2','paired positive control','recorded');
  a = await peer('a',addr,aKeys); // No re-pair.
  await received(a,'b1',back,'recorded');
  await sent(b,'b1',back,'recorded');
  await sent(a,'a1',ab,'processed');
  await call(a,'processed',{id:'b1'});
  await sent(b,'b1',back,'processed');
  await received(a,'b1',back,'processed');
  console.log('PASS: offline queues, both-way replication, duplicate/conflict, recorded vs processed, hard restart and catch-up');
  await boot.kill();
  await send(a,'a3','after bootstrap exit');
  try {
    await received(b,'a3','after bootstrap exit','recorded');
    await sent(a,'a3','after bootstrap exit','recorded');
    console.log('PASS: established session delivered after bootstrap exited; fresh disconnected discovery untested');
  } catch (e) {
    if (!String(e.message).startsWith('inbox a3 expected recorded')) throw e;
    await sent(a,'a3','after bootstrap exit','local');
    assert.deepEqual(await messages(b,'inbox','a3'),[]);
    console.log('LIMIT: established session did not deliver after bootstrap exit; durable local queue preserved, no offline-discovery claim');
  }
  await call(a,'stop');
  await call(b,'stop');
} finally {
  const closing = [...live].map(child => new Promise(done => {
    child.once('close', done);
    child.kill('SIGKILL');
  }));
  await Promise.all(closing);
  if (directory) await rm(directory,{recursive:true,force:true});
}
