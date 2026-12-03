import { EventEmitter } from 'node:events';
import DHT from 'hyperdht';
import UDX from 'udx-native';

const LOOPBACK = '127.0.0.1';

export function bootstrapAddress(input) {
  const match = typeof input === 'string' && /^127\.0\.0\.1:([1-9][0-9]{0,4})$/.exec(input);
  if (!match || Number(match[1]) > 65_535) {
    throw new TypeError('bootstrap must be 127.0.0.1:PORT');
  }
  return { host: LOOPBACK, port: Number(match[1]) };
}

// HyperDHT passes its public 'udx' constructor option to dht-rpc. The
// fixture adapter declares only the loopback interface; it does not watch
// host interface changes or emulate any socket, stream, or DHT protocol.
const staticInterfaces = Object.freeze([
  Object.freeze({ name: 'lo', host: LOOPBACK, family: 4, internal: true }),
]);

class StaticWatcher extends EventEmitter {
  interfaces = staticInterfaces;

  destroy() {
    this.removeAllListeners();
  }
}

function guardHost(object, method, position) {
  const call = object[method].bind(object);
  object[method] = (...args) => {
    if (args[position] !== LOOPBACK) throw new Error('fixture transport permits loopback only');
    return call(...args);
  };
}

class LoopbackUDX extends UDX {
  constructor(useStaticInterfaces) {
    super();
    this.useStaticInterfaces = useStaticInterfaces;
  }

  watchNetworkInterfaces() {
    return this.useStaticInterfaces ? new StaticWatcher() : super.watchNetworkInterfaces();
  }

  networkInterfaces() {
    return this.useStaticInterfaces ? staticInterfaces : super.networkInterfaces();
  }

  createSocket(opts) {
    const socket = super.createSocket(opts);
    guardHost(socket, 'bind', 1);
    guardHost(socket, 'send', 2);
    guardHost(socket, 'trySend', 2);
    return socket;
  }

  createStream(id, opts) {
    const stream = super.createStream(id, opts);
    guardHost(stream, 'connect', 3);
    guardHost(stream, 'changeRemote', 3);
    return stream;
  }
}

export function privateDht(bootstrap = null, mode = 'hyperswarm', persistent = false) {
  if (mode !== 'hyperswarm' && mode !== 'loopback-udx') {
    throw new TypeError('transport must be hyperswarm or loopback-udx');
  }
  return new DHT({
    host: LOOPBACK,
    udx: new LoopbackUDX(mode === 'loopback-udx'),
    port: [0, 0],
    ephemeral: bootstrap !== null && !persistent,
    firewalled: false,
    bootstrap: bootstrap === null ? [] : [bootstrap],
  });
}

export function emit(row) {
  process.stdout.write(JSON.stringify(row) + '\n');
}

export function diagnostic(error) {
  process.stderr.write(String(error?.message ?? error) + '\n');
}
