// Test-only receiver process. The only inputs are synthetic by the harness;
// the authority and agent private keys never enter this process.
import { once } from 'node:events';
import { openDurableOwnerRegistry } from './durable-owner-registry.mjs';

if (!process.connected) process.exit(1);
const take = async () => (await once(process, 'message', { signal: AbortSignal.timeout(2000) }))[0];
const { opts, agent, priorProof } = await take();
const db = openDurableOwnerRegistry(opts);
try {
  const current = await db.refresh(async request => {
    const answer = take();
    process.send({ request });
    return answer;
  });
  if (current.state !== 'available') {
    process.send({ state: current.state, reason: current.reason });
  } else {
    const h = current.broker.openSession('f1'.repeat(32));
    let priorRejected = false;
    try { current.broker.verify(h, priorProof); }
    catch (error) { priorRejected = error?.code === 'no_matching_challenge'; }
    const next = take();
    process.send({ challenge: current.broker.issue(h, agent), priorRejected });
    const proof = await next;
    const claim = current.broker.verify(h, proof);
    process.send({ state: current.state, epoch: claim.epoch, pin: claim.pin });
  }
} finally {
  db.close();
  if (process.connected) process.disconnect();
}
