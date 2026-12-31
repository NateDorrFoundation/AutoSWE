# Harness Configuration

## `config/harnesses.json` (gitignored, copy from `harnesses.json.example`)

Loaded by `core/config.py:load_harnesses_config()`. Keys starting with `_` are skipped.

A **harness profile** bundles a coding backend (`claude_code`, `codex`, `pi`, `antigravity`) with its model and any auth/runtime settings. Phases (`plan`, `fix`, `review`) reference a profile by name via `plan_harness`, `fix_harness`, or `review_harness` in `repos.json` (or `PLAN_HARNESS`, `FIX_HARNESS`, `REVIEW_HARNESS` in `autoswe.env`).

### Profile Schema

| Field | Required | Default | Description |
|-------|----------|---------|-----------|
| `backend` | **Yes** | — | Backend implementation: `"claude_code"`, `"codex"`, `"pi"`, or `"antigravity"` |
| `model` | No for `claude_code`, **required** for `codex`, `pi` and `antigravity` | `""` | Model ID (e.g. `"claude-opus-5"`, `"gpt-5.6-terra"`, `"claude-sonnet-4-5"`, `"gemini-4-neon-high"`). No default for `codex`, `pi` or `antigravity` — resolution fails if missing (pi would otherwise silently pick a settings default and agy the account's last-selected model, unacceptable for reproducibility) |
| `timeout` | No | (from env) | Backend-specific timeout in seconds |
| `max_turns` | No | `200` (review: `80`) | Turn cap for the agent run (issue #222). Validated as a positive integer on load. **Only honored by backends that expose a turn cap** — `claude_code` today; `codex`, `pi` and `antigravity` treat it as a documented no-op (their anti-runaway guard is the wall-clock `timeout`). When set it beats the per-repo `agent_max_turns` and the global `MAX_TURNS`/`REVIEW_MAX_TURNS`. See [Turn cap (`max_turns`)](#turn-cap-max_turns) |
| `cli_path` | No | (from env) | Path to the CLI binary (e.g. `claude` or `codex`). For `antigravity` it must be **absolute on the box** (e.g. `~/.local/bin/agy`) — `agy` is not on the default non-login PATH, so `shutil.which("agy")` fails under cron |
| `codex_api_key` | No | — | API key for Codex backend (sets `CODEX_API_KEY` env var) |
| `openai_api_key` | No | — | Alternative API key for Codex backend (sets `OPENAI_API_KEY` env var) |
| `bypass_approvals` | No | `true` (Codex only) | Explicit switch for Codex's `--dangerously-bypass-approvals-and-sandbox` flag. `true` (default) grants full write + network access — intended for the dedicated isolated machine (see [safeguards.md](safeguards.md)). Set `false` to drop the flag on a shared host. Overridable via the `CODEX_BYPASS_APPROVALS_AND_SANDBOX` env var (see below) |
| `anthropic_base_url` | No | (from env) | Custom API endpoint (Claude Code only) |
| `anthropic_auth_token` | No | (from env) | Auth token (Claude Code only) |
| `anthropic_api_key` | No | (from env) | API key (Claude Code only) |
| `provider` | No | — | Model provider (pi only): e.g. `"anthropic"`, `"openai"`, `"ollama"`. Emits `--provider` (pi resolves a settings default when unset) |
| `api_key` | No | — | API key (pi only): injected into the subprocess via the provider's documented environment variable (e.g. `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`), never passed on argv via `--api-key`. Sits below profile `env` in precedence. Unknown/custom providers raise `ValueError` — set their env var via profile `env` instead |
| `thinking` | No | — | Reasoning effort level (pi only): emitted via `--thinking` |
| `agent_dir` | No | — | pi config directory (pi only): maps to the `PI_CODING_AGENT_DIR` env var (pi's config-directory override; default `~/.pi/agent`). Sits below profile `env` in precedence |
| `session_dir` | No | — | pi session storage directory (pi only): emitted via `--session-dir` (overrides `PI_CODING_AGENT_SESSION_DIR`) |
| `approve_project` | No | `true` (pi only) | Trust the project. Non-interactive pi modes ignore project-local resources unless `--approve` is passed (the dedicated-machine posture is to trust). Set `false` on a shared host to drop the flag |
| `system_prompt` | No | — | Replaces pi's system prompt entirely (pi only, `--system-prompt`); context files and skills are still appended |
| `append_system_prompt` | No | — | Appended to pi's system prompt (pi only, `--append-system-prompt`) |
| `effort` | No | — | Reasoning effort (antigravity only): validated against `low`/`medium`/`high`/`xhigh`/`max` at load (typo fails fast), emitted via `--effort`. Which values a given model accepts is enforced by the CLI at run time; **Orchestrator models ignore `effort`** (the factory logs it as not adjustable) |
| `agent` | No | — | Agent name (antigravity only): emitted via `--agent` |
| `gemini_api_key` | No | — | API key for the Antigravity backend (sets `GEMINI_API_KEY` env var on the subprocess; redacted from logs) |
| `skip_permissions` | No | `true` (antigravity only) | Switch for the `--dangerously-skip-permissions` flag, emitted on **`read_write` runs only** — read-only phases never get it (that is the whole point of `mode`). The dedicated-box default grants it; set `false` on a shared host |
| `sandbox` | No | `false` (antigravity only) | Emit `--sandbox`. Spike P4: the staged deny rules alone already block writes on Linux — the sandbox added nothing observable — so it stays opt-in |
| `log_dir` | No | — | Antigravity only: keeps the CLI's own log next to `logs/<slug>/` — emits `--log-file <log_dir>/<run uuid>.log` (the conversation id is not known before the run; the stream's `init`/`result` carry the mapping) |
| `config_home` | No | — | Antigravity only: optional layer home — only `<config_home>/base-settings.json` is ever read, merged into every run's staged `--settings` (see the antigravity section). Default `<AUTOSWE_DIR>/agy-home/<sanitized model>` |
| `env` | No | — | Extra environment variables (a `{key: value}` map) merged into the backend's child process. Values override backend defaults; ``${VAR}``/``${VAR:-default}`` supported. See [Per-profile `env`](#per-profile-env) |

String values support ``${VAR}`` and ``${VAR:-default}`` environment variable
interpolation (expanded at load time from the current process environment).
`system_prompt` is deliberately **absent** for `antigravity`: the agy CLI exposes no
system-prompt flag, so steering happens through the prompt templates (as with Codex)
and the repo's `.agents/` rules load by design.

### Turn cap (`max_turns`, issue #222)

The agent's tool-use turn budget is configurable rather than a single
hard-coded 200. It resolves per run in this precedence order (highest wins):

1. **Harness profile** `max_turns` — the profile this phase resolves to
   (`harnesses.json`). Validated as a positive integer on load; a non-integer
   or a value `< 1` fails startup with a `ValueError` (fail fast — a silent
   "no cap" from a typo would defeat the anti-runaway guard).
2. **Per-repo** `agent_max_turns` — a `repos.json` entry field (same pattern
   as `agent_timeout`).
3. **Global** — `MAX_TURNS` (coding phases, default `200`) or `REVIEW_MAX_TURNS`
   (the read-only review phase, default `80`). The review phase keeps its
   separate lower cap because a read-only pass needs far fewer round trips than
   a coding phase.

Code path: `config.resolve_max_turns(phase, repo_cfg, cfg, harness_cfg)`.

**Only backends that expose a turn cap honor it.** `claude_code` passes the
resolved value to the Agent SDK. `codex`, `pi` and `antigravity` have **no turn
cap** (Codex `exec` dropped the `agent.max_turns` config key; pi has no cap; agy
exposes no cap flag) — they treat
`max_turns` as a documented no-op, so the wall-clock `timeout` is their
anti-runaway guard. The value is still resolved and passed on `RunSpec.max_turns`
for contract parity.

**Graceful commit-on-cap (fix phase).** A run can consume its whole turn budget
*after* the coding work is done but before the commit step runs (the
Natedorr/AutoSWE#216 failure: diff complete, only the commit left, ~$96
burned). When a **fix** run ends `error_max_turns`, before emitting `failed`
the handler checks whether the worktree holds committable work **and** the
post-fix test gate is green in that tree:

- **Both true** → the partial run is committed + pushed through the normal
  finalize path and the task still reaches `autoswe:fixed`
  (`[FIX] … max_turns rescue: gate green, committing partial run`).
- **Either false** (no work, or a red gate) → the run fails exactly as before
  (FAILED + `/retry` hint); a red suite is never committed as `fixed`.

Only the fix phase rescues — plan and review are read-only and hold no
committable work to save.

### Resolution Order

For each phase, the harness profile is resolved in this order:

1. **Repo-specific harness**: `repos.json` entry field `{phase}_harness` (e.g. `plan_harness`)
2. **Global harness**: `autoswe.env` key `{PHASE}_HARNESS` (e.g. `PLAN_HARNESS`)
3. **Synthesized default**: `{"backend": "claude_code", "model": <legacy_model>}` — falls back to the existing `{phase}_model` / `{PHASE}_MODEL` resolution so legacy configurations work without `harnesses.json`

Code path: `config.py:resolve_harness()`.

### Example

```json
{
  "claude-opus": {
    "backend": "claude_code",
    "model": "claude-opus-5"
  },
  "claude-sonnet": {
    "backend": "claude_code",
    "model": "claude-sonnet-5"
  },
  "codex-gpt56-terra": {
    "backend": "codex",
    "model": "gpt-5.6-terra",
    "codex_api_key": "${CODEX_API_KEY}"
  }
}
```

Referenced in `repos.json`:
```json
{
  "owner/repo": {
    "provider": "github",
    "pat": "ghp_...",
    "plan_harness": "claude-opus",
    "fix_harness": "codex-gpt56-terra",
    "review_harness": "claude-sonnet"
  }
}
```

Or globally in `autoswe.env`:
```
PLAN_HARNESS=claude-opus
FIX_HARNESS=codex-gpt56-terra
```

### Mixing Backends

Different phases can use different backends. Common patterns:

- **Claude for plan, Codex for fix**: Claude's deeper reasoning for architecture, Codex for execution speed.
- **Codex for plan+fix, Claude for review**: Codex does the work, Claude provides the quality gate.
- **Antigravity Orchestrator for fix, Claude for review**: agy does the work on the dedicated box (per-run `--settings` isolation), Claude provides the quality gate.
- **All Claude**: Full feature set (MCP, AskUserQuestion, plan files).
- **All Codex**: No Claude API dependency, but MCP/AskUserQuestion features degrade gracefully.

```json
{
  "owner/repo": {
    "provider": "github",
    "pat": "ghp_...",
    "plan_harness": "codex-4o",
    "fix_harness": "codex-gpt56-terra",
    "review_harness": "claude-sonnet"
  }
}
```

### Per-profile `env`

Every profile accepts an optional `env` map of extra environment variables,
merged into the backend's child process. This is the hook for passing values
that the backend itself does not model as named fields (e.g. pointing Codex at
a self-hosted OpenAI-compatible endpoint via `OPENAI_API_BASE`).

- **Claude Code** — merged into the SDK `env` option, so the variables reach the
  spawned CLI only (never the poller's own process environment).
- **Codex** — merged into the `codex exec` subprocess environment.
- **pi** — merged into the `pi --mode json` subprocess environment. The named
  `agent_dir` field (`PI_CODING_AGENT_DIR`) and `api_key` field (mapped to the
  provider's documented env var, never passed on argv via `--api-key`) sit
  *below* `env`, so `env` can still override either.
- **antigravity** — merged into the `agy` subprocess environment. The named
  `gemini_api_key` field (`GEMINI_API_KEY`) sits *below* `env`. The per-task
  MCP comment-server `env` block also rides this env (the MCP child inherits
  it — see the antigravity section's env-vs-config rule).

**Precedence** (highest wins):

| Claude Code | Codex | pi | antigravity |
|-------------|-------|----|-------------|
| 1. `spec.env_overrides` (internal) | 1. `spec.env_overrides` (internal) | 1. `spec.env_overrides` (internal) | 1. `spec.env_overrides` (internal) |
| 2. profile `env` | 2. profile `env` | 2. profile `env` | 2. profile `env` |
| 3. backend defaults (e.g. `CLAUDE_CODE_ENABLE_TODO_TOOLS=1`, Anthropic creds) | 3. api-key fields (`OPENAI_API_KEY` / `CODEX_API_KEY`) | 3. named fields (`agent_dir` → `PI_CODING_AGENT_DIR`, `api_key` → provider env var) | 3. named fields (`gemini_api_key` → `GEMINI_API_KEY`) |
| 4. inherited `os.environ` | 4. inherited `os.environ` | 4. inherited `os.environ` | 4. inherited `os.environ` |

So a profile `env` value overrides a backend default but loses to the internal
`env_overrides` seam. `${VAR}` / `${VAR:-default}` expansion is applied to `env`
values at load time, like every other profile string.

```json
{
  "claude-custom": {
    "backend": "claude_code",
    "model": "claude-opus-4-8",
    "env": { "CLAUDE_CODE_ENABLE_TODO_TOOLS": "1" }
  },
  "codex-custom": {
    "backend": "codex",
    "model": "custom-model",
    "env": { "OPENAI_API_BASE": "http://localhost:8080" }
  }
}
```

#### `claude_code` (current default)

Runs the Claude Agent SDK. Supports all capabilities: MCP servers, AskUserQuestion interception, plan file capture, progress streaming, session resume.

**Profile fields:** `backend`, `model`, `cli_path`, `anthropic_base_url`, `anthropic_auth_token`, `anthropic_api_key`, `timeout`, `env`.

`SubprocessCLITransport._find_cli()` prefers the SDK's bundled Claude Code CLI unless `cli_path` is explicitly configured (AutoSWE's `_SanitizingTransport` wraps stdout regardless of which binary is used).

**Task-tracking tools (default opt-in):** the backend sets
`CLAUDE_CODE_ENABLE_TODO_TOOLS=1` on the spawned CLI by default (via the SDK
`env` option). On Agent SDK ≥ 0.2.139 the task-tracking tools
(`TodoWrite`, `TaskCreate`, `TaskGet`, `TaskUpdate`, `TaskList`) are *not*
provided by default on the newer model families (Opus 4.8, Sonnet 5, …); this
opt-in restores them (honored when the CLI is ≥ v2.1.233). They are the
planner/coder's only live feedback — the sticky progress comment renders from
them. The tools also remain listed in the backend's tool lists as
belt-and-braces. A profile `env` entry can override the default (e.g.
`"env": {"CLAUDE_CODE_ENABLE_TODO_TOOLS": "0"}` to disable).

**Capabilities:** `mode`, `mcp`, `can_use_tool`, `plan_permission`, `resume`, `session_fork`, `progress_stream`, `plan_file`, `structured_output`.

**Structured output (issue #159).** When the installed Agent SDK is new enough
for `output_format` (≥ 0.2.137 — the same floor as `fork_session`), a plan or
review run can request a JSON-Schema-validated payload (`RunSpec.output_format`).
The validated data is delivered on `RunResult.structured_output` and the planner
/reviewer prefer it over free-text pattern parsing; when the SDK returned no
validated data (e.g. `error_max_structured_output_retries`), they fall back to
the text-pattern path. On a known-old SDK the option is skipped so the run
degrades to plain text output.

**Retryable subtypes:** `set()` — Claude Code retries on SDK exceptions (`retryable_exceptions()`, backed by the module's `_get_retryable_exceptions()`), not return-value subtypes.

**Retryable exceptions:** `retryable_exceptions()` returns the SDK exception tuple (`asyncio.TimeoutError`, `ProcessError`, `CLIConnectionError`, `ClaudeSDKError` — or just `asyncio.TimeoutError` when the SDK import fails). The runner uses the *resolved backend's* tuple, not a hard-coded one (S6 / issue #169 F-09).

**Bounded Task/TaskOutput frames (issue #357).** The `PostToolUse` hook bounds visible Task/TaskOutput output, and a subprocess transport adapter sanitizes complete raw NDJSON frames before the SDK's buffer guard. Each raw `output`/`result` string is limited to 32 KiB of UTF-8 (including the truncation marker), without splitting a multi-byte character. Identical copies are deduplicated, different copies are bounded independently, and the sanitized frame has a 1 MiB safety ceiling. Raw input buffering is also bounded; an unrepairable or malformed frame raises a controlled `FrameSanitizationError` rather than logging its contents.

The adapter receives the same CLI path, environment, resume/fork options, session position, and `can_use_tool` stdio configuration as the default SDK transport. It does not raise `max_buffer_size` or require an SDK upgrade. SDK buffer/JSON decode failures are normalized to a bounded, retryable `ClaudeSDKError`; retries start a fresh query, never resume the failed iterator, and never return partial success. Exhausted retries continue through the existing planner/coder/reviewer `FAILED` boundaries. SDK builds without the transport seam fail closed with a controlled error.

**CanUseToolShadowedWarning suppression (issue #190).** When a run registers a `can_use_tool` callback, the SDK emits an advisory `CanUseToolShadowedWarning` because the mode-derived tool lists statically shadow it (the fixer's `bypassPermissions` mode auto-approves every tool, and plan/review list whole-tool allow entries). The shadowing is intentional and the advisory is a false positive for the capability autoSWE relies on: the CLI routes user-interaction tools (`AskUserQuestion`) to the callback regardless of allow rules or permission mode, so the AskUserQuestion → pause → `autoswe:waiting` path works even under `bypassPermissions` (verified against CLI 2.1.252; docs/claude-agent-sdk/agent-sdk/permissions.md, "Ask rules"). The backend therefore filters the advisory around the query loop (`_can_use_tool_shadowing_suppressed`, active only when a callback is registered) instead of letting one warning line into `poller.log` per dispatch.

<a id="retry-semantics"></a>
**Retry semantics (fork-on-retry).** The Claude Agent SDK supports
`fork_session` / `resume_session_at` — a `/retry` can *branch* from the last
known-good session into a new session, leaving the original intact so a failed
retry can roll back to it. autoSWE maps the uniform `RunSpec.fork_session` flag
to this:

- **Checkpoint.** `emit()` records the run's `session_id` into the queue's
  `last_good_session_id` on every **non-failed** run that persists a session,
  **and** `last_good_session_backend` with the backend that produced it
  (the resolved phase harness's `backend`, e.g. `claude_code` / `codex`).
  Unlike `session_id`, it is **never cleared on `FAILED`** (the `FAILED` path
  nulls `session_id` so we don't resume a broken session). So the most recent
  good session — and which backend made it — always survives a failure.
- **Fork.** `_run_retry` replays the last substantive command. For a `/fix`
  replay it sets `fork_session=True` **iff** all three hold: the fix backend
  advertises `"session_fork"`, a checkpoint exists (`last_good_session_id` or
  `session_id`), and the checkpoint's recorded backend
  (`last_good_session_backend`) **matches the fix backend**. The last condition
  is the provenance gate: in a mixed per-phase config (e.g. Codex
  `plan_harness` + Claude `fix_harness`) a Codex plan's session id would
  otherwise be handed to the Claude SDK, which cannot resolve a foreign-backend
  session — so a mismatch (or a missing tag) falls back to a fresh session.
  `coder.run_fix` then resumes from `last_good_session_id` (not `session_id`,
  which is `None` after a failure) with `fork_session=True`, so the SDK opens
  a **new** session whose id becomes the new `session_id` while the original
  checkpoint stays resumable. With no usable checkpoint yet (first-ever
  failure) there is nothing to fork from → a fresh session.
- **Auto-restore.** Because the fork never mutates the original and a failed
  forked retry leaves `last_good_session_id` untouched, a repeated `/retry`
  keeps forking from the same good checkpoint until one succeeds — rollback is
  automatic and zero-effort.
- **SDK floor.** `fork_session` requires Agent SDK ≥ 0.2.137. The backend reads
  the installed distribution version and, on an older SDK, logs a warning and
  degrades to a plain in-place `resume` instead of passing an unknown option.
  The capability is still advertised; the guard is the runtime safety net.
- **Follow-up (out of scope here).** `resume_session_at` branches from an
  *earlier message*, not the whole session. That needs per-message
  "known-good" bookkeeping the queue schema does not track yet, so only
  fork-from-whole-session is wired now; the `"session_fork"` capability covers
  both.

**System prompt:** runs with the `claude_code` system-prompt preset
(`system_prompt={"type": "preset", "preset": "claude_code"}`), set in
`ClaudeCodeBackend`'s `options_kwargs` for every run. Without it the Agent SDK
falls back to a minimal prompt that covers tool calling but omits the preset's
tool-usage guidance, security/safety instructions, and working-directory /
environment context — all of which the plan/fix/review workflow implicitly
assumes. The **bare** preset is intentionally used (no `append`, no
`exclude_dynamic_sections`). Cache note: the preset embeds per-worktree context
(cwd, git status, platform) in the system prompt, so each fresh per-issue
worktree misses the prompt-cache prefix. Setting
`exclude_dynamic_sections: True` would make the system prompt static and let
consecutive issues share the cache prefix, at the cost of moving that context
into the first user message (marginally less authoritative). That lever is
deferred to a follow-up and is not enabled here.

**Repo content loading (MCP / hooks / skills).** The backend passes autoSWE's injected `mcp_servers` (the comment servers built by `autoswe/harness/mcp_config.py`) to `ClaudeAgentOptions` but leaves `strict_mcp_config` and `setting_sources` at their SDK defaults (`False` / all sources). The practical effect: inside a target repo's worktree, the SDK **also loads** the repo's `.mcp.json` servers, `.claude/settings.json` hooks, and `.claude/` skills/agents/commands — alongside autoSWE's own servers. This is by design (autoSWE runs on a dedicated, isolated machine; see [safeguards.md](safeguards.md#repo-supplied-mcp-servers-hooks-skills-and-tools-load-by-design)). autoSWE's injected servers are programmatic and therefore highest-precedence — a repo cannot shadow `autoswe_comment` / `autoswe_inline_comment`. No per-repo opt-out is currently exposed; if ever needed it would be `strict_mcp_config=True` + `setting_sources` without `"project"`.

#### `codex` (Phase 4)

Shells out to `codex exec --json`. Maps `RunSpec` to Codex flags (`--model`, `-C`, `--output-last-message`, and — when enabled by the `bypass_approvals` profile flag, default on — `--dangerously-bypass-approvals-and-sandbox`). Parses the JSONL event stream into a `RunResult`, sourcing `RunResult.text` from the assistant's final message written via `--output-last-message` (falling back to the accumulated JSONL `agent_message` chunks when the file is absent or empty).

**Item/event types parsed** (issue #118): the current CLI emits `thread.started`, `turn.started`/`completed`/`failed`, and `item.*`/`turn.plan.updated` events. Item types handled: `agent_message`/`agentMessage` (primary `RunResult.text` source), `plan` (authoritative text → `RunResult.plan_text`), `reasoning`, `command_execution`, `file_change`, `mcp_tool_call`, `web_search` (progress only). `turn.plan.updated` and plan/reasoning deltas render as live progress. The parser normalizes names defensively so both snake_case and camelCase item types, and both dot/slash event spellings, are accepted regardless of CLI version. The legacy `todo_list`/`summary_output` items and the `item.delta`/`item.updated` events no longer exist in the current CLI and are no longer emitted.

**Requirements:** `codex` CLI on PATH (`npm i -g @openai/codex`). API key via `codex_api_key`, `openai_api_key`, or environment variable. For local providers (Ollama), configure via `~/.codex/config.toml` — no API key needed.

**Profile fields:**
- `backend`: `"codex"` (required)
- `model`: **required** Codex model ID (e.g. `"gpt-5.6-sol"`, `"gpt-5.6-terra"`, `"gpt-5.6-luna"`, `"gpt-5.5"`, `"qwen3.6:27b"` for Ollama). There is no built-in default — a missing `model` fails resolution with a `ValueError`
- `codex_api_key` or `openai_api_key`: API key for the provider (optional for local providers)
- `timeout`: Override the default timeout (optional)
- `env`: Extra environment variables (a `{key: value}` map) merged into the `codex exec` subprocess (optional). User values win over the api-key fields; see [Per-profile `env`](#per-profile-env)
- `bypass_approvals`: Explicit switch (boolean, **default `true`**) for the `--dangerously-bypass-approvals-and-sandbox` flag. autoSWE's intended deployment is a dedicated, isolated machine, so the default grants full write + network access to every phase. Set it to `false` on a shared host to drop the flag. Precedence: this profile field → `CODEX_BYPASS_APPROVALS_AND_SANDBOX` env var → default `true`. The env var is parsed case-insensitively; `"1"`/`"true"`/`"yes"`/`"on"` (surrounding whitespace ignored) are truthy, anything else is falsy.

**Capabilities (Phase 4, core run only):** `resume`, `progress_stream`.

**No `mode` (issue #166).** Codex does NOT advertise the `mode` capability: it accepts `RunSpec.mode` for contract parity but performs no read-only enforcement (no `--sandbox` mapping, no per-tool gating). A plan or review phase that resolves to a Codex profile therefore has no sandbox, no tool allowlist, and no Bash file-mutation guard. Handlers detect this via `has_read_only_enforcement` (no `mode` AND no `can_use_tool`) and **loudly degrade** — a prominent warning log — then rely on the post-run `ensure_worktree_unchanged` backstop (see [Sandbox / bypass policy](#codex-phase-4)) to roll back any edits the agent made. The same gap also disables the WAITING flow on Codex: AskUserQuestion interception lives entirely in the `can_use_tool` callback, so a Codex plan session can never ask the user a question.

**Capabilities (not yet supported):** `mode` (no read-only enforcement — see [No `mode`](#codex-phase-4) above), `mcp` (no MCP comment posting), `can_use_tool` (no per-tool gating), `plan_permission` (no dedicated plan mode), `session_fork` (no fork primitive), `structured_output` (Codex has no JSON-Schema-validated structured output, so `RunSpec.output_format` is ignored and the planner/reviewer fall back to their text-pattern paths). Handlers degrade gracefully when these are unavailable — e.g. the planner falls back to text parsing instead of MCP plan posting, and a plan/review phase without read-only enforcement loudly degrades and rolls back edits post-run (issue #166).

**Retry semantics (resume-in-place or fresh — no fork).** `codex exec resume
<id>` *continues* the existing session in place; Codex has no fork primitive
(analogous to the Claude SDK's `fork_session`). So a Codex `/retry` either
resumes the same session (mutating it) or starts a fresh one — it cannot
branch from a checkpoint while leaving the original intact. The backend does
not advertise `"session_fork"`, so `_run_retry`'s capability gate leaves
`fork_session` off and `RunSpec.fork_session` is ignored. See
[harnesses.md#retry-semantics](#retry-semantics) for the Claude fork-on-retry
contrast.

**Retryable subtypes:** `{"error", "killed"}` — Codex failure is mostly return-value-driven (non-zero exit or `turn.failed`). The runner inspects `RunResult.subtype` and retries when `AGENT_RETRY_ON_FAILURE > 0`. Override with `AGENT_RETRY_ON_SUBTYPE`. **Retryable exceptions:** `retryable_exceptions()` returns `(asyncio.TimeoutError, OSError)` — transport-level failures that surface as exceptions rather than a `subtype`.

**Sandbox / bypass policy (issue #129):** the Codex backend does **not** map `RunSpec.mode` to a `--sandbox` value. It previously did (`plan`/`read_only` → `--sandbox read-only`, `read_write` → `--sandbox workspace-write`), but that was dead weight — the `--dangerously-bypass-approvals-and-sandbox` flag was appended unconditionally and neutralized whatever `--sandbox` was set, so plan/review runs got full access regardless of the mapping. The mapping and the `--sandbox` emission have been removed; the emitted flag set now matches the documented intent. `RunSpec.mode` is still accepted (contract parity with `claude_code`) but has no effect on the Codex CLI flags.

Access is instead controlled by a single explicit switch, `bypass_approvals` (profile field, **default `true`**):

- **Default (`true`)** — every run (fresh and resume) emits `--dangerously-bypass-approvals-and-sandbox`: full write + network, no approvals. This is the "dedicated isolated machine" posture autoSWE targets (see [safeguards.md](safeguards.md#deployment-model-the-first-safeguard)); the Codex docs' safety tip reserves bypass for exactly that.
- **`false`** — the flag is omitted. Codex then applies its default sandbox/approval policy (workspace-write / on-request) from `~/.codex/config.toml`. Use this on a shared host where you don't want unconditional full access.

**Command mapping:**
- Fresh run: `codex exec --json [--dangerously-bypass-approvals-and-sandbox] --model <model> -C <cwd> --output-last-message <tmp> -- <prompt>` (session persisted; the bypass flag is present when `bypass_approvals` is on; no `--sandbox` — see [Sandbox / bypass policy](#codex-phase-4) above)
- Resume: `codex exec resume <session_id> --json [--dangerously-bypass-approvals-and-sandbox] --model <model> --output-last-message <tmp>` (subprocess cwd set to worktree, as `-C` is unsupported by `codex exec resume`; `--sandbox` is not supported by `codex exec resume` at all)

**Final-message capture (`--output-last-message`, issue #128).** Each run allocates a private temp file (`mkstemp`) and passes it as `--output-last-message`, which Codex writes the assistant's final message to. After the subprocess exits, that file is read back as the authoritative `RunResult.text` — more robust than assembling `agent_message` chunks from the JSONL stream, which is fragile across item-type renames. If the file is absent or whitespace-only (older CLI, a run that failed or was killed before emitting a final message), the backend falls back to the accumulated chunks, preserving the original behavior. The temp file is always cleaned up (including the timeout/kill path).

**Known limitations:**
- ``RunSpec.max_turns`` is **not honored** — Codex `exec` exposes no turn cap (the old `agent.max_turns` config key was removed; live-verified on codex-cli 0.150.1, where `-c agent.max_turns=N` is rejected under `--strict-config` and silently ignored otherwise). The effective anti-runaway guard is the wall-clock timeout (`timeout` profile field / `AGENT_TIMEOUT`).
- **Timeout kill is a process-tree kill (issue #327):** the subprocess is spawned with `start_new_session=True` (POSIX) so it leads its own process group; on timeout the shared `autoswe/harness/backends/_proc_kill.py::kill_tree` reaches the whole tree — `os.killpg` SIGTERM, then SIGKILL after a 5 s grace. On Windows `taskkill /T /F /PID` walks the child tree and, if taskkill fails or is unavailable, the direct child is still terminated after the grace so the caller's `wait()` cannot hang (a bare `process.kill()` would orphan the CLI's children — and under the `cmd /c` npm shim, the real node process).
- **No system-prompt knob (asymmetry with `claude_code`):** Codex always uses its built-in system prompt; there is no equivalent of Claude Code's `claude_code` preset to select. The nearest levers (`AGENTS.md`, rules) are intentionally disabled via `--ignore-rules` / `--ignore-user-config` for reproducibility, so autoSWE cannot steer the Codex system prompt the way it can for Claude.
- **No read-only enforcement for plan/review (issue #166):** because Codex does not advertise `mode` (and has no `can_use_tool`), a plan or review phase running on a Codex profile has no sandbox/allowlist/Bash guard. The planner and reviewer detect this via `has_read_only_enforcement`, log a prominent warning, and then call `ensure_worktree_unchanged` after the run, which reverts any worktree changes the agent made (`git status --porcelain` dirty check + `git reset --hard <head_before>` + `git clean -fd`). This backstop catches the "agent edited but did not commit" case that the old HEAD-only compare missed. It does not prevent the agent from writing mid-run — it only guarantees the worktree is clean when the next phase starts.
- ``cost_usd`` is an **estimate** from a maintained price table (`codex_pricing.py`). Returns ``None`` for unknown models — never guesses.
- ``plan_file_path`` is always ``None`` — Codex doesn't write a native plan file (Claude Code's `~/.claude/plans/` is reached via `claude_code.plan_file_dir()`; Codex has no equivalent).
- ``plan_posted`` / ``question_posted`` are always ``False`` — no MCP comment posting yet.
- **Large JSONL line handling (issue #251).** The subprocess is spawned with a StreamReader ``limit=_MAX_STREAM_BYTES + 1`` (16 MiB + 1) so that either pipe can hold a legitimately large single JSONL line — the asyncio default is only 64 KiB. If a line still exceeds that limit, ``readline()`` raises ``ValueError``; the backend catches it, flags the turn failed, and drains the rest of stdout, so the run surfaces as ``subtype="error"`` instead of the uncaught exception propagating out of the runner and crashing the poller.
- Duration is tracked via ``time.monotonic()`` locally.

#### `pi`

Shells out to `pi --mode json` (the pi CLI subprocess — the official SDK is
TypeScript-only, so the CLI is the transport, the same shape as Codex). Maps
`RunSpec` to pi flags (`--model`, `--provider`, `--thinking`, a mode-derived
`--tools` allowlist, `--exclude-tools`, `--approve`, and the
session flags below) and parses the JSON event stream (one JSON object per line
on stdout) into a `RunResult`. `RunResult.text` is sourced from the last
assistant `message_end`'s text blocks (falling back to the accumulated
`text_delta` chunks — keyed by `contentIndex` — when a run is killed before
`message_end`).

**Requirements:** `pi` CLI on PATH (`npm i -g @earendil-works/pi-coding-agent`).
The provider/model/API key come from the `provider`, `model`, and `api_key`
profile fields (the key is injected via the provider's documented environment
variable, never passed via `--api-key` on argv; for local providers such as
Ollama, configure the model via `~/.pi/agent/models.json` and no key is needed).

**Profile fields:**
- `backend`: `"pi"` (required)
- `model`: **required** model id or `provider/model` pattern (e.g. `"claude-sonnet-4-5"`, `"anthropic/claude-opus-4-8"`, `"gpt-5.6-sol"`, `"qwen3.6:27b"` for Ollama). There is no built-in default — a missing `model` fails resolution with a `ValueError` (pi would otherwise silently pick a settings default, unacceptable for reproducibility)
- `provider`: Model provider (e.g. `"anthropic"`, `"openai"`, `"ollama"`) — emits `--provider`
- `api_key`: API key, injected into the subprocess via the provider's documented environment variable (never emitted via `--api-key` on argv). Sits below profile `env` in precedence. Unknown/custom providers raise `ValueError` — configure their env var via profile `env` instead
- `thinking`: Reasoning effort level — emits `--thinking`. Because available levels vary by provider and model, AutoSWE does not hardcode a default in `pi.py`; for review profiles where supported, configuring `"thinking": "medium"` (and/or setting `thinkingBudgets` in `<agent_dir>/settings.json`) helps prevent runaway thinking token volume on `pi --mode json` (each streamed token emits a full JSON envelope with `usage` + `cost`).
- `agent_dir`: pi config directory (maps to the `PI_CODING_AGENT_DIR` env var; default `~/.pi/agent`). Sits below profile `env` in precedence
- `session_dir`: pi session storage directory — emits `--session-dir` (overrides `PI_CODING_AGENT_SESSION_DIR`)
- `approve_project`: Trust the project (boolean, **default `true`**). Non-interactive pi modes ignore project-local resources unless `--approve` is passed; the dedicated-machine posture is to trust. Set it to `false` on a shared host to drop the flag
- `system_prompt` / `append_system_prompt`: replace / append to pi's system prompt (`--system-prompt` / `--append-system-prompt`) — a knob Codex lacks
- `timeout`: Override the default timeout (optional)
- `cli_path`: Path to the pi binary (optional; otherwise resolved via `shutil.which("pi")`, with a Windows `.cmd`/`.bat` shim invoked through `cmd /c`)
- `env`: Extra environment variables (a `{key: value}` map) merged into the `pi --mode json` subprocess (optional). User values win over the named fields (e.g. `PI_CODING_AGENT_DIR` from `agent_dir`); see [Per-profile `env`](#per-profile-env)

**Capabilities:** `mode`, `mcp`, `resume`, `session_fork`, `progress_stream`.

**MCP comment posting via the pi-mcp-adapter.** When a run's `spec.mcp_servers`
names the `autoswe_comment` server, pi reaches it through the third-party
`pi-mcp-adapter` (the pi-native MCP extension; see
[spike-pi-mcp.md](spike-pi-mcp.md) for the live-run record this section rests
on). The mechanism:

- **Agent-dir `mcp.json`, not a worktree `.mcp.json`.** `PiBackend` writes the
  `autoswe_comment` server into `<agent dir>/mcp.json` (the `agent_dir` profile
  field; `autoswe/harness/mcp_config.py:build_pi_mcp_json()` builds the dict,
  `pi.py:_write_pi_mcp_json` merges it in). A `.mcp.json` in the target
  worktree would pollute the repo under test and trip project trust. The merge
  is entry-scoped: autoSWE owns only its `autoswe_comment` server entry and its
  own top-level `settings` (`freezeDirectTools`, `sampling: false`,
  `elicitation: false`) — other servers/settings an operator left in a shared
  agent dir are preserved.
- **The `--tools` allowlist gains the three direct names for every mode.**
  With `toolPrefix: "mcp"` the adapter surfaces the direct tools as
  `mcp__autoswe_comment_post_plan` / `_post_question` / `_update_progress`.
  pi's `--tools` is a *hard* allowlist — an MCP tool not listed is not in the
  model's tool set at all — so `_tools_for_spec` appends all three names to the
  mode-derived allowlist (a `plan`/`read_only` run still needs them even
  though its base set is read-only).
- **Stream parsing.** `tool_execution_start` events are classified by
  `pi.py:_classify_mcp_comment_call` into the same three tools across the
  shapes the adapter can emit: the **direct** name (`toolName` is
  `mcp__autoswe_comment_<tool>`, `args` carries `body`), the **generic `mcp`
  proxy** (`toolName: "mcp"`, `args: {tool, args: {body}}`), and the
  **`mcp__autoswe_comment` namespace proxy** (bare namespace `toolName`, same
  `{tool, args}` shape). `post_plan` → `RunResult.plan_posted` (and the
  `body` argument → `RunResult.plan_posted_body`, so the planner can re-push
  the normalized plan to the sticky comment after the run — issue #241),
  `post_question` → `question_posted`, `update_progress` → progress callback.
  Parsing the two proxy shapes is a deliberate fallback: on a *cold* MCP cache
  (no `autoswe_comment` entry in `<agent dir>/mcp-cache.json`) the adapter
  serves the proxy shapes instead of the direct tools, so plan/question
  detection keeps working instead of silently reverting to `<AUTOSWE_PLAN>`
  tag-scraping. Because the `mcp` capability is advertised,
  `planner.py`'s `has_mcp` branch (`autoswe/harness/planner.py:104`) turns on
  for pi.

**The env-vs-config-hash rule (spells out what goes where — it silently
regresses otherwise).** The agent-dir `mcp.json` is matched/hashed by the
adapter, and its `command`/`args`/`cwd`/`env` values are stable for the whole
host (the resolved Python path, the autoSWE checkout root as `cwd`) — the file
only ever carries values that do **not** change between issues, so rewriting
it is idempotent and it is written once per host. The *per-task* values the
server needs (the comment id, owner/repo, issue number, PAT, provider — the
server's `env` block built by `mcp_config.build_mcp_comment_server`) must
**not** go into that file: they would change the file every issue (and a
changed config re-triggers the adapter's hash/match cycle). Instead
`PiBackend` merges that `env` block into the **`pi --mode json` subprocess env**
(`pi.py:_run_async`), and the adapter's `resolveEnv` seeds the MCP server
child from pi's process env — so the per-task vars reach the server without
the config file ever changing. If this ever regresses (per-task values baked
into `mcp.json`, or the env block not merged into the subprocess env), the
server starts with empty/`None` identity vars and comment posting fails or
posts to the wrong thread, with no error in the pi stream — check
`_write_pi_mcp_json` / `build_pi_mcp_json` (stable values only) and the
`server_env` merge in `_run_async` when touching this path.

**Cold-start warm-up.** A brand-new agent dir has no `mcp-cache.json` entry, so
the first real run uses the proxy shapes. `pi.py:warm_up_mcp_cache` (driven by
`pi_warmup_targets` over the harnesses.json profiles that pair `backend: pi`
with an `agent_dir`) stages the `mcp.json` and runs pi once against a trivial
prompt with the comment server named — the adapter connects at startup and
writes the cache entry. `PiBackend` also logs a loud
`[WARN][PI] cold MCP cache` preflight when the cache lacks a usable
`autoswe_comment` entry, naming the run that will fall back.

**Real read-only enforcement (the big difference from Codex).** pi *does*
advertise the `mode` capability: a tool **allowlist** (`--tools`) over the
built-in tools is derived from `RunSpec.mode`, so a plan/review phase is
restricted at the CLI level. Because `mode` is advertised,
`has_read_only_enforcement` is `True` — plan/review keep their read-only
guarantees instead of loudly degrading and relying on the post-run
`ensure_worktree_unchanged` rollback backstop Codex needs (see [No
`mode`](#codex-phase-4)). `ask_question` is always excluded from every run
(appended to `--exclude-tools` unconditionally) because there is no per-tool
approval callback in `--mode json` — a non-interactive run could otherwise block
on it indefinitely.

**Mode → tools mapping:**

| `RunSpec.mode` | `--tools` allowlist |
|---|---|
| `plan` / `read_only` | `read,grep,find,ls` (the documented read-only recipe) |
| `read_write` | `read,bash,edit,write,grep,find,ls` (+ `powershell` on a Windows host) |
| *(unset)* | the `read_write` set (a `/fix` run is a full-work phase) |

`spec.extra_tools` appends to the allowlist; `spec.disallowed_tools_override`
adds to the `--exclude-tools` denylist.

**Capabilities (not yet supported):** `can_use_tool` (no per-tool runtime
callback), `plan_permission` (no dedicated plan mode), `plan_file` (no native
plan file — the planner's `~/.claude/plans` filesystem-scan fallback stays
skipped), `structured_output` (pi has no JSON-Schema-validated output, so
`RunSpec.output_format` is ignored and the planner/reviewer fall back to their
text-pattern paths). The same gap disables the WAITING flow: AskUserQuestion
interception lives entirely in the `can_use_tool` callback, so a pi plan session
can never ask the user a question. Handlers degrade gracefully when these are
unavailable.

**Retry semantics (fork — unlike Codex's resume-in-place).** pi *does* have a
fork primitive: `--fork <id> --session-id <new>`. So a pi `/retry` can *branch*
from the last known-good session into a **new** session, leaving the original
intact for rollback — the same fork-on-retry behavior as Claude Code (see
[harnesses.md#retry-semantics](#retry-semantics)), and unlike Codex, which
only resumes in place or starts fresh (it does not advertise
`"session_fork"`). The backend advertises `"session_fork"`, so when
`_run_retry`'s capability gate + checkpoint provenance gate pass
(`last_good_session_backend` matches `pi`), `RunSpec.fork_session` is set and
pi forks from the checkpoint; the forked run's new session id becomes the new
`session_id` while the original checkpoint stays resumable. Because pi forks
from an *exact* session id (not an earlier message), the "branch from a
known-good message" follow-up is not applicable here.

**Command mapping:**
- Fresh run: `pi --mode json [--model <model>] [--provider <p>] [--thinking <lvl>] --tools <derived> [--exclude-tools ask_question,...] [--approve] [--system-prompt <t>] [--append-system-prompt <t>] [--session-dir <d>] --session-id <uuid4> -- <prompt>` (subprocess `cwd` set to the worktree — pi has no `-C`)
- Resume: same, with `--session <spec.resume>` in place of `--session-id`
- Fork: same, with `--fork <spec.resume> --session-id <new uuid4>` (only when `spec.fork_session` and `spec.resume` are both set)

**Session identity.** pi is pinned to an exact session id (`--session-id` for
fresh/fork, `--session` for resume). The accumulator is **pre-seeded** with the
id the backend passes, so even if the process dies before emitting the `session`
header, `RunResult.session_id` is the id requested — strictly better than
Codex's parse-only path, which returns `None` in that case. If the header does
arrive with a *different* id, the header wins (it reflects the session pi
really used) and the mismatch is logged.

**Retryable subtypes:** `{"error", "killed"}` — pi failure is return-value-driven
(rc 0 with an in-stream error → `error`; negative rc / signal-killed → `killed`).
The runner inspects `RunResult.subtype` and retries when `AGENT_RETRY_ON_FAILURE > 0`.
Override with `AGENT_RETRY_ON_SUBTYPE`. **Retryable exceptions:**
`retryable_exceptions()` returns `(asyncio.TimeoutError, OSError)` —
transport-level failures that surface as exceptions rather than a `subtype`
(pi has no SDK; its failure surface is the subprocess boundary, same as Codex).

**Cost is reported, not estimated.** `cost_usd` is sourced from the stream's
`usage.cost.total` (USD, provider-reported) — the latest value carried on any
event with a usage block, finalized by the last `message_end` / `agent_end`.
There is no price table analogous to `codex_pricing.py`.

**Known limitations:**
- `RunSpec.max_turns` is **not honored** — pi has no turn cap (the guard is the wall-clock timeout, `timeout` profile field / `AGENT_TIMEOUT`).
- **Timeout kill is a process-tree kill (issue #327):** the subprocess is spawned with `start_new_session=True` (POSIX) so it leads its own process group; on timeout the shared `autoswe/harness/backends/_proc_kill.py::kill_tree` reaches the whole tree — `os.killpg` SIGTERM, then SIGKILL after a 5 s grace. On Windows `taskkill /T /F /PID` walks the child tree — essential there because the npm install runs the real node process under a `cmd /c` shim, which a bare `process.kill()` would orphan; if taskkill fails or is unavailable the direct child is still terminated after the grace so the caller's `wait()` cannot hang.
- **An `isError` tool result does NOT flip the run to `error`.** A tool-result event with `isError: true` is a *non-terminal* signal: pi catches the tool failure, reports it to the LLM, and continues (`docs/pi/extensions.md` — "the thrown error is caught, reported to the LLM with `isError: true`, and execution continues"). The agent normally recovers, so a clean rc-0 run that emitted a valid final `message_end` is `"success"` even if a mid-run tool had a nonzero exit — a transient `grep`-matched-nothing or a `pytest` the agent then fixed does not discard the run's real, verified work. The failure is logged for the operator but does not set the run's error flag. Whether the fix actually landed is decided downstream (the `committed` flag from `commit_and_push` + the post-fix test gate), not by a mid-run tool exit code. Genuine process-level failures — `extension_error` events, `error` events, and stream overflow — still set the flag and sink the run to `error`. (Revised: the earlier "any isError flips to error" behavior mislabeled recovered runs as failed, surfacing as a live E2E where a completed docstring fix with a passing test suite was reported `subtype=error` and never committed.)
- **No AskUserQuestion / structured output** (see the "Capabilities (not yet supported)" bullet above) — plan/review keep their read-only guarantee via the tool allowlist, but structured verdicts fall back to the text-pattern paths.
- ``plan_file_path`` is always ``None`` — pi doesn't write a native plan file (the planner's `~/.claude/plans/` scan stays skipped; the `plan_file` capability is not advertised).
- ``plan_posted`` / ``question_posted`` are set from the `autoswe_comment` MCP `tool_execution_start` events when a run names that server (direct or proxy shapes — see the "MCP comment posting via the pi-mcp-adapter" section above); they stay ``False`` otherwise.
- **Question-terminal precedence (issue #230):** once `post_question` is observed in a run, any later `post_plan` in the *same* run is ignored (``plan_posted`` stays ``False``), keeping `question_posted` authoritative. This mirrors the planner's question>plan check so a plan model that continues past its own question and self-posts a plan cannot flip the run back to "posted a plan."
- **Large JSON line handling (issue #251).** The subprocess (and the MCP warm-up) is spawned with a StreamReader ``limit=_MAX_STREAM_BYTES + 1`` (16 MiB + 1) so that either pipe can hold a legitimately large single JSON line — the asyncio default is only 64 KiB. If a line still exceeds that limit, ``readline()`` raises ``ValueError``; the backend catches it, sets the run's error flag, and drains the rest of stdout, so the run surfaces as ``subtype="error"`` instead of the uncaught exception propagating out of the runner and crashing the poller.
- Duration is tracked via ``time.monotonic()`` locally.

#### `antigravity`

Two transports exist; the Phase 0 spike picked the headless CLI as the core, with the
Python SDK deferred to Phase 7:

- **Headless CLI (chosen core transport)** — `agy --print=…` (print mode) with
  `--input-format stream-json` / `--output-format stream-json` for machine-readable
  streams: the same pi/codex-style subprocess shape. Verified end-to-end in
  [spike-antigravity.md](spike-antigravity.md) (T1–T14, P1–P5, M1–M5) against committed fixtures in
  `tests/fixtures/antigravity/`; BYOK auth (no Google login) via the vendored bridge
  `scripts/agy-gemini-proxy.py`.
- **Python SDK (deferred, Phase 7)** — `pip install google-antigravity`,
  `from google.antigravity import Agent, LocalOpenAIAgentConfig`, async `agent.chat()`.
  The unique reason to go here: `pre_tool_call_decide` is the only non-Claude
  `can_use_tool` analogue (AskUserQuestion → `autoswe:waiting`). It also offers
  `BuiltinTools` allowlists and first-class MCP config, and `LocalOpenAIAgentConfig`
  talks the OpenAI wire directly (no bridge), but it spawns its own harness binary
  underneath, so it buys no process-model advantage.

Canonical reference: `docs/antigravity/` (mirror of antigravity.google docs, raw `.md`
endpoints — see its README for the ToC and refresh commands). Start with
`cli-headless.md`, `cli-reference.md`, then `sdk-overview.md`, `sdk-tools.md`, `sdk-mcp.md`.

**Implementation plan:** `docs/autoswe/PLAN-antigravity-backend/` (README + Phases 0–7,
proposed 2026-11-18; Phases 0–5 complete — Phase 5 MCP comment posting is issue #322).

**Resolved by the Phase 0 spike** (go/no-go table in `spike-antigravity.md`):
headless print mode **does** emit a usable streaming protocol — `init →
step_update* → result` NDJSON, confirmed in every committed fixture
(`tests/fixtures/antigravity/`); CLI resume **works** headless (`--conversation`,
same `conversation_id` across runs — T7; SDK resume deferred to Phase 7);
`cost_usd` is **`None`** on the BYOK bridge path (the bridge reports no usage, and
there are no Google credits to map — never estimate, same rule as pi); stdin
single-turn transport, per-run `--settings` read-only isolation, and MCP
eager-tool naming + env inheritance are all **GO**.

**Requirements:** the `agy` CLI, installed user-level (it self-updates — the
repo's update scripts never touch it). First use must be interactive once to
authenticate: `setup.sh` / `setup.ps1` detect any `backend: antigravity`
profile, print `agy --version`, and emit the "run `agy` interactively once to
authenticate" hint. The pinned CLI floor is `MIN_AGY_VERSION = "1.5.11"` (the
Phase 0 spike-validated version; `agy --version` prints exactly one line) —
below it the backend logs `[WARN][ANTIGRAVITY] … below the pinned floor …`
once per process and the run proceeds; `tests/test_agy_cli_version.py`
enforces the floor with the usual skip semantics (no `agy` on the box →
skip). No MCP cold-start warm-up is needed (unlike pi): eager registration
makes the comment tools first-class stream steps from the very first run.
The CLI lives off the default non-login PATH (e.g. `~/.local/bin/agy`), so a
profile must set an absolute `cli_path` — `shutil.which("agy")` fails under
cron. BYOK key via `gemini_api_key` → `GEMINI_API_KEY`.

**Profile fields:**
- `backend`: `"antigravity"` (required)
- `model`: **required** `agy models` slug (e.g. `"gemini-4-neon-high"`, `"gemini-3.8-flash-medium"`, `"Orchestrator (Neon)"`). There is no built-in default — a missing `model` fails resolution with a `ValueError` (omitting `--model` would let agy fall back to the account's last-selected model, unacceptable for reproducibility)
- `effort`: reasoning effort — emits `--effort`; validated against `low`/`medium`/`high`/`xhigh`/`max` at load (typo fails fast); per-model acceptance is enforced by the CLI, and **Orchestrator models ignore `effort`**
- `agent`: agent name — emits `--agent`
- `cli_path`: **absolute on the box** (e.g. `~/.local/bin/agy`) — `agy` is not on the default non-login PATH, so `shutil.which("agy")` fails under cron; an unresolvable executable raises `RuntimeError` (outside retry)
- `gemini_api_key`: API key (sets `GEMINI_API_KEY` on the subprocess; the resolved key is redacted from logs)
- `skip_permissions`: boolean, **default `true`** — emits `--dangerously-skip-permissions` on `read_write` runs only (read-only phases never get it)
- `sandbox`: boolean, **default `false`** — emits `--sandbox` (spike P4: the deny rules already block on Linux; opt-in only)
- `log_dir`: emits `--log-file <log_dir>/<run uuid>.log` (the conversation id is unknown pre-run; `init`/`result` carry the mapping)
- `config_home`: optional home for the `<config_home>/base-settings.json` layer only; default `<AUTOSWE_DIR>/agy-home/<sanitized model>`
- `timeout`: Override the default timeout (optional)
- `max_turns`: accepted (contract parity) but a **documented no-op** — agy has no turn cap; the guard is the wall-clock timeout
- `env`: Extra environment variables (a `{key: value}` map) merged into the `agy` subprocess (optional). User values win over the named fields (e.g. `GEMINI_API_KEY` from `gemini_api_key`); see [Per-profile `env`](#per-profile-env)
- **No `system_prompt` field, deliberately** — the agy CLI exposes no system-prompt flag; steering happens through the prompt templates (as with Codex) and the repo's `.agents/` rules load by design

**Capabilities:** `mode`, `mcp`, `resume`, `progress_stream`, `structured_output`.
Not advertised: `session_fork` (no primitive), `can_use_tool`, `plan_file`.

**Real read-only enforcement (Phase 4, issue #321 — `mode` is advertised, so
plan/review do NOT loudly degrade).** Unlike Codex ([No
`mode`](#codex-phase-4)) — which accepts `RunSpec.mode` but enforces nothing —
antigravity enforces read-only at the CLI level, so
`has_read_only_enforcement` is `True` for an agy profile and the planner and
reviewer keep their read-only guarantees; `ensure_worktree_unchanged` stays
only as the backstop it always was. Two facts shape the mechanism:

- **`--mode plan` is advisory only** (spike P1 FAIL — the agent can keep
  writing; live re-confirm 2026-11-20: the CLI itself warns `--mode plan has
  no effect while slash command expansion is disabled`, and autoSWE always
  passes `--disable-slash-commands` (T11 mandatory), so on the agy profile
  the flag is provably inert belt — the staged deny rules are the ONLY
  enforcement layer). It is still passed on `plan` runs as intent, but it is
  never the security boundary. The same live check confirmed the §4.4
  self-check's expected attestation spelling on the real binary
  (`init.permission_mode == "request-review"` under `--mode plan` + staged
  `--settings`), so the fail-closed path does not misfire.
- **The lever is `--settings <path>`** — a live-binary flag (absent from the
  mirrored docs) meaning "settings for this session only, never saved".
  `antigravity.py:_stage_run_config` (the ONE seam) stages a throwaway
  `settings.json` in a private `mkdtemp` dir per run — profile
  `base-settings.json` (or `{}`) merged with the mode-derived
  `permissions.deny`/`allow` block — passes `--settings <path>` in argv, and
  deletes the run dir in a `finally` (success, failure, kill and cancel all
  reclaim it). The host-global `~/.gemini/antigravity-cli/settings.json` is
  **never** written: it is shared, so per-run writes there would race a
  concurrent `/fix` under `MAX_CONCURRENT > 1` and leak a lockdown on crash.
  Distinct temp dirs make concurrent runs race-free by construction.
- **`--settings` LAYERS over the host-global file — it never replaces it**
  (live-verified on the dedicated box: an isolated `HOME` whose global
  settings carried only the model-provider config resolved that custom model
  normally under a `--settings` file containing *only* a permissions block —
  consistent with the flag text "for this session only, never saved").
  Consequently `config_home/base-settings.json` is an **optional per-profile
  override layer, not a required seed**: a fresh install with no such file
  loses nothing — `/plan` and `/fix` keep whatever the unsandboxed CLI has
  (`useG1Credits`, `modelProvider`/custom models, …). Author it only to
  override host config for one profile or to park per-profile state (the
  Phase 5 MCP registration). Do **not** auto-copy the host-global file into
  `config_home` — under layering that buys nothing and would freeze a stale
  snapshot the host later changes.

**Mode → permissions mapping (deny targets are directory prefixes WITH a
trailing slash — globs silently do NOT match, spike P2):**

| `RunSpec.mode` | `permissions.deny` | `permissions.allow` |
|---|---|---|
| `plan` / `read_only` | every mutating tool (`write_file`/`replace_file_content`/`multi_replace_file_content`/`sed_file`/`notebook_edit`) against the worktree, `write_file(<cwd>/.git/)`, `command(*)`, the three `ask_*` | `read_file`/`view_file`/`search` + `grep_search`/`list_dir` against the worktree, `mcp(autoswe_comment/*)` (+ `read_only` also `mcp(autoswe_inline_comment/*)`); `read_only` also gets no `--mode` flag, `plan` gets the advisory `--mode plan` |
| `read_write` / unset | `write_file(<cwd>/.git/)` belt-and-braces, the three `ask_*` | *(none — default posture)* |

`ask_question`/`ask_permission`/`ask_custom_permission` are denied in **every**
mode (headless print mode can never answer a prompt — spike T10: a question
step completes with no selection; denying is deterministic). Deny > Ask >
Allow, so the allow list only rescues reads and can never reopen a denied
tool (P5 confirmed deny + MCP allow coexist in one run). The read-only modes
also never receive `--dangerously-skip-permissions`. `spec.disallowed_tools_override`
maps to the equivalent agy rule (`Bash→command(*)`, `Write→write_file(<cwd>/)`,
`mcp__server__tool→mcp(server/tool)`); names without a clean equivalent are
logged and ignored, pi-style.

**Live-pass checklist (Phase 6).** Remaining rows the dedicated box must
confirm before the mechanism is called fully live-verified:

- **Grep allow-rule stream spelling** — **resolved.** Branch evidence:
  every one of the 12 live-captured fixtures that carry an `init` event lists
  `grep_search`, and `antigravity.py` allows BOTH `search(<cwd>/)` and
  `grep_search(<cwd>/)`. An unmatched ALLOW entry is a no-op under
  deny>ask>allow, so the dual spelling is a design guarantee that grep can
  never be silently lost regardless of which name the matcher honors. This
  is no longer an open safety question: the live pass only records which
  spelling actually matches so the dead one can be dropped.

**The `permission_mode` self-check (§4.4).** After `init`, the CLI-attested
`init.permission_mode` is compared against the posture the run asked for
(`request-review` for read-only phases; `always-proceed` for `read_write`
with the skip flag). A **read-only** run attesting anything else means the
staged deny rules were not honored — a plan run that silently has write
access is worse than a failed plan run, so the backend logs
`[ERROR][ANTIGRAVITY] read-only not in effect…` and **raises**
(`RuntimeError`, outside `retryable_exceptions()` → one attempt). Failing
**without** attestation fails closed too: under staged `--settings` the CLI
always stamps `init.permission_mode`, so a parsed init that carries none is
treated as an unverified guard (`…CLI did not attest permission_mode…`, same
ERROR + raise path). Only streams that die *before* `init` keep their normal
error/killed mapping — there was never an attestation to check. The raise,
not just an error-flagged result, is load-bearing: the planner never inspects
`RunResult.subtype`, so a returned-but-flagged run would park the task in
`waiting` as if legitimate; the raise flows through the handler's exception
boundary into the `FAILED:` comment (transition row
`agy_plan_permission_mode_mismatch`). A `read_write` posture drift only warns
(`[WARN]… the skip flag may not be in effect`). Soft-deny notices on stderr
are logged at **info** level on a read-only run — there they are the deny
block *working* — and at `[WARN]` elsewhere.

**Capabilities (not yet supported):** `session_fork` (agy resumes in place via
`--conversation`; `/retry` degrades to a fresh run), and the Claude-only SDK
levers `can_use_tool`/`plan_permission`/`plan_file`.

**MCP comment posting (Phase 5, issue #322 — `mcp` is advertised).** When a
run's `spec.mcp_servers` names `autoswe_comment`
(`antigravity.py:_mcp_comment_active`, the same trigger as pi):

- **Global `~/.gemini/config/mcp_config.json`, entry-scoped merge.**
  `antigravity.py:_merge_antigravity_mcp_config` (path helper
  `mcp_config.antigravity_mcp_config_path()`, home resolved at call time)
  merges ONLY autoSWE's owned keys (`autoswe_comment`, optionally
  `autoswe_inline_comment`) into the operator's file: foreign servers and
  top-level keys are preserved, owned keys absent from the current run's
  owned set are pruned as stale (e.g. an `autoswe_inline_comment` left by a
  GitHub fix run now facing a plan/Azure run), the payload is compared
  before writing, and any `OSError` or decode failure (e.g. a UTF-16 file
  from a PowerShell `>` redirect) is logged and never raised — the run
  degrades to the text fallback. The whole read-modify-write (read, merge,
  prune, write) is serialised under an **advisory exclusive lock on a
  sibling `<file>.lock`** (`fcntl.flock` / `msvcrt.locking`, best-effort: a
  lock failure logs and proceeds), and the final write is a same-dir temp
  plus `os.replace()` — an atomic rename as far as the lock-free `agy`
  reader is concerned, which never sees a truncated file. The prune makes
  concurrent runs' owned sets differ, so identical-bytes last-writer-wins
  is not a safety argument here — the lock and the atomic replace are. A workspace `.agents/mcp_config.json` can never shadow
  the global `autoswe_comment` entry (spike M4), which is what makes the
  global file safe under Phase 4's Option C (`--settings`) instead of a run
  dir.
- **Eager registration.** The entry is seeded from the spec-mandated builder
  `mcp_config.build_antigravity_mcp_config` (which wraps
  `mcp_config.antigravity_comment_server`, shared launch triple with pi via
  `comment_server_launch`) so builder and backend cannot drift; it marks
  `post_plan`/`post_question`/
  `update_progress` `"eager": true`, making them first-class stream steps
  named `mcp_autoswe_comment_<tool>` — single underscores; M2 pinned
  `mcp_autoswe_comment_post_plan` on the live binary. The lazy
  `call_mcp_tool` proxy shape (`{ServerName, ToolName, Arguments}`,
  `Arguments` possibly a JSON string) is still parsed as a fallback by
  `antigravity.py:_classify_mcp_comment_call`. The names the prompt renders
  (`comment_tool_names()`) are exactly the names the parser keys on.
- **Per-task env rides the subprocess env only** (M3): the server entry's
  `env` block (comment id, PAT, provider, …) is merged into the `agy`
  process env and NEVER into the config file. Never write a worktree
  `.agents/mcp_config.json`.
- **ACTIVE-classify + DONE/ERROR un-set (§5.3, stricter than pi).** Flags
  are set optimistically on the ACTIVE step; the paired terminal step (same
  `step_index`) carrying `tool_info.error` un-sets them, so an
  answered-but-failed post never suppresses the planner's text fallback.
  Per-role call counts keep an earlier successful post's flag set when a
  later one fails. `post_question` then `post_plan` in one run: the plan is
  ignored (question-terminal, issue #230). `update_progress` feeds the live
  progress callback with its body.
- With `mcp` advertised the planner's `has_mcp` branch engages for agy:
  `plan_posted` → PLAN_READY (plus the #241 sticky re-push of
  `plan_posted_body`), `question_posted` → WAITING. Text/structured capture
  still works when the tool was never called — `fresh_plan_command` is the
  kept text-fallback row on this axis; transition rows
  `agy_plan_mcp_post_plan` / `agy_plan_mcp_post_question` pin the MCP path
  end-to-end.

**Retry semantics (resume-in-place — no fork, like Codex and unlike pi).**
`agy --conversation <id>` *continues* the existing conversation in place; agy
has no fork primitive (analogous to Codex — pi is the subprocess backend that
*can* branch). So an agy `/retry` either resumes the same conversation
(mutating it) or starts a fresh one — it cannot branch from a checkpoint while
leaving the original intact. The backend does not advertise `"session_fork"`,
so `_run_retry`'s capability gate leaves `fork_session` off, and the backend
additionally logs-and-ignores `RunSpec.fork_session` (treats it as resume) as
a belt. See [harnesses.md#retry-semantics](#retry-semantics) for the Claude
fork-on-retry contrast.

**Command mapping:**
- Fresh run: `agy --input-format stream-json --output-format stream-json --disable-slash-commands --model <model> [--effort <lvl>] [--agent <a>] [--mode plan] [--dangerously-skip-permissions] [--sandbox] [--json-schema <tmp>] --print-timeout <timeout>s [--log-file <log_dir>/<uuid>.log] --settings <staged per-run file>` — **no session flags** (the CLI creates the conversation). The prompt is never in argv: it is written to stdin as a single NDJSON line `{"event":"user","message":{"content": …}}`, and closing stdin ends the run.
- Resume: same, with `--conversation <spec.resume>` appended.
- Fork: not supported — `spec.fork_session` is logged and treated as resume.

**Session identity (parse-only — weaker than pi's).** `RunResult.session_id`
is the `conversation_id` parsed from `init`, overridden by the `result`
event's if it differs (the mismatch is logged and the result id wins, as it
reflects the conversation agy really used). Unlike pi — which pins the id
with `--session-id` and pre-seeds the accumulator, so the id survives even a
pre-header death — the id is unknown until the stream delivers it: a run that
dies before `init` reports `session_id=None`, the same as Codex.

**Retryable subtypes:** `{"error", "killed"}` — agy failure is mostly
return-value-driven (in-stream error → `error`; killed → `killed`). The runner
inspects `RunResult.subtype` and retries when `AGENT_RETRY_ON_FAILURE > 0`.
Override with `AGENT_RETRY_ON_SUBTYPE`. **`config_error` is deliberately
excluded**: it marks an auth/config death (stderr or result text matching
"not recognized as a known model", "invalid model selection",
"authentication failed", "authentication required", or "authentication timed
out") — it does not fix itself on retry, and retrying would just burn more
auth round trips. **Retryable exceptions:** `retryable_exceptions()` returns
`(asyncio.TimeoutError, OSError)` — transport-level failures at the subprocess
boundary (agy has no SDK; same surface as Codex/pi). Also outside retry:
`AgyConfigError` (a malformed `base-settings.json`) and the
unresolvable-executable `RuntimeError` (the spawn-time `FileNotFoundError` is
caught and re-raised as `RuntimeError` so a broken config never burns the
retry budget, pi-style).

**Cost is never reported.** `cost_usd` is always `None` — the stream carries
tokens, never money (spike lesson #7), and nothing is estimated (same rule as
pi). One `[ANTIGRAVITY] usage input=… output=… thinking=… cache_read=…
total=…` line is logged per run for the operator.

**Known limitations:**
- `RunSpec.max_turns` is **not honored** — agy exposes no turn cap (the guard is the wall-clock timeout, `timeout` profile field / `AGENT_TIMEOUT`).
- **No AskUserQuestion / WAITING flow:** the `ask_*` tools are denied in every mode and headless print mode can never answer a prompt (spike T10); the `pre_tool_call_decide` analogue that would enable the flow lives in the Python SDK, deferred to Phase 7.
- **No system-prompt knob:** no CLI flag exists; steering is via the prompt templates (as with Codex).
- **No plan file:** `plan_file_path` is always `None` (the `plan_file` capability is not advertised; the planner's `~/.claude/plans/` scan stays skipped).
- **`--mode plan` is advisory only** — intent, never a boundary; the staged `--settings` deny rules are the enforcement (see [Real read-only enforcement](#antigravity)).
- **Orchestrator models ignore `effort`** — the CLI reports it as not adjustable for the Orchestrator pair.

### Shared RunSpec → RunResult contract (backends/base.py)

All backends implement the `CodingBackend` protocol and share two cross-cutting
behaviors, exercised identically in the runner's retry loop:

- **`retryable_subtypes()`** — the set of return-value `subtype` strings that
  trigger a retry (empty for `claude_code`; `{"error", "killed"}` for `codex`,
  `pi` and `antigravity` — agy additionally maps auth/config deaths to
  `config_error`, deliberately outside the set).
- **`retryable_exceptions()`** — the tuple of exception types that trigger a
  retry (S6 / issue #169 F-09). The runner uses the *resolved backend's* tuple,
  so each backend retries on its own failure modes: `claude_code` on its SDK
  exceptions, `codex`, `pi` and `antigravity` on `asyncio.TimeoutError`/`OSError`. A backend
  missing the method gets an empty tuple (no exception-based retry) —
  `runner.run()` never hard-codes Claude's set.

`RunResult` carries a **normalized `ok: bool`** (S6 / issue #169 F-10) so
handlers gate success on a backend-neutral flag instead of comparing
`subtype == "success"` to a literal. When `ok` is omitted it resolves to
`subtype == "success"` in `RunResult.__post_init__` (positional back-compat);
an explicit `ok=` wins.

Backend instances are created by `autoswe/harness/backends/factory.py:get_backend(harness_cfg)`. Dispatch on `harness_cfg["backend"]` field. Mirrors the provider factory pattern (`providers/factory.py`).

Unknown backend names raise `ValueError`. A `codex`, `pi` or `antigravity` profile without `model` also raises `ValueError` (none of those CLIs gets a reproducible default model). Case-insensitive matching.

### Backward Compatibility

With **no** `harnesses.json` and **no** `{phase}_harness` keys, a full plan→fix→review cycle is byte-for-byte equivalent to the legacy path. `resolve_harness()` synthesizes `{"backend": "claude_code", "model": <existing_model>}` so the `PLAN_MODEL`/`FIX_MODEL`/`REVIEW_MODEL` resolution chain keeps working.

For the `codex` backend, a profile that omits `bypass_approvals` gets the **default `true`** (full bypass) — so an existing `codex` profile keeps its current full-access behavior with no config change. Operators on shared hosts should add `"bypass_approvals": false` to opt out.
