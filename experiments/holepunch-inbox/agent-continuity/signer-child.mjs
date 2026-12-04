// Test-only non-network signer. A trusted test harness owns the child IPC
// channel; no agent API or environment grants access to this channel.
import { createHash, generateKeyPairSync, sign } from 'node:crypto';
import { challengeBytes } from './continuity.mjs';
import { checkedBody, id32, maxMessageBody, messageBytes } from './message-envelope.mjs';

if (!process.connected) process.exit(1);
process.once('message', ({ agent, receiver, epoch, domain, recipient }) => {
  const { publicKey, privateKey } = generateKeyPairSync('ed25519');
  const publicDer = publicKey.export({ format: 'der', type: 'spki' });
  const pin = createHash('sha256').update(publicDer).digest('hex');
  let context;
  process.send({ publicKey: publicDer.toString('base64url') });
  process.on('message', message => {
    try {
      if (message?.op === 'owner_context' && Object.keys(message).length === 3 &&
          typeof message.channel === 'string' && /^[0-9a-f]{64}$/.test(message.channel) &&
          typeof message.session === 'string' && /^[0-9a-f]{32}$/.test(message.session)) {
        // This is not remotely callable: the fixture's trusted supervisor
        // supplies locally observed session/channel metadata over its pipe.
        context = { channel: message.channel, session: message.session };
        process.send({ ready: true });
        return;
      }
      if (message?.op === 'sign_message' && Object.keys(message).length === 3) {
        const h = message.header;
        const bytes = messageBytes(h);
        if (!id32(domain) || !id32(recipient) || h.domain !== domain || h.recipient !== recipient ||
            h.receiver !== receiver || h.agent !== agent || h.epoch !== epoch || h.pin !== pin ||
            h.session !== context?.session || h.channel !== context?.channel || h.proof !== context?.proof) {
          throw new Error('denied');
        }
        if (!Buffer.isBuffer(message.body) || message.body.length > maxMessageBody + 4) {
          throw new Error('denied');
        }
        checkedBody(message.body, h);
        process.send({ signature: sign(null, bytes, privateKey).toString('base64url') });
        return;
      }
      if (!message || Object.keys(message).length !== 2 || message.op !== 'prove') {
        throw new Error('denied');
      }
      const ch = message.challenge;
      const bytes = challengeBytes(ch);
      if (ch.receiver !== receiver || ch.agent !== agent || ch.epoch !== epoch || ch.pin !== pin ||
          ch.channel !== context?.channel || ch.session !== context?.session) {
        throw new Error('denied');
      }
      context.proof = ch.nonce;
      process.send({ nonce: ch.nonce, signature: sign(null, bytes, privateKey).toString('base64url') });
    } catch {
      process.send({ error: 'signer_denied' });
    }
  });
});
