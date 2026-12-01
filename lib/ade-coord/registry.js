import {
  closeSync,
  constants,
  existsSync,
  fsyncSync,
  lstatSync,
  mkdirSync,
  openSync,
  readFileSync,
  renameSync,
  statSync,
  unlinkSync,
  writeSync,
} from "node:fs";
import { randomUUID } from "node:crypto";
import { isAbsolute, join, resolve } from "node:path";
import { isDeepStrictEqual } from "node:util";
import { Artifacts, CoordError, SharedOperations, safeToken } from "./index.js";

const REGISTRY_FILENAME = "enrolled_registry.json";
const LOCK_FILENAME = "registry.lock";
const LOCK_STALE_MS = 30_000;
const LOCK_TIMEOUT_MS = 5_000;
const SLEEP_ARR = new Int32Array(new SharedArrayBuffer(4));

const isPlainObject = v => Boolean(v && typeof v === "object" && !Array.isArray(v));

function syncSleepMs(ms) {
  Atomics.wait(SLEEP_ARR, 0, 0, ms);
}

function isPidAlive(pid) {
  if (!Number.isInteger(pid) || pid <= 0) return false;
  try {
    process.kill(pid, 0);
    return true;
  } catch (err) {
    return err?.code !== "ESRCH";
  }
}

export function verifyPrivateStateDir(stateDir) {
  if (typeof stateDir !== "string" || !isAbsolute(stateDir)) {
    throw new CoordError("INVALID_ENROLLMENT_OR_GENERATION", "Absolute state_dir required");
  }
  const dir = resolve(stateDir);
  mkdirSync(dir, { recursive: true, mode: 0o700 });
  const st = lstatSync(dir);
  const uid = process.getuid?.();
  if (st.isSymbolicLink() || !st.isDirectory() || (uid !== undefined && st.uid !== uid)) {
    throw new CoordError("INVALID_ENROLLMENT_OR_GENERATION", "Untrusted state directory");
  }
  return dir;
}

export function withRegistryLock(stateDir, fn) {
  const dir = verifyPrivateStateDir(stateDir);
  const lockPath = join(dir, LOCK_FILENAME);
  const deadline = Date.now() + LOCK_TIMEOUT_MS;
  while (true) {
    try {
      const fd = openSync(lockPath, constants.O_CREAT | constants.O_EXCL | constants.O_WRONLY | constants.O_NOFOLLOW, 0o600);
      try {
        writeSync(fd, JSON.stringify({ pid: process.pid, ts: Date.now() }));
      } finally {
        closeSync(fd);
      }
      break;
    } catch (err) {
      if (err?.code !== "EEXIST") throw err;
      try {
        const lst = lstatSync(lockPath);
        if (lst.isSymbolicLink()) throw new CoordError("INVALID_ENROLLMENT_OR_GENERATION", "Symlink at registry.lock refused");
        const ageMs = Date.now() - lst.mtimeMs;
        let dead = false;
        if (ageMs > LOCK_STALE_MS) {
          try {
            const meta = JSON.parse(readFileSync(lockPath, "utf8"));
            if (!isPidAlive(meta?.pid)) dead = true;
          } catch {
            dead = true;
          }
        }
        if (dead) {
          try { unlinkSync(lockPath); continue; } catch {}
        }
      } catch (inner) {
        if (inner instanceof CoordError) throw inner;
      }
      if (Date.now() >= deadline) {
        throw new CoordError("UNKNOWN", "Timed out acquiring enrolled registry lock");
      }
      syncSleepMs(15);
    }
  }
  try {
    return fn(dir);
  } finally {
    try { unlinkSync(lockPath); } catch {}
  }
}

