import { parseArgs } from 'node:util';
import { bootstrapAddress, diagnostic, emit, privateDht } from './transport.mjs';
import { noiseBootstrap } from './noise-transport.mjs';

let close;
let closing;
function stop() {
  closing ??= close?.().catch(error => {
    diagnostic(error);
    process.exitCode = 1;
  });
  return closing;
}

try {
  const { values } = parseArgs({ options: { transport: { type: 'string' } } });
  let address;
  if (values.transport === 'loopback-noise') {
    const fixture = await noiseBootstrap();
    close = fixture.close;
    address = fixture.address;
  } else {
    const dht = privateDht(null, values.transport);
    const persistent = [dht];
    close = async () => { for (const node of persistent.reverse()) await node.destroy(); };
    await dht.fullyBootstrapped();
    const { host, port } = dht.address();
    if (host !== '127.0.0.1') throw new Error('bootstrap did not bind to loopback');
    address = `${host}:${port}`;
    const count = Number(process.env.ADE_PRIVATE_TEST_NODES ?? 1);
    if (![1, 2, 10].includes(count)) throw new Error('invalid fixture size');
    for (let i = 1; i < count; i++) {
      const seed = privateDht(bootstrapAddress(address), values.transport, true);
      persistent.push(seed);
      await seed.fullyBootstrapped();
    }
  }
  process.once('SIGINT', stop);
  process.once('SIGTERM', stop);
  if (!closing) emit({ event: 'ready', bootstrap: address });
} catch (error) {
  diagnostic(error);
  process.exitCode = 1;
  await stop();
}
