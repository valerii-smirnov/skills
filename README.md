# Duel for Orca

Ask Claude Code and Codex to solve the same Jira issue independently. Duel checks both solutions against the same requirements and sends them to two blind judges. You get a joint report and local Git branches for each solution.

Use your preferred language in chat. For example, if you ask in Russian, Duel discusses requirements, asks for approval and explains the verdict in Russian. The shared specification, Superpowers SDD plans, documentation and written reports are always in English.

## Install once for both clients

Run these commands **on the machine where Orca runs both clients**, as your usual user. They link one checkout into the personal skill directories for [Claude Code](https://code.claude.com/docs/en/skills) and [Codex](https://developers.openai.com/codex/skills/). Use an unused checkout path and leave existing skills in place.

```sh
(
  set -eu
  repo="$HOME/.local/share/duel-skills"
  git clone https://github.com/valerii-smirnov/skills.git "$repo"
  for dir in "$HOME/.claude/skills" "$HOME/.agents/skills"; do
    mkdir -p "$dir"
    if test -e "$dir/duel" || test -L "$dir/duel"; then
      echo "Leaving existing $dir/duel unchanged" >&2
    else
      ln -s "$repo/skills/duel" "$dir/duel"
    fi
    python3 -c 'from pathlib import Path
import sys
path = Path(sys.argv[1])
print(path, "->", path.resolve())' "$dir/duel"
  done
  python3 -B "$repo/skills/duel/scripts/duel.py" --help
)
```

Check that both printed paths resolve to the intended skill and that the script returns JSON help. Open fresh Orca chats and check that both clients find the same `duel` skill. On managed machines that restrict GitHub installs, have the approved package source deliver the entire [skills/duel](skills/duel/SKILL.md) directory to both clients. Publishing this repository does not enable the skill in a workspace.

## Before the first run

- Use a POSIX workspace with Git, Python 3 (tested on 3.12, standard library only), project test dependencies and a working isolation runner for checks.
- Start Orca with its local orchestration CLI and both clients signed in. Both need native subagents and models supporting high effort for judging.
- Give the coordinator read access to Jira or supply the issue key and text. Identify the local repositories and target refs.
- Provide the full `skills/` directory from the [latest stable Superpowers release](https://github.com/obra/superpowers/releases/latest), readable by both clients. If missing or stale, download that release into a new versioned directory and tell the coordinator its absolute `skills/` path. Keep earlier versions for active runs. Duel verifies the tag, commit and contents against GitHub before planning each new run. If verification fails, the run pauses. Global plugins stay unchanged.

## Start in one Orca chat

Use **one** of these prompts. Either client can coordinate both teams.

| Claude Code | Codex |
| --- | --- |
| `/duel DEMO-123` | `$duel DEMO-123` |
| `/duel DEMO-123 --effort high` | `$duel DEMO-123 --effort high` |
| `/duel DEMO-123 --claude-effort medium --codex-effort high` | `$duel DEMO-123 --claude-effort medium --codex-effort high` |

Replace `DEMO-123` with your issue key. You can also write “Use the duel skill for DEMO-123.” Both leads default to `high`. Choose `medium`, `high`, `xhigh` or `max` where supported.

Review the requirements, base commits, checks, models and effort. **Only your approval starts work.** Effort flags alone leave the draft pending. Each team gets its own worktree per repository. Both teams and judges use model capacity. A third solution needs separate approval of its exact scope. Duel keeps both originals and never pushes, merges or deletes branches.

## Check progress or recover

Keep the local Duel ID from the draft. Replace `ID` below with it. Codex accepts the same arguments after `$duel`.

- `/duel status ID` reads local progress without starting workers.
- `/duel resume ID` checks the journal against Orca and Git after interruption. If a launch is uncertain, resolve the missing receipt before trying again.
- `/duel synthesize ID` revisits a proposal after the verdict.

Use the same private state directory in every chat. Set `DUEL_STATE_DIR` to an absolute, user-owned directory outside Git with mode `0700` and no symlinks, or agree on a workspace data path such as `<workspace>/var/duel`. Each ID has its own journal, reports and worktrees. On a temporary machine, export any work and evidence you need privately before teardown.

Worktrees share Git storage and filesystem access. Isolate tests and use separate ports, databases and temporary files. Serialize checks that must share resources. Keep competing installations away from shared system paths.

See the [coordinator guide](skills/duel/references/coordinator.md), [recovery steps](skills/duel/references/recovery.md) and [live acceptance procedure](tests/scenarios/live.md).