export function validateRegistryShape(reg, expectedGeneration) {
  if (!isPlainObject(reg) || reg.version !== 1 || reg.generation !== expectedGeneration) {
    throw new CoordError("INVALID_ENROLLMENT_OR_GENERATION", "Enrolled registry version or generation mismatch");
  }
  for (const key of ["roles", "aliases", "assignments", "claims"]) {
    if (!isPlainObject(reg[key])) {
      throw new CoordError("INVALID_ENROLLMENT_OR_GENERATION", "Malformed enrolled registry sections");
    }
  }
  for (const [roleId, roleMeta] of Object.entries(reg.roles)) {
    safeToken(roleId);
    if (!isPlainObject(roleMeta)) throw new CoordError("INVALID_ENROLLMENT_OR_GENERATION", "Malformed dynamic role metadata");
  }
  for (const [agentId, roleId] of Object.entries(reg.aliases)) {
    safeToken(agentId);
    safeToken(roleId);
  }
  for (const [workerId, assignMeta] of Object.entries(reg.assignments)) {
    safeToken(workerId);
    if (!isPlainObject(assignMeta) || typeof assignMeta.recipient_role !== "string" || typeof assignMeta.message_id !== "string") {
      throw new CoordError("INVALID_ENROLLMENT_OR_GENERATION", "Malformed dynamic assignment entry");
    }
    safeToken(assignMeta.recipient_role);
    safeToken(assignMeta.message_id);
  }
  for (const [claimId, claimMeta] of Object.entries(reg.claims)) {
    safeToken(claimId);
    if (!isPlainObject(claimMeta) || typeof claimMeta.role_id !== "string" || !Array.isArray(claimMeta.resources) ||
        !claimMeta.resources.every(p => typeof p === "string" && isAbsolute(p) && !p.includes("\0"))) {
      throw new CoordError("INVALID_ENROLLMENT_OR_GENERATION", "Malformed dynamic claim binding entry");
    }
    safeToken(claimMeta.role_id);
  }
  return reg;
}

export function readEnrolledRegistry(stateDir, expectedGeneration) {
  const dir = verifyPrivateStateDir(stateDir);
  const regPath = join(dir, REGISTRY_FILENAME);
  let lst;
  try {
    lst = lstatSync(regPath);
  } catch (err) {
    if (err?.code === "ENOENT") return null;
    throw new CoordError("INVALID_ENROLLMENT_OR_GENERATION", "Enrolled registry unreadable");
  }
  const uid = process.getuid?.();
  if (lst.isSymbolicLink() || !lst.isFile() || (uid !== undefined && lst.uid !== 0 && lst.uid !== uid)) {
    throw new CoordError("INVALID_ENROLLMENT_OR_GENERATION", "Untrusted enrolled registry file");
  }
  let parsed;
  try {
    const fd = openSync(regPath, constants.O_RDONLY | constants.O_NOFOLLOW);
    try {
      const fst = statSync(regPath);
      if (!fst.isFile()) throw new Error();
      parsed = JSON.parse(readFileSync(fd, "utf8"));
    } finally {
      closeSync(fd);
    }
  } catch {
    throw new CoordError("INVALID_ENROLLMENT_OR_GENERATION", "Corrupt or unreadable enrolled registry JSON");
  }
  return validateRegistryShape(parsed, expectedGeneration);
}

export function mergeConfigWithRegistry(staticCfg, reg) {
  if (!reg) return staticCfg;
  validateRegistryShape(reg, staticCfg.generation);
  const roles = { ...staticCfg.roles };
  for (const [roleId, dynRole] of Object.entries(reg.roles)) {
    roles[roleId] = isPlainObject(roles[roleId]) ? { ...roles[roleId], ...dynRole } : { ...dynRole };
  }
  const aliases = { ...staticCfg.aliases };
  for (const [agentId, roleId] of Object.entries(reg.aliases)) {
    if (Object.hasOwn(staticCfg.aliases, agentId) && staticCfg.aliases[agentId] !== roleId) {
      throw new CoordError("INVALID_ENROLLMENT_OR_GENERATION", "Dynamic alias conflicts with static enrollment config");
    }
    aliases[agentId] = roleId;
  }
  const assignments = { ...staticCfg.assignments };
  for (const [workerId, assignMeta] of Object.entries(reg.assignments)) {
    if (Object.hasOwn(staticCfg.assignments, workerId)) {
      const stA = staticCfg.assignments[workerId];
      if (stA.recipient_role !== assignMeta.recipient_role || (stA.message_id && stA.message_id !== assignMeta.message_id)) {
        throw new CoordError("INVALID_ENROLLMENT_OR_GENERATION", "Dynamic assignment conflicts with static enrollment config");
      }
    }
    assignments[workerId] = { ...assignMeta };
  }
  const claims = { ...staticCfg.claims };
  for (const [claimId, claimMeta] of Object.entries(reg.claims)) {
    if (Object.hasOwn(staticCfg.claims, claimId) && staticCfg.claims[claimId].role_id !== claimMeta.role_id) {
      throw new CoordError("INVALID_ENROLLMENT_OR_GENERATION", "Dynamic claim conflicts with static enrollment config");
    }
    if (!Object.hasOwn(roles, claimMeta.role_id)) {
      throw new CoordError("INVALID_ENROLLMENT_OR_GENERATION", "Dynamic claim references unknown role");
    }
    claims[claimId] = { ...claimMeta };
  }
  return {
    ...staticCfg,
    roles,
    aliases,
    assignments,
    claims,
    aliases_dynamic: Boolean(staticCfg.aliases_dynamic),
    roles_dynamic: Boolean(staticCfg.roles_dynamic),
  };
}

