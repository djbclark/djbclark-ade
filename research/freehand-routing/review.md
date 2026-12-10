STATUS: final
REPORT_CLASS: review
Independence: non-independent (same family, fresh context — local Paseo load-watch agent cap 6/6 refused twice)

# Adversarial Review: Routing Frontier and Near-Frontier Models Through Microsoft Freehand

## Verdict Summary

**The report's core empirical finding holds for the three models directly tested in `arXiv:2612.02442` (`GPT-6-astra`, `Claude Opus 5.5`, `Gemini 4 Carbon` vs `Gemini CLI`), and its negative gates for `Claude Sonnet 5.5`, lower-tier models, Claude Pro/Max, and Google AI Ultra 20x hold. Every positive cutover recommendation for unbenchmarked models (`GPT-6.2 Astra` "immediately", `Kimi K3.1 Pro` on `venice`, `MiniMax M4` on `openai-chat`) and every secondary API recommendation fails audit** due to: (1) systematic conflation of `tbench.ai` (Terminal-Bench 2.0) with `TB4` (Terminal-Bench 4) — a conflation refuted by `Claude Sonnet 5.5` itself; (2) mathematical misattribution of TB4-only Pi/cost deltas to 10-cell averages; (3) false claims about `MiniMax M4` (closed-weights, absent from ClinePass and `config/ade.toml`, broken `_chat_effort` on third-party hosts) and `Kimi K3.1 Pro` (policy-violating `venice` push); (4) an unflagged security bug in Paseo's unmerged `freehand-provider` plugin (`POST /api/trust`); and (5) shifted/corrupted Evidence IDs (`E0038`–`E0046`) between `report.md` and `evidence.jsonl`.

---

## Critical Findings

1. **Conflation of `tbench.ai` (Terminal-Bench 2.0) with `TB4` (Terminal-Bench 4) falsifies the `GPT-6.2` / `Kimi K3.1 Pro` extrapolation**
   - **Where:** `report.md` Executive Summary table lines 19 (`62.1% TB4`), 20 (`61.5% ± 2.8% TB4 (above GPT-6 Astra 60.3%)`), 21 (`65.8% TB4`), 23 (`59.7% ± 4.2% TB4 ...; 67.2% TB4.0`), and prose lines 55, 64–65, 69, 85.
   - **Evidence (`S001.txt`, `S006.txt`, `S010.txt`, `E0023`):** `S006.txt` (`tbench.ai`) is **Terminal-Bench 2.0** (as `report.md` line 51 correctly calls it), not `TB4` (`Terminal-Bench 4`) or `TB4.0`. On `tbench.ai`, `Codex (max)` scores `60.3% ± 2.8%` for `GPT-6 Astra` vs `54.6%` on `TB4` (`S001.txt` Table 2), and `Claude Code (max)` scores `65.8% ± 3.1%` for `Opus 5.5` vs `54.9%` on `TB4`. Labeling `62.1%`, `61.5%`, `65.8%`, and `59.7%` as `TB4` (and putting `59.7% TB4` right beside `67.2% TB4.0` in line 23) compares scores from different benchmark versions as if they shared a scale.
   - **Epistemological refutation from `S006.txt` + `S001.txt`:** `report.md` lines 20 and 55 infer that `GPT-6.2 Sol` (`61.5% ± 2.8%` on `tbench.ai`) may pass Freehand's threshold because it exceeds `GPT-6 Astra` (`60.3% ± 2.8%` on `tbench.ai`). Yet on the very same `tbench.ai` leaderboard (`S006.txt` line 21), **`Claude Sonnet 5.5` (`Claude Code max`) scores `63.9% ± 3.0%` (#5) — higher than `GPT-6.2 Astra` (`62.1%`), `GPT-6.2 Sol` (`61.5%`), and `GPT-6 Astra` (`60.3%`)** — and in `S001.txt` Table 7 (`TB4`), `Claude Sonnet 5.5` **regressed `-6.7` pp (`41.6% -> 34.9%`, `p = 0.023`)** under Freehand! High `tbench.ai` scores on tuned first-party harnesses do not predict Freehand performance, and neither `GPT-6.2 Astra`, `GPT-6.2 Sol`, `Mythos 5.2`, `Fable 5.2`, `Gemini 4 Neon`, `Kimi K3.1 Pro`, nor `MiniMax M4` has any Freehand trial (`counter.md` lines 52, 68).

