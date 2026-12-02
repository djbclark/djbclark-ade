/**
 * Pure server-side policy for refusing interactive opens of retired Paseo agents (Issue #1160).
 *
 * Root cause (2026-12-01, `73b8930b` incident): MCP `send_agent_prompt` (e.g. from Pi `codemode`)
 * bypasses the shell `ade-send-guard` shim and calls `sendPreparedPromptToAgent` without
 * `unarchive: false`. Throwing inside `agent.open.before` when `purpose === "interactive"` and
 * `ade.retired` is positive causes Paseo's `sendPreparedPromptToAgent` to catch and automatically
 * roll back `archivedAt` via `archiveSnapshot(agentId, archivedAtToRestore)` before rethrowing.
 *
 * Mirrors `bin/ade-archive-retired` and `bin/ade_self_session.py`: ONLY explicit positive
 * structured `ade.retired` (`1`/`true`/`yes`) counts as retirement proof — never a bare
 * `ade.retired_to` label or a `RETIRED ` display title.
 */

export const RETIRED_LABEL = "ade.retired";
export const RETIRED_TO_LABEL = "ade.retired_to";
export const ALLOW_OPEN_ENV = "ADE_ALLOW_RETIRED_OPEN";

const POSITIVE_VALUES = new Set(["1", "true", "yes"]);
const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;

/** @param {unknown} value */
export function isPlainObject(value) {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}

/** @param {unknown} value */
export function sanitizeId(value) {
  if (typeof value !== "string") return "";
  // oxlint-disable-next-line no-control-regex -- control characters are what this strips
  return value.replace(/[\r\n\t\x00-\x1f\x7f]/g, "").trim().slice(0, 128);
}

/**
 * True ONLY when `labels` is a plain object carrying an explicit positive `ade.retired` value
 * (`"1"`, `"true"`, `"yes"`, case-insensitive trimmed, or boolean `true` / number `1`).
 * Never treats bare `ade.retired_to` or display titles as retirement proof.
 *
 * @param {unknown} labels
 * @returns {boolean}
 */
export function isPositiveRetiredLabel(labels) {
  if (!isPlainObject(labels)) return false;
  const raw = labels[RETIRED_LABEL];
  if (raw === true || raw === 1) return true;
  if (typeof raw === "string") {
    return POSITIVE_VALUES.has(raw.trim().toLowerCase());
  }
  return false;
}

/**
 * Return the lowercase UUID from `labels["ade.retired_to"]` iff it is a valid UUID distinct
 * from `agentId`, else `null`.
 *
 * @param {unknown} labels
 * @param {string} agentId
 * @returns {string | null}
 */
export function validSuccessorUuid(labels, agentId) {
  if (!isPlainObject(labels)) return null;
  const raw = labels[RETIRED_TO_LABEL];
  if (typeof raw !== "string") return null;
  const candidate = raw.trim();
  if (!UUID_RE.test(candidate)) return null;
  if (candidate === agentId) return null;
  return candidate;
}

/**
 * Explicit daemon-level emergency override: `ADE_ALLOW_RETIRED_OPEN` must match the exact
 * full lowercase UUID of the agent being opened (never `1`, never a prefix).
 *
 * @param {string} agentId
 * @param {Record<string, string | undefined> | undefined} processEnv
 * @returns {boolean}
 */
export function isOperatorOverride(agentId, processEnv) {
  if (!UUID_RE.test(agentId) || !isPlainObject(processEnv)) return false;
  const raw = processEnv[ALLOW_OPEN_ENV];
  return typeof raw === "string" && raw.trim() === agentId;
}

/**
 * Enforce the retired-agent open guard on an `agent.open.before` request.
 * Throws an Error to abort interactive opens (triggering Paseo `archivedAt` rollback).
 *
 * @param {any} request
 * @param {{
 *   fallbackLabels?: unknown,
 *   processEnv?: Record<string, string | undefined>,
 *   log?: (msg: string) => void,
 * }} [opts]
 */
export function assertNotRetiredOpen(request, opts = {}) {
  if (!isPlainObject(request)) return;
  // Fresh agent creation and non-interactive opens (such as read-only "history" transcript loads)
  // are never resurrections of a retired predecessor.
  if (request.reason === "create" || request.purpose !== "interactive") return;

  const labels = isPlainObject(request.labels) ? request.labels : opts.fallbackLabels;
  if (!isPositiveRetiredLabel(labels)) return;

  const agentId = sanitizeId(request.agentId);
  const processEnv = opts.processEnv ?? process.env;
  const log = typeof opts.log === "function" ? opts.log : () => {};

  if (isOperatorOverride(agentId, processEnv)) {
    log(`ade-retired-guard: ${ALLOW_OPEN_ENV}=${agentId} override allowed interactive open of retired agent ${agentId}`);
    return;
  }

  const successor = validSuccessorUuid(labels, agentId);
  const target = agentId || "<unknown-agent>";
  const hint = successor
    ? ` (ade.retired=1; successor: ${successor}); address ${successor} instead`
    : " (ade.retired=1); address its current successor instead";
  throw new Error(
    `ade-retired-guard: refusing interactive open of retired agent ${target}${hint} `
      + `(operator override: clear label via \`paseo agent update ${target} --label ade.retired=0\`)`,
  );
}