function writeAtomicRegistryUnlocked(dir, reg) {
  const regPath = join(dir, REGISTRY_FILENAME);
  const tmpPath = join(dir, `.${REGISTRY_FILENAME}.${process.pid}.${randomUUID()}.tmp`);
  const payload = JSON.stringify(reg, null, 2) + "\n";
  const fd = openSync(tmpPath, constants.O_CREAT | constants.O_EXCL | constants.O_WRONLY | constants.O_NOFOLLOW, 0o600);
  try {
    writeSync(fd, payload);
    fsyncSync(fd);
  } catch (err) {
    closeSync(fd);
    try { unlinkSync(tmpPath); } catch {}
    throw err;
  }
  closeSync(fd);
  renameSync(tmpPath, regPath);
}

export function writeEnrolledRegistry(stateDir, reg) {
  validateRegistryShape(reg, reg?.generation);
  return withRegistryLock(stateDir, dir => {
    writeAtomicRegistryUnlocked(dir, reg);
    return reg;
  });
}

export function patchEnrolledRegistry(stateDir, generation, mutator) {
  return withRegistryLock(stateDir, dir => {
    let cur = readEnrolledRegistry(dir, generation);
    if (!cur) {
      cur = { version: 1, generation, updated_at: new Date().toISOString(), roles: {}, aliases: {}, assignments: {}, claims: {} };
    }
    mutator(cur);
    cur.version = 1;
    cur.generation = generation;
    cur.updated_at = new Date().toISOString();
    validateRegistryShape(cur, generation);
    writeAtomicRegistryUnlocked(dir, cur);
    return cur;
  });
}

export async function syncEnrolledRegistry(core, stateDir) {
  const proj = await core.exportRegistryProjection();
  const next = { version: 1, updated_at: new Date().toISOString(), ...proj };
  return writeEnrolledRegistry(stateDir, next);
}

export function rolePolicyFromRecord(record) {
  return {
    controller: Boolean(record.controller),
    wake: Boolean(record.wake),
    controlled_pilot: Boolean(record.controlled_pilot),
    resource_free: Boolean(record.resource_free),
    owner: record.owner,
    state: record.state,
    ownership_epoch: record.ownership_epoch,
    bindings: record.bindings ?? [],
    successors: record.successors ?? [],
  };
}

export function syncRegistryAfterCommand(stateDir, generation, command, res) {
  if (!stateDir || !res) return;
  if (command === "role enroll") {
    patchEnrolledRegistry(stateDir, generation, reg => {
      const roleRec = res.role?.record;
      if (roleRec?.role_id) reg.roles[roleRec.role_id] = rolePolicyFromRecord(roleRec);
      const aliasRec = res.alias?.record;
      if (aliasRec?.agent_id) {
        if (aliasRec.revoked) delete reg.aliases[aliasRec.agent_id];
        else reg.aliases[aliasRec.agent_id] = aliasRec.role_id;
      }
    });
  } else if (["role create", "role transition", "role transfer", "role update-policy"].includes(command)) {
    const rec = res.record;
    if (!rec?.role_id) return;
    patchEnrolledRegistry(stateDir, generation, reg => {
      reg.roles[rec.role_id] = rolePolicyFromRecord(rec);
    });
  } else if (command === "alias bind") {
    const rec = res.record;
    if (!rec?.agent_id) return;
    patchEnrolledRegistry(stateDir, generation, reg => {
      if (rec.revoked) delete reg.aliases[rec.agent_id];
      else reg.aliases[rec.agent_id] = rec.role_id;
    });
  } else if (command === "role assign-worker" || command === "assignment bind") {
    const rec = res.record;
    if (!rec?.sender) return;
    patchEnrolledRegistry(stateDir, generation, reg => {
      if (rec.revoked) delete reg.assignments[rec.sender];
      else reg.assignments[rec.sender] = {
        recipient_role: rec.recipient_role,
        message_id: rec.message_id,
        assignment_revision: res.revision,
        ownership_epoch: rec.ownership_epoch,
      };
    });
  } else if (command === "role bind-resources" || command === "claim bind") {
    const roleRec = res.role?.record;
    const claimRec = res.claim?.record ?? (res.record?.claim_id ? res.record : null);
    patchEnrolledRegistry(stateDir, generation, reg => {
      if (roleRec?.role_id) reg.roles[roleRec.role_id] = rolePolicyFromRecord(roleRec);
      if (claimRec?.claim_id) {
        if (claimRec.revoked) delete reg.claims[claimRec.claim_id];
        else reg.claims[claimRec.claim_id] = { role_id: claimRec.role_id, resources: claimRec.resources };
      }
    });
  }
}