2. **10-cell Freehand-vs-Pi comparison misstates TB4-only gains (`+6.0` pp, `+4.8` pp, `20–35%` cost) as the 10-benchmark average**
   - **Where:** `report.md` lines 21 (`& Pi (+4.8 pp)`), 45 (`across ten comparable Astra and Opus benchmark cells (63.2% vs 59.3%), gaining +6.0 percentage points on Astra and +4.8 points on Opus at 20–35% lower cost ($3.23 vs $4.49, 28% mean)`), and 59 (`beats Pi by +4.8 points at 28% lower cost`).
   - **Evidence (`S001.txt` lines 526–540, 636–637, Table 2, Table 9 line 2912, Table 11 lines 3112–3425; `evidence.jsonl` `E0002`, `E0003`):**
     - `63.2% - 59.3% = +3.9` pp (`Table 9`: `+3.9 pp [2.1, 5.8]`, `28.2%` cost reduction), which is incompatible with `+6.0` pp and `+4.8` pp (`mean +5.4` pp).
     - In `S001.txt` lines 540 and 636–637, `+6.0 pp (Astra)`, `+4.8 pp (Opus)`, and `20–35% lower cost` (`Cost R = 0.80` Astra, `0.65` Opus) are explicitly **Terminal-Bench 4 only**.
     - Across all 10 Astra/Opus cells (`S001.txt` Figure 1 lines 60–86 & Table 11), Freehand beats Pi by **`+2.8` pp on Astra** (`62.8%` vs `60.1%`, `$3.45` vs `$4.85`) and **`+5.1` pp on Opus** (`63.6%` vs `58.5%`, `$3.00` vs `$4.14`), with per-setting cost reductions spanning **`5%` to `52%`** (`Cost R = 0.48` on OSWorld Astra to `0.95` on AutoBench Astra).
     - Root cause: `evidence.jsonl` `E0003` stripped `"on Terminal-Bench 4,"` from the source quote, and `report.md` fused the TB4-only `E0003` sentence with the 10-cell `E0002` mean.

3. **`MiniMax M4` recommendation is invalidated by four factual errors across `S007.txt` and `S010.txt`**
   - **Where:** `report.md` lines 13, 24 (`pi (go, clinepass)` / `Switch on clean OpenAI-chat APIs`), 69–71 (`Only two open-weights models configured across djbclark-ade ... MiniMax M4 ... effort parameter wired in Freehand`).
   - **Evidence (`S007.txt`, `S010.txt`):**
     - **Not open-weights:** `S010.txt` line 774 (`docs/open-weights-routing.md` §1) explicitly marks `minimax-m4` as **`Open weights: No (false)`**, making it ineligible for `techno-euphora-lead`'s `open_weights_only = true` substrate (`S010.txt` lines 787, 936).
     - **Not on `clinepass` and not configured in `config/ade.toml`:** `S010.txt` line 809 states ClinePass is a 15-model catalog with **`no Hy4, MiniMax-M4, GLM-5.4, Step 5, or Qwen4-Max`**. In `config/ade.toml` (`S010.txt` lines 1473–1544), `MiniMax M4` appears in **zero** `[[service]]` routes (`go` routes `hy4-flash`/`glm-5.3-flash`/`hy4`/`kimi-k3.1-pro`; `clinepass` routes `mimo-v2.6-*`/`glm-5.3-flash`/`kimi-k3.1-pro`).
     - **`_chat_effort` does NOT wire `minimax-m4` for third-party hosts:** `S007.txt` line 3136 restricts `minimax-m4` effort handling strictly to `host in ("api.minimax.io", "api.minimax.cn", "api.minimaxi.com")` (plus `openrouter.ai` at line 3109). On `go`, `venice`, or generic `openai-chat` endpoints, `_chat_effort` returns `{}` (no reasoning effort sent), and `minimax-m4` is absent from `PRICING` (`S007.txt` lines 170–172) and `CONTEXT_WINDOWS` (`lines 4983–4984`).
     - **Zero agent benchmarks:** Neither `S001.txt`, `S005.txt`, nor `S006.txt` benchmarks `MiniMax M4` (`#51` `MiniMax M3` `7.6% ± 2.8%` is the only MiniMax entry on `tbench.ai`).

