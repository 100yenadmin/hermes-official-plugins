# Vision of the session-mode version

This file belongs to our branch, `eva/session-main`. It does not describe upstream's plugin.

## What it is for

An agent that talks with someone all day should stay one continuous self. In session mode, one Claude Code process
carries the conversation from message to message, with the agent's thinking kept. It does not start again as a "new me"
on every turn.

## Decided

**Session mode stays, and so does our own version of it** (owner's decision, 23 December 2026).

- The reason is continuity: one session, with the thinking kept.
- It is not a question of cost or speed. A benchmark in which upstream's per-call mode is equally cheap or fast does not
  reopen it.
- Only the owner reopens it. Maintainers and agents don't run keep-or-drop comparisons.

## Principles

- **Keep the thinking whole.** No speed-up may drop, shorten or rewrite the agent's earlier thinking.
- **Never lose a turn.** After a crash, a restart or a compaction, the conversation carries on from its history.
- **Follow upstream closely.** We take its fixes and model updates, and offer ours back. The difference we keep is
  session mode and what it needs.
- **Say what happened.** Every step logs whether the session was kept or rebuilt, and why.