export async function executeOnlineCommand({ core, delivery, artifacts, localState, stateDir }, command, input) {
  let result;
  switch (command) {
    case "role get": result = await core.getRole(input.role_id); break;
    case "role create": result = await core.createRole(input.record); break;
    case "role transition": result = await core.transitionRole(input.snapshot, input); break;
    case "role transfer": result = await core.transferRole(input.snapshot, input); break;
    case "role enroll": result = await core.enrollRole(input); break;
    case "role update-policy": {
      const { snapshot, generation: _gen, ...patch } = input;
      result = await core.updateRolePolicy(snapshot, patch);
      break;
    }
    case "role assign-worker":
    case "assignment bind":
      result = await core.bindAssignment(input.snapshot, input);
      break;
    case "assignment get":
      result = await core.getAssignment(input.role_id, input.worker_id, { includeRevoked: Boolean(input.include_revoked) });
      break;
    case "alias get":
      result = await core.getAlias(input.agent_id, { includeRevoked: Boolean(input.include_revoked) });
      break;
    case "alias bind":
      result = await core.bindAlias(input.snapshot, {
        agent_id: input.agent_id,
        revoked: Boolean(input.revoked),
        expectedAliasRevision: input.expected_alias_revision,
      });
      break;
    case "role bind-resources":
    case "claim bind":
      result = await core.bindClaim(input.snapshot, input);
      break;
    case "claim get":
      result = await core.getClaimBinding(input.claim_id, { includeRevoked: Boolean(input.include_revoked) });
      break;
    case "report publish": {
      const arts = (input.artifacts ?? []).map(a => {
        if (typeof a.base64 !== "string" || !/^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?$/.test(a.base64)) {
          throw new CoordError("INVALID", "Invalid base64 artifact");
        }
        return { bytes: new Uint8Array(Buffer.from(a.base64, "base64")), media_type: a.media_type };
      });
      const pending = localState.enqueue(input.report, arts);
      result = await delivery.flush(pending);
      break;
    }
    case "report flush": {
      const row = localState.reportStatus(input.role_id, input.message_id);
      if (!row) throw new CoordError("INVALID", "Persisted report intent required");
      result = await delivery.flush(row);
      break;
    }
    case "report status": result = await core.reportStatus(input.role_id, input.message_id); break;
    case "inbox list":
      await delivery.authority(input.snapshot, input.authority);
      result = await core.listInbox(input.snapshot.record.role_id);
      break;
    case "inbox read":
      await delivery.authority(input.snapshot, input.authority);
      result = await core.reportStatus(input.snapshot.record.role_id, input.message_id);
      break;
    case "inbox intake": result = await delivery.intake(input.snapshot, input); break;
    case "inbox dispose": result = await delivery.dispose(input.snapshot, input); break;
    case "inbox pull": {
      await delivery.authority(input.snapshot, input.authority);
      const roleId = input.snapshot.record.role_id;
      const items = await core.listInbox(roleId);
      const limited = Number.isInteger(input.limit) && input.limit > 0 ? items.slice(0, input.limit) : items;
      if (!input.dry_run) {
        for (const item of limited) {
          await delivery.intake(input.snapshot, { message_id: item.record.report.message_id, authority: input.authority });
        }
      }
      result = { role_id: roleId, count: limited.length, messages: limited };
      break;
    }
    case "inbox ack": {
      await delivery.authority(input.snapshot, input.authority);
      const disposition = typeof input.disposition === "string" && input.disposition ? input.disposition : "processed";
      await delivery.intake(input.snapshot, { message_id: input.message_id, authority: input.authority });
      const receipt = await delivery.dispose(input.snapshot, {
        message_id: input.message_id,
        authority: input.authority,
        disposition,
      });
      result = {
        status: "processed",
        role_id: input.snapshot.record.role_id,
        message_id: input.message_id,
        disposition: receipt.record.disposition,
        revision: receipt.revision,
      };
      break;
    }
    case "outbox reconcile": result = await delivery.reconcile(); break;
    case "artifact upload": {
      if (typeof input.base64 !== "string" || !/^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?$/.test(input.base64)) {
        throw new CoordError("INVALID", "Invalid base64 artifact");
      }
      result = await artifacts.upload(new Uint8Array(Buffer.from(input.base64, "base64")), input.media_type);
      break;
    }
    case "artifact read": result = { base64: Buffer.from(await artifacts.readArtifact(input.artifact)).toString("base64") }; break;
    case "shared-operation intent": result = await new SharedOperations(core).intent(input.snapshot, input.id, input.intent); break;
    case "shared-operation inspect": result = await new SharedOperations(core).inspect(input.role_id, input.id); break;
    case "shared-operation list": result = await new SharedOperations(core).list(input.role_id); break;
    case "shared-operation reconcile": result = await new SharedOperations(core).reconcile(input.snapshot, input.id, input); break;
    case "doctor check": result = await core.doctor(); break;
    default: throw new CoordError("INVALID", "Unsupported command");
  }
  syncRegistryAfterCommand(stateDir, core.generation, command, result);
  return result;
}