4. **`Kimi K3.1 Pro` recommendation violates ADE's Venice guard and misstates current ADE routing**
   - **Where:** `report.md` lines 23 (`pi (go, clinepass, venice)` / `Switch on clean OpenAI-chat APIs (venice)`), 69–71.
   - **Evidence (`S010.txt`, `S007.txt`, `S005.txt`):**
     - `config/ade.toml` (`S010.txt` lines 1515–1522) does **not** route `Kimi K3.1 Pro` on `venice` (`venice` lists `openai-gpt-62-astra`, `z-ai-glm-5-3`, `openai-gpt-62-sol`, `qwen-3-8-flash`), and `venice`, `go`, and `clinepass` are all `never_route` and `accepted = false` in `config/pi-pool-acceptance.toml` (`S010.txt` lines 907–924).
     - Recommending automatic/clean switching onto `venice` violates the `2026-12-07` operator ruling (`342df0b0` incident, `S010.txt` lines 464–478: **never launch or switch to Venice.ai without specific `ADE_ALLOW_VENICE=1` approval**, prepaid PAYG billing).
     - `docs/open-weights-routing.md` line 838 names Venice's slug `venice/kimi-k3-1-pro` (hyphenated `k3-1`), which misses Freehand `0.1.5` `PRICING` and `CONTEXT_WINDOWS` (`kimi-k3.1-pro` with dot, `S007.txt` lines 161, 4980), and `Chat.send()` omits `x-session-id` on Venice just as on `go` and `clinepass` (`S007.txt` line 3389).
     - `Kimi K3.1 Pro` has zero Freehand trials; its `59.7% ± 4.2%` score (`S006.txt`) was on `Claude Code (max)`, whereas earlier `Kimi K3` dropped to `0.1111` under minimal `Pi` (`S005.txt` Table 1).

5. **Evidence ID shift (`E0038`–`E0046`), dropped `E0045`, and fabricated `E0046` Cursor claim**
   - **Where:** `report.md` Evidence Table lines 138–147, Citation footnotes lines 177–193 (`[27]`, `[28]`, `[30]`, `[33]`, `[39]`, `[42]`, `[43]`), and inline claims at lines 26 and 71.
   - **Evidence (`evidence.jsonl` lines 38–46, `S010.txt` lines 1383–1394):**
     - `E0038`–`E0043` in `report.md` are off-by-one/reassigned relative to `evidence.jsonl`: `report.md` `E0038` (`omp`) = `evidence.jsonl` `E0043`; `report.md` `E0039` (Antigravity) = `evidence.jsonl` `E0038`; `report.md` `E0040` (Go) = `evidence.jsonl` `E0039`; `report.md` `E0041` (ClinePass) = `evidence.jsonl` `E0040`; `report.md` `E0042`–`E0043` (`go`/`clinepass`/`venice` scoping) = `evidence.jsonl` `E0041`.
     - `evidence.jsonl` `E0045` (`cursor` via `pi` -> `cursor/composer-2.5` & `cursor-grok`) is completely absent from `report.md`.
     - `report.md` `E0046` (lines 145, 183, cited as `[33]` on lines 26 and 71) replaces `evidence.jsonl` `E0046` (Google AI Ultra `512K` vs `1M` context) with a **false claim**: `"Local ADE routes cursor, cursor-auto, and cursor-grok exclusively through Cursor harness bindings."` Per `evidence.jsonl` `E0045` and `S010.txt` lines 1383–1394, `cursor` (`cursor/composer-2.5`) routes via **`pi`**, not Cursor harness bindings.

