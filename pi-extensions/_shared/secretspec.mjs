import { execFile } from "node:child_process";
import { promisify } from "node:util";

const exec = promisify(execFile);
export const BROKER_TIMEOUT_MS = 60_000;

// Coalesce concurrent in-flight broker lookups per (run, secret, reason) within one
// process so parallel requests for the same key do not stampede sudo-secretspec.
// Entries are removed as soon as the broker settles; secret values are never cached.
const inflightByRunner = new WeakMap();

function getInflightMap(run) {
  let map = inflightByRunner.get(run);
  if (!map) {
    map = new Map();
    inflightByRunner.set(run, map);
  }
  return map;
}

// Only fixed labels and bounded integer exit status may leave this boundary.
// Never attach the exec error as cause: it can contain the credential itself.
export function credentialFailure(errorPrefix, label, error, deadline, signal, timeoutMs = BROKER_TIMEOUT_MS) {
  let detail;
  if (signal?.aborted) detail = "request aborted";
  else if (deadline?.aborted) detail = `broker timed out after ${timeoutMs}ms`;
  else if (error?.name === "AbortError" || error?.code === "ABORT_ERR") detail = "request aborted";
  else if (error?.code === "ENOENT") detail = "sudo-secretspec executable missing";
  else if (error?.code === "EACCES") detail = "sudo-secretspec execution denied";
  else if (error?.code === "ETIMEDOUT") detail = `broker timed out after ${timeoutMs}ms`;
  else if (error?.code === "ERR_CHILD_PROCESS_STDIO_MAXBUFFER") detail = "broker output exceeded limit";
  // sudo-secretspec's broker emits this prefix for an audit-policy refusal.
  // Inspect only a bounded diagnostic; do not interpolate any part of it.
  else if (typeof error?.stderr === "string" &&
    /^broker: (?:audit (?:attempt|terminal) failed: )?audit denied:/m.test(error.stderr.slice(0, 8192))) {
    detail = "broker denied credential access";
  } else if (Number.isInteger(error?.code) && error.code >= 1 && error.code <= 255) {
    detail = `broker exited with code ${error.code}`;
  } else if (error?.signal || error?.killed) detail = "broker process terminated";
  else detail = "broker execution failed";
  return new Error(`${errorPrefix} (${label}): ${detail}`);
}

function runBrokerCoalesced(run, secret, reason) {
  const map = getInflightMap(run);
  const key = `${secret}\0${reason}`;
  let pending = map.get(key);
  if (!pending) {
    // Deliberately omit `signal` and `timeout` from execFile options: sending SIGTERM
    // to sudo-secretspec aborts an in-flight broker audit attempt and blocks backups.
    // Caller cancellation and deadlines race the promise below without killing the broker.
    let call;
    try {
      call = Promise.resolve(run("sudo-secretspec", ["get", secret, "--reason", reason],
        { encoding: "utf8", maxBuffer: 8192 }));
    } catch (error) {
      call = Promise.reject(error);
    }
    pending = call.finally(() => {
      if (map.get(key) === pending) map.delete(key);
    });
    // Prevent unhandledRejection if every caller aborts before the broker finishes.
    pending.catch(() => {});
    map.set(key, pending);
  }
  return pending;
}

function raceWithSignal(promise, requestSignal) {
  requestSignal.throwIfAborted();
  return new Promise((resolve, reject) => {
    let settled = false;
    const onAbort = () => {
      if (settled) return;
      settled = true;
      reject(requestSignal.reason ?? new DOMException("The operation was aborted", "AbortError"));
    };
    requestSignal.addEventListener("abort", onAbort, { once: true });
    promise.then(
      (value) => {
        if (settled) return;
        settled = true;
        requestSignal.removeEventListener("abort", onAbort);
        resolve(value);
      },
      (error) => {
        if (settled) return;
        settled = true;
        requestSignal.removeEventListener("abort", onAbort);
        reject(error);
      },
    );
  });
}

export function createSecretspecApiKeyAuth({
  name,
  label,
  secret,
  reason,
  errorPrefix,
  timeoutMs = BROKER_TIMEOUT_MS,
  run = exec,
}) {
  return {
    name,
    // Catalog discovery must not retrieve keys or contact the broker.
    check: async () => ({ type: "api_key", source: secret }),
    async resolve({ signal } = {}) {
      // A deadline we own distinguishes timeout from caller cancellation while never
      // SIGTERMing sudo-secretspec. Resolution is the execution preflight: Pi calls
      // it before transport, never while enumerating this provider or its models.
      const deadline = AbortSignal.timeout(timeoutMs);
      const requestSignal = signal ? AbortSignal.any([signal, deadline]) : deadline;
      let stdout;
      try {
        requestSignal.throwIfAborted();
        const result = await raceWithSignal(runBrokerCoalesced(run, secret, reason), requestSignal);
        requestSignal.throwIfAborted();
        stdout = result?.stdout;
      } catch (error) {
        throw credentialFailure(errorPrefix, label, error, deadline, signal, timeoutMs);
      }
      if (typeof stdout !== "string") {
        throw new Error(`${errorPrefix} (${label}): invalid broker result`);
      }
      const apiKey = stdout.trim();
      if (!apiKey) {
        throw new Error(`${errorPrefix} (${label}): empty broker stdout`);
      }
      return { auth: { apiKey }, source: secret };
    },
  };
}