export function assignmentMatches(report, assignment, expectedRole) {
  if (!assignment || assignment.recipient_role !== expectedRole) return false;
  const pa = report?.producer_assignment;
  if (!isPlainObject(pa)) return false;
  if (isDeepStrictEqual(pa, assignment)) return true;
  if (pa.recipient_role !== expectedRole || pa.message_id !== report?.message_id) return false;
  if (assignment.message_id && pa.message_id !== assignment.message_id) return false;
  const dynamicKeys = new Set(["recipient_role", "message_id", "assignment_revision", "ownership_epoch"]);
  for (const key of Object.keys(pa)) {
    if (!dynamicKeys.has(key) && !Object.hasOwn(assignment, key)) return false;
    if (Object.hasOwn(assignment, key) && !isDeepStrictEqual(pa[key], assignment[key])) return false;
  }
  return true;
}

export async function flushPendingAssignments(core, stateDir, identity) {
  const dir = verifyPrivateStateDir(stateDir);
  const pendingPath = join(dir, "pending_assignments.json");
  let lst;
  try {
    lst = lstatSync(pendingPath);
  } catch (err) {
    if (err?.code === "ENOENT") return 0;
    return 0;
  }
  const uid = process.getuid?.();
  if (lst.isSymbolicLink() || !lst.isFile() || (uid !== undefined && lst.uid !== 0 && lst.uid !== uid)) return 0;
  let items;
  try {
    items = JSON.parse(readFileSync(pendingPath, "utf8"));
  } catch { return 0; }
  if (!Array.isArray(items) || items.length === 0) return 0;
  const doneKeys = new Set();
  let flushed = 0;
  for (const entry of items) {
    const roleId = entry?.role_id, workerId = entry?.worker_id, msgId = entry?.message_id;
    const key = `${roleId}\0${workerId}\0${msgId}`;
    if (!roleId || !workerId || !msgId) { doneKeys.add(key); continue; }
    try {
      const snap = await core.getRole(roleId);
      if (!snap || snap.record.state !== "active") continue;
      if (identity && (snap.record.owner.host !== identity.host || snap.record.owner.server !== identity.server)) continue;
      const res = await core.bindAssignment(snap, { worker_id: workerId, message_id: msgId });
      syncRegistryAfterCommand(dir, core.generation, "role assign-worker", res);
      doneKeys.add(key);
      flushed++;
    } catch (err) {
      if (err instanceof CoordError && ["IMMUTABLE", "CONFLICT", "INVALID"].includes(err.code)) doneKeys.add(key);
    }
  }
  if (doneKeys.size > 0) {
    withRegistryLock(dir, lockedDir => {
      let latest = [];
      try { latest = JSON.parse(readFileSync(join(lockedDir, "pending_assignments.json"), "utf8")); } catch {}
      const next = Array.isArray(latest)
        ? latest.filter(e => !doneKeys.has(`${e?.role_id}\0${e?.worker_id}\0${e?.message_id}`))
        : [];
      const tmp = join(lockedDir, `.pending_assignments.${process.pid}.${randomUUID()}.tmp`);
      const fd = openSync(tmp, constants.O_CREAT | constants.O_EXCL | constants.O_WRONLY | constants.O_NOFOLLOW, 0o600);
      try {
        writeSync(fd, JSON.stringify(next, null, 2) + "\n");
        fsyncSync(fd);
      } finally {
        closeSync(fd);
      }
      renameSync(tmp, join(lockedDir, "pending_assignments.json"));
    });
  }
  return flushed;
}