6. **Contradictory "immediate" `GPT-6.2 Astra` switch + unflagged Paseo `POST /api/trust` auto-trust vulnerability**
   - **Where:** `report.md` lines 13, 19, 77 (`Paseo provider cutover and sandbox boundary`), and `S009.txt` lines 606–618.
   - **Evidence:** Line 13 calls for switching `GPT-6.2 Astra` **immediately**, yet lines 15, 77, and `E0047` establish that live Paseo (`paseo provider ls --json`, `S010.txt` lines 98–252) has **no `freehand` provider** (`feat/freehand-provider-plugin` is unmerged). Furthermore, `report.md` completely misses that Paseo's `freehand-provider` plugin (`S009.txt` lines 606–618) **automatically responds to HTTP 409 `needs_trust` by posting `POST /api/trust { cwd, trusted: true }`**, which unconditionally disables Freehand's folder-trust boundary (`S004.txt` lines 24–27) and injects any repository's `AGENTS.md`/`CLAUDE.md` and `.agents/skills`/`.freehand/skills` into an unsandboxed `full-access` `bash` agent.

---

## Major Findings

1. **Inverted speedup math in `E0001` (`report.md` lines 101, 151)**
   - `evidence.jsonl` `E0001` quotes `S001.txt` lines 29–30 accurately: `"each of the other harnesses takes 17–62% longer"` (`1.17x–1.62x`). `report.md` `E0001` flips this to **`"runs 17-62% faster"`** (actual speedup is `15%–38%`, i.e., `1 - 1/1.17` to `1 - 1/1.62`).

2. **11-setting / cross-model ranges pasted into single-model Executive Summary cells (`report.md` lines 19, 21)**
   - Line 19 (`GPT-6.2 Astra` row) lists `-30% to -73% cost; 44%–91% input token drop`. For `GPT-6-astra` vs Codex (`S001.txt` Table 5 & Table 11), the actual ranges are **`-37% to -74%`** cost (`Cost R = 0.26–0.63`) and **`51%–91%`** input tokens (`0.37M -> 0.18M` on AutoBench is `-51%`). `-30%` is `Opus 5.5` on AutoBench, and `44%` is `Gemini 4 Carbon` on TB4 (`6.94M -> 3.89M`).
   - Line 21 (`Claude Opus 5.5` row) lists `-30% to -74% vs CC`. For `Opus 5.5` vs Claude Code (`S001.txt` Table 11), the actual range is **`-30% to -72%`** (`Cost R = 0.28–0.70`, `$2.09` vs `$7.49` on OSWorld 2.1 = `-72.1%`); `-74%` is `GPT-6-astra` on OSWorld 2.1.

3. **Misquoted tool-call composition rate as success rate (`report.md` line 47)**
   - Line 47 states: ``on ALE, `GPT-6-astra` succeeds on multi-stage scripts `85.1%` of the time vs `51.5%` under Codex``. `S001.txt` line 1250 (`E0005`) actually states: `"on ALE (Astra), 85.1% of Freehand calls execute multi-stage pipelines or bespoke Python scripts vs. 51.5% in Codex"` — it is the **share of tool calls using multi-stage scripts**, not script success rate.

4. **Non-existent `"openbench"` benchmark name and non-existent `S001.txt` section locators**
   - `report.md` line 71 cites `"multi-harness openbench evidence"` for `[40]` (`S005.txt`, `arXiv:2610.00917`). The string `"openbench"` does not exist anywhere in `S005.txt`; Li et al. evaluate `TUA-Bench`, `ALE-CLI`, and `Terminal-Bench 4` across `OpenHands`, `DSH`, `PI`, and `openJiuwen`.
   - `report.md` lines 103–115 (`E0003–E0005`, `E0009`, `E0013–E0015`) cite `Section 3.1`, `Section 3.4`, `Section 3.5`, `Section 4.1`, `Section 4.2`, and `Section 4.3` of `S001.txt`, none of which match `S001.txt` (where Section 3 is *Freehand*, Section 4 is *Experiments*, Section 5 is *Ablations*, and the data come from `§4.2`, `§5.1`, `§5.2`, `§5.3`, `Appendix B`, `Appendix G`, and `Appendix H.2`).

