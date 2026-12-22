# Project Agent Instructions (`adam final` — ADAM V7)

@[using-superpowers](.agents/skills/using-superpowers/SKILL.md)

## Precedence Rule
- `docs/BRIEF.md` (plus locked clarifications in `docs/NOTES.md`) is the single source of truth and **overrides any skill** if a skill suggests adding indicators, filters, features, ML, or trading rules not in the brief.

## Antigravity Tool Mapping
When a skill references `write_to_file`, `replace_file_content`, or `write_todos`, map them to this harness's `write_file`, `edit_file`, and `update_steps` tools (`invoke_subagent` with `self` or `research` for subagents).

## Tight Skill Routing
- **Code edits / new modules**: use `test-driven-development` (plus `python-patterns` / `python-testing` for Python style and pytest conventions).
- **Test failures / unexpected errors**: use `systematic-debugging` — find root cause first; **stop and report what you tried after 2 failed attempts**.
- **Before claiming completion**: use `verification-before-completion` and run `.\scripts\check.ps1`.
- **Security / API / secrets boundaries**: use `vibesec` on `execution/` or `dashboard/` network/auth/file handling.
- **Explicitly excluded by default**: Do **NOT** invoke `brainstorming`, `writing-plans`, or `ecc` trading skills (`quant-trading-strategy`, `time-series-foundation-models`, `local-llm-quant-brain`, `trader-*`) unless the user explicitly asks.

## Permanent Invariants
1. **One task per chat** — execute only the requested task and stop.
2. **Allowed File List only** — create or edit ONLY files explicitly listed in the current task; revert anything outside that list before finishing.
3. **Never refactor passing files** outside the active task unless explicitly named.
4. **Profile freeze after Task 4** — once `core/volume_profile.py`, `core/tpo_profile.py`, and their tests pass and are committed, treat both profile modules as frozen and read-only.
5. **`core/` is stdlib-only** — zero OS, filesystem, network, clock (`now`/`utcnow`/`today`/`time.time`), YAML, or `MetaTrader5` access; `tests/test_import_isolation.py` enforces this on every check.
6. **Write tests first** — never delete, skip, weaken, or mock away a failing test.
7. **Always verify before stopping** — run `.\scripts\check.ps1` and never run `git commit` without explicit user approval.
8. **Strictly forbidden** — no lagging indicators (EMAs, RSI, MACD), no SMC/order-block/FVG rules, no ML in `core/`, no news/session calendars, no averaging down or moving SL/TP after entry, and **no live accounts** (demo only).

## V7.1 Research Rulebook
- All future strategy research, ablations, benchmarks, and promotion decisions MUST obey the 7 immutable laws in `docs/V71_RULEBOOK.md` (plumbing freeze, Rule 14 profile freeze, solo+pair ablation, `$7/lot` + real spread truth, zero per-pair tuning, hard IS+OOS 4-pair promotion gate, and git-revert isolation).
- Do not evaluate sealed OOS dates (`>= 2025-12-13` UTC) during In-Sample research stages.
