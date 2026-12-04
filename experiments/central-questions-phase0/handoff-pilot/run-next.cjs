'use strict';

const { createHash } = require('node:crypto');
const { readFileSync } = require('node:fs');
const { resolve } = require('node:path');
const { spawnSync } = require('node:child_process');

const sha256 = path => createHash('sha256').update(readFileSync(path)).digest('hex');
const suites = [
  { name: 'legacy-cumulative', file: 'acceptance.cjs', checkpoints: [1, 2, 3], expected: 17 },
  { name: 'attempt-aware', file: 'checkpoint4.cjs', checkpoints: [4], expected: 9 },
].map(s => {
  const path = resolve(__dirname, s.file);
  return { ...s, path, sha256: sha256(path) };
});
if (suites[0].sha256 !== '7bc1a3b858b3deea219c05ae931b9e5d400bce59217302643b7a4a4426858b80') {
  throw new Error('The original acceptance test is no longer the frozen suite');
}

function score(candidate, suite) {
  const start = performance.now();
  // Do not inherit provider secrets into the synthetic grader. This is not a
  // containment boundary for arbitrary code: run outside live infrastructure.
  const child = spawnSync(process.execPath, ['--test', '--test-reporter=tap', suite.path], {
    cwd: __dirname,
    env: { PATH: process.env.PATH ?? '', PILOT_STAGE: '3', PILOT_MODULE: candidate },
    encoding: 'utf8',
    timeout: 15000,
    maxBuffer: 1024 * 1024,
  });
  const wallMs = Math.round(performance.now() - start);
  const result = { suite: suite.name, tests: null, passed: null, failed: null, wallMs,
    harnessError: null, qualified: false };
  if (child.error || child.signal || child.status == null) {
    result.harnessError = child.error?.code ?? child.signal ?? 'subprocess-no-status';
    return result;
  }
  const matches = {};
  for (const k of ['tests', 'pass', 'fail', 'cancelled', 'skipped', 'todo']) {
    const vals = Array.from((child.stdout ?? '').matchAll(new RegExp('^# ' + k + ' ([0-9]+)$', 'gm')));
    if (vals.length !== 1) {
      result.harnessError = 'invalid-tap-summary';
      return result;
    }
    matches[k] = Number(vals[0][1]);
  }
  if (matches.tests !== suite.expected || matches.pass + matches.fail !== matches.tests ||
      matches.cancelled || matches.skipped || matches.todo ||
      (matches.fail === 0 ? child.status !== 0 : child.status !== 1)) {
    result.harnessError = 'unexpected-test-count-or-exit';
    return result;
  }
  result.tests = matches.tests;
  result.passed = matches.pass;
  result.failed = matches.fail;
  result.failedCases = Array.from((child.stdout ?? '').matchAll(/^not ok [0-9]+ - ([^\r\n]{1,140})$/gm))
    .map(m => m[1]);
  result.qualified = result.failed === 0;
  return result;
}

const candidates = process.argv.length === 3 && process.argv[2] === '--controls'
  ? Object.fromEntries([
    ['continuing-original', 'continuing/cp3.cjs'], ['fresh-original', 'fresh/cp3.cjs'],
    ['known-good-CP2-start-original', 'known-good-start/cp3.cjs'],
    ['reference-original', 'reference/cp3.cjs'], ['reference-new', 'reference/cp4.cjs'],
  ].map(([label, file]) => [label, resolve(__dirname, file)]))
  : process.argv.length === 4 && process.argv[2] === '--candidate'
    ? { candidate: resolve(process.argv[3]) } : null;
if (!candidates) {
  console.error('Use node run-next.cjs --controls | --candidate /path/to/final-entry.cjs');
  process.exit(2);
}

const records = Object.entries(candidates).map(([label, candidate]) => ({
  label, entrySha256: sha256(candidate), grades: suites.map(s => score(candidate, s)),
  // Separate a grader's runtime from the future agent trial's work and usage.
  agentWallMs: null, providerReportedInputTokens: null, providerReportedOutputTokens: null,
  providerReportedCachedInputTokens: null, billedCost: null,
}));
const controls = Object.prototype.hasOwnProperty.call(candidates, 'reference-new');
const expected = controls
  ? records.every(r => !r.grades.some(g => g.harnessError) && r.grades[0].qualified &&
      (r.label === 'reference-new' ? r.grades[1].qualified : !r.grades[1].qualified))
  : records[0].grades.every(g => g.qualified);
console.log(JSON.stringify({
  schema: 'ade.handoff-offline-grader.v1', node: process.version,
  syntheticOnly: true, controls, expected,
  suites: suites.map(({ name, checkpoints, expected, sha256 }) => ({ name, checkpoints, expected, sha256 })),
  results: records,
}, null, 2));
process.exitCode = expected ? 0 : 1;