5. **Wrong source file for `PRICING` (`report.md` lines 53, 127, 187 / `E0027`) and garbled `E0026` quote (`report.md` lines 126, 170)**
   - `PRICING` and `VERSION` live in **`runtime/agent.py`** (`S007.txt` lines 91, 119; `evidence.jsonl` `E0027`), not `runtime/providers.py`.
   - `report.md` `E0026` (`lines 126, 170`) converts `"0 of 4 calls hit it on a 8K-token prefix; with it, 98% of the prefix was cached"` (`S007.txt` line 2765) into the nonsensical `"caching 98% of an 8K prefix across 0 of 4 breakpoints"`.

6. **Omitted statistical limitations, runtime slowdowns, and Table 15 survivorship bias (`S001.txt`)**
   - **Zero coding/CLI score survival under Holm correction:** In `S001.txt` Table 11, **not one** pairwise Freehand vs first-party score gain on `TB4`, `TB-Science`, or `ALE` reaches `pHolm,11 < 0.05` (only OSWorld and AutomationBench survive). On `TB4`, `GPT-6-astra` vs Codex (`+2.5` pp, `p = 0.414`) and `Opus 5.5` vs CC (`+7.0` pp, `p = 0.060`) are non-significant individually; on `TB-Science`, `GPT-6-astra` vs Codex is non-significant on both score (`95% CI [-2.9, +14.3]`, `pHolm = 1.00`) and mean cost (`pcost = 0.083`, `95% CI [0.35, 1.08]`), and `Opus 5.5` vs CC is `+1.0` pp (`p = 0.891`).
   - **Borderline GPT-6 reversal:** In `S001.txt` Table 12 & Table 13, `GPT-6 Sol` standalone (`-5.7` pp, `p = 0.057`) and the `GPT-6` family DiD reversal (`+8.3` pp, `95% CI [-1.6, +18.1]`, `pperm = 0.052/0.053`, `pWilc = 0.055`) fail `p < 0.05` on the paper's primary permutation test; only the Claude family (`+13.7` pp) and pooled DiD (`+11.0` pp) reach `p < 0.001`.
   - **Omitted runtime losses & non-significant aggregate speed:** `report.md` Table 2 strips all `Time (min)` columns from `S001.txt` Table 2. In `S001.txt` Table 9, Freehand's aggregate macro runtime gain vs first-party harnesses (`-1.2` min, `p = 0.380`) and OpenCode (`-0.3` min, `p = 0.840`) is **not statistically significant**. Individual cells show significant Freehand slowdowns on `TB-Science` (`+23.5` min Astra vs Codex `p < 0.001`; `+11.2` min vs OpenCode `p = 0.038`; `+11.5` min vs Pi `p = 0.015`; `+19.3` min Opus vs DSH `p = 0.010`). Even in the 44-task lockstep rerun (`S001.txt` Table 15, restricted to non-long-tail tasks completed by all 5 harnesses), Freehand is **slower than first-party, Pi, or DSH in 6 of 10 individual cells** (e.g., `0.73x` Codex / `0.80x` Pi on TB4 Astra; `0.83x` CC / `0.93x` Pi on TB4 Opus; `0.75x` Codex / `0.95x` Pi on TB-Science Astra).

7. **Unreconciled `S001.txt` (preprint) vs `S002.txt` (README) numbers and `S005.txt` vs `S001.txt` Pi divergence**
   - **`S002.txt` vs `S001.txt`:** Microsoft's own `FreeHand` `README.md` (`S002.txt` lines 58, 174–191) reports **`45%` lower cost** across the 11 settings (not `49%`), a `$3.41` 10-setting mean (not `$3.23`), and higher Freehand task costs in 7 of 11 settings (e.g., `$4.51` vs `$3.96` OSWorld Astra; `$8.54` vs `$7.71` TB-Science Astra; `$3.34` vs `$3.12` TB4 Astra), alongside a lower CC OSWorld cost (`$4.47` vs `$7.49`). `report.md` omits this internal discrepancy within Microsoft's primary sources.
   - **`S005.txt` vs `S001.txt`:** Both papers test `GPT-6 Astra` on the 63-task `TB4` suite. In independent `S005.txt` (`arXiv:2610.00917` Table 1), `GPT-6 Astra` under `Pi (0.84.4)` scored **`60.32%`** (`$4.66`) — beating `Codex` (`55.56%`) and exceeding `Freehand`'s `57.1%` in `S001.txt` — whereas `S001.txt` reports `Pi (0.87.1)` scoring `51.1%`. `S005.txt` also shows `Claude Opus 5` collapsing in `Pi` (`0.3016` vs `0.5714` OpenHands) and attributes `Pi`'s `Kimi K3` failure to unbounded shell hangs (`34` runs), non-resumption on output caps, and `25/62` provider stream errors (`S005.txt` lines 851–865).

