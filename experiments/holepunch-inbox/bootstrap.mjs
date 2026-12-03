import { parseArgs } from 'node:util';
import { diagnostic, emit, privateDht } from './transport.mjs';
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
    close = () => dht.destroy();
    await dht.fullyBootstrapped();
    const { host, port } = dht.address();
    if (host !== '127.0.0.1') throw new Error('bootstrap did not bind to loopback');
    address = `${host}:${port}`;
  }
  process.once('SIGINT', stop);
  process.once('SIGTERM', stop);
  if (!closing) emit({ event: 'ready', bootstrap: address });
} catch (error) {
  diagnostic(error);
  process.exitCode = 1;
  await stop();
}