8. **Harbor pricing/auth mismatches, missing `claude-mythos-5-2` & stale Carbon prices in `freehand-ai` `0.1.5`, and unrouted ADE recommendations**
   - `S012.txt` shows Harbor benchmark runs forced `auth=api_key` (never ChatGPT SIWC) and set flat **`$10 / $1 / $50`** status-line meter prices (overstating `Opus 5.5` and `Gemini 4 Carbon` costs in the model's live meter by `2.5x`, potentially inflating Opus/Carbon self-pruning). Meanwhile, `freehand-ai` `0.1.5` (`S007.txt` lines 131–150, 4968–4975) lacks `claude-mythos-5-2` in `PRICING`/`CONTEXT_WINDOWS` and keeps stale `$2/$10` pricing for `gemini-4-carbon` (doubled to `$4/$20` on `2026-12-01`, `S010.txt` line 480).
   - `report.md` lines 21–22 and 63–64 recommend Freehand over `Pi` on Anthropic API/LiteLLM credits and over `Gemini CLI`/`Pi` on Vertex/API, even though ADE retired `omp`, blocks `Pi` Anthropic acceptance (`E0038`), disables `gemini` CLI (`S010.txt` line 222), disables `Pi` Antigravity (`E0038`), and configures no Gemini API/Vertex pool (`S010.txt` line 480).
   - `S007.txt` `agent.py` lines 1786–1787 reveal ChatGPT SIWC (`chatgpt.tokens.use.direct`) carries app-scoped failure semantics (`"Usage limit reached on your ChatGPT plan (or on Freehand's share of it)"`) and drops `max_output_tokens` (`line 2753`), meaning SIWC quota/throughput equivalence with `codex` CLI under `max_parallel=1` is completely unverified.

---

## Minor Findings

1. **`prompt_cache_key` scope (`report.md` line 53):** `report.md` implies `session_id` and `prompt_cache_key` are interactive-only; in `S007.txt` `DEFAULT_CONFIG` (`line 219`), `prompt_cache_key = True` by default in both interactive and headless runs (only Harbor in `S012.txt` disables it). Only WebSocket `response.steer` (`agent.steerable`) is interactive-only.
2. **Citation `[37][24]` mismatch for `claude-mythos` (`report.md` line 59):** `[37]` (`E0027`, `PRICING`) does not contain `claude-mythos`; only `[24]` (`E0028`, `SYSTEM_MESSAGES`) does.
3. **Neon `xhigh` vs `high` and `googledeveloper` naming (`report.md` line 64):** `tbench.ai` (`S006.txt` line 24) places `Gemini 4 Neon` at `61.2% ± 2.8%` using **`xhigh`** effort, whereas `djbclark-ade` restricts `antigravity-neon` to **`high`** (`S010.txt` line 451); `googledeveloper` does not appear in `S001..S012`.
4. **ClinePass unit omission (`report.md` lines 23, 71, 86):** `$2.00` / `$4.00` cache-write surcharges lack the unit (`per 1M input tokens`), and `"13.43x–17.6x Flash penalties"` refers to relative loop burn vs `glm-5.3-flash = 1.00x`, not a surcharge applied to Flash (`S010.txt` lines 797, 807).
5. **Non-existent ADE routes in lower-tier row (`report.md` line 26):** `GLM-5.4` and `Qwen4 Max` are listed under `Current ADE Route: pi / cursor / claude`, though neither appears in `config/ade.toml` (`S010.txt` lines 1239–1544).
6. **Prefix-token range exclusion (`report.md` line 30):** `"~5.2K–15.1K elsewhere"` silently excludes `Pi` (`~1.2K`) from "elsewhere" despite `Pi` appearing in `S001.txt` Table 1.
7. **Lockstep OpenCode score omitted (`report.md` line 45, 115):** Omits `OpenCode`'s `68.6%` score in the 44-task lockstep rerun (`S001.txt` Table 14), only `0.5` pp behind Freehand (`69.1%`) vs `59.3%` for first-party and `Pi`.
8. **Per-call `mcp.py` overhead (`report.md` line 93):** Notes `freehand mcp` parity is untested without mentioning `S007.txt` `mcp.py`'s per-call stdio process spawn cost (unless `--persistent` is configured) and extra bash turns required to list schemas before calling.
9. **Cache-write rebuild interaction (`report.md` line 86):** Mentions partial KV cache rebuilds on `transcript.json` pruning without explicitly tying those `5–30` edits/task (`S001.txt` Table 8) to `$5/1M` Anthropic or `$2/$4/1M` ClinePass cache-write surcharges (`S001.txt` Appendix C, `S010.txt` line 797).

---

## Verified Clean

- **5-domain Table 2 (`report.md` lines 34–43):** All 34 `Score (%)` and `Cost ($)` cells across `GPT-6-astra`, `Claude Opus 5.5`, `Gemini 4 Carbon`, `GPT-6 Sol`, and `Claude Sonnet 5.5` match `S001.txt` Table 2 and Table 7 verbatim.
- **Static prefix & tool counts (`report.md` line 30):** `Codex 23 / ~15.1K`, `Claude Code 22 / ~8.5K`, `Gemini CLI 16 / ~9.5K`, `DeepSeek Harness 34 / ~6.5K`, `OpenCode 10 / ~5.2K`, `Pi 4 / ~1.2K`, and `Freehand 1 / ~0.35K` match `S001.txt` Table 1 and §2.
- **Input token drops & editing rates (`report.md` lines 45, 86):** `OSWorld 2.1 Astra 12.66M -> 1.11M (-91%)`, `ALE Astra 2.70M -> 0.59M (-78%)`, `TB4 Astra 3.32M -> 0.99M (-70%)`, and context-edit task shares (`0.2%`, `58.6–64.3%`, `77.8–91.7%`) match `S001.txt` Table 5 and Table 8.
- **Lower-tier TB4 regressions & pooled DiD (`report.md` lines 25, 47, 65):** `GPT-6 Sol` (`34.9% -> 29.2%`, `$2.42 -> $0.97`, `p = 0.057`, `Cost R = 0.40`), `Claude Sonnet 5.5` (`41.6% -> 34.9%`, `p = 0.023`, `$1.70 -> $1.75`, `Cost R = 1.03`), `DeepSeek V4.1 Flash` (`28.9% -> 23.8%`), and pooled DiD (`+11.0 pp`, `p < 0.001`) match `S001.txt` Tables 7, 12, and 13.
- **Core `freehand-ai` `0.1.5` & `pi-ai` code facts (`S007.txt`, `S008.txt`, `S009.txt`, `S012.txt`):** `PLAN_SCOPE = "chatgpt.tokens.use.direct"`, Anthropic API-key enforcement, Vertex ADC Google auth, `CACHE_BREAKPOINTS = 4`, `openrouter.ai`-only `x-session-id` in `Chat.send()`, `pi-ai` `x-opencode-session` across 4 wire APIs, unsandboxed `bash` (`alpha`, no approval prompt), Harbor non-streaming / no-`prompt_cache_key` / `auth=api_key` defaults, and `freehand-provider`'s `full-access`-only mode and absence from live `paseo provider ls --json` are accurately verified.
- **Numeric `tbench.ai` leaderboard values (`S006.txt`):** Every score cited from `S006.txt` (`65.8%`, `64.5%`, `63.9%`, `62.1%`, `61.5%`, `61.2%`, `60.3%`, `59.7%`, `50.3%`, `45.2%`, `44.2%`, `40.0%`, `38.8%`, `38.5%`, `37.9%`, `27.0%`) matches `S006.txt` verbatim (their defect is mislabeling them `TB4`).

---

## Routing Verdict Check by Model Tier

| Model Tier | Report Recommendation | Audit Verdict & Required Qualification |
|---|---|---|
| **`GPT-6.2 Astra`** | Switch immediately to Freehand (`openai-responses`, ChatGPT SIWC) | **Downgrade to Gated Post-Cutover Canary.** Cannot switch immediately: Paseo `freehand-provider` is unmerged (`E0047`) and auto-trusts any `cwd` via `POST /api/trust` (`S009.txt` lines 606–618); `freehand` has no sandbox (`S004.txt`, must exclude untrusted/external PR tasks and wrap `pre_bash`); `GPT-6.2 Astra` has zero Freehand runs; and ChatGPT SIWC (`chatgpt.tokens.use.direct`, `"Freehand's share of it"`, no `max_output_tokens`) is untested for quota parity against `codex` CLI under `max_parallel=1`. |
| **`GPT-6.2 Sol`** | Canary-qualified Freehand switch | **Holds with Narrowed Prior.** Keep on `codex` until Paseo integration lands and a 10-slice canary passes on ADE `judgment`/`code`. Reject the `tbench.ai` `61.5% > 60.3%` inference: `Sonnet 5.5` (`63.9%` on `tbench.ai`) failed `-6.7` pp under Freehand (`S001.txt`, `S006.txt`). |
| **`Claude Opus 5.5` / `Mythos 5.2` / `Fable 5.2`** | Keep subscription on Claude Code; use Freehand over Pi on API/LiteLLM credits | **Subscription Hold Holds; Drop/Qualify API Clause.** Keep `claude` on Claude Code (`S003.txt`, Cyber Verification, hooks). The API-credit clause is currently non-actionable (`omp` retired, `Pi` Anthropic blocked, no active API credits), `claude-mythos-5-2` lacks `PRICING`/`CONTEXT_WINDOWS` in `freehand-ai` `0.1.5`, and `Opus 5.5` cost range vs CC is `-30%` to `-72%` (not `-74%`). |
| **`Gemini 4 Carbon` / `Neon`** | Keep Ultra 20x on Antigravity; use Freehand over Gemini CLI/Pi on Vertex/API | **Ultra 20x Hold Holds; Drop Vertex/CLI Clause.** Keep on native `antigravity` (`S010.txt` A4a). `gemini` CLI is disabled, `Pi` Antigravity is off, Vertex/API is unrouted in `config/ade.toml`, `Antigravity` vs `Freehand` has no same-benchmark test, and `freehand-ai` `0.1.5` under-prices `gemini-4-carbon` at `$2/$10` vs live `$4/$20` (`S010.txt` line 480). |
| **`Kimi K3.1 Pro`** | Switch on clean OpenAI-chat APIs (`venice`); hold on `go`/`clinepass` | **Narrow to Blocked / Hold Everywhere.** Reject `Switch ... (venice)`: violates `ADE_ALLOW_VENICE=1` (`never_route`, prepaid PAYG), `venice/kimi-k3-1-pro` misses `PRICING`/`CONTEXT_WINDOWS`, `Chat.send()` omits `x-session-id` on Venice, and `Kimi K3.1 Pro` has zero Freehand evidence while `Kimi K3` collapsed (`0.1111`) in minimal `Pi` (`S005.txt`). Keep `go`/`clinepass` on `Pi`. |
| **`MiniMax M4`** | Switch on clean OpenAI-chat APIs; hold on `go` until session header patch | **Overturn to Do Not Route via Freehand.** Closed-weights (`S010.txt` line 774), absent from ClinePass (`S010.txt` line 809), absent from `config/ade.toml`, zero agent benchmarks, absent from `freehand-ai` `PRICING`/`CONTEXT_WINDOWS`, and `_chat_effort` ignores `minimax-m4` outside `api.minimax.io/.cn/.minimaxi.com` and OpenRouter (`S007.txt` line 3136). |
| **`Claude Sonnet 5.5` & Lower-Tier Models** | Do not route via Freehand | **Holds.** Supported by `S001.txt` Tables 7/12/13 (`-6.7` pp `Sonnet 5.5`, `-5.1` pp `DeepSeek V4.1 Flash`, `-5.7` pp `GPT-6 Sol`) and `S005.txt` (`GLM-5.3`, `Kimi K3`), correcting that `GLM-5.4` and `Qwen4 Max` are not currently routed in `config/ade.toml`. |
