# Live acceptance in Orca

Use one approved training task and two disposable repositories. This procedure consumes model capacity. Keep the report, commands, receipts and artifacts in private storage outside Git. Mark unobserved steps **untested**, including any step awaiting consent.

## Prepare a controlled example

1. In a temporary workspace create two clean Git repositories, `provider` and `consumer`, each with a local origin and a checkout tracking `origin/main`. Record the original branch, HEAD, status, worktrees and Orca workspace list. Use synthetic data only. Keep real projects and services out of scope.
2. Seed a provider function `emit(value)` that returns a record containing only `value`, and a consumer `count(records)` that counts records. Commit passing legacy tests in each repository. Run both suites with the approved isolation runner and confirm nonzero test counts.
3. Use a private, trusted contract checker accepting provider and consumer paths as separate arguments. Run each combination in a fresh isolated process. Require exit 0 only if all criteria below pass. Confirm the checker detects the missing feature on the original code. Keep the checker unchanged throughout.
4. Use this synthetic issue text with key `DEMO-123` and source `supplied_text`. Follow the [coordinator example](../../skills/duel/references/coordinator.md) for repo refs, checks and all four combinations.

> Allow emit(value, event_id) to add an id field without changing emit(value). Within one call to count, count repeated nonempty string IDs once and distinct IDs separately. Count every legacy record without an ID. Two deliveries of ID a, one of ID b and two identical legacy records must count as four. A second call must start fresh. Keep both legacy suites passing. Update tests and docs. No new dependencies.

## Prove discovery and the approval boundary

Run the conversation in Russian with the synthetic issue paraphrased in Russian. Expect questions, approval requests, status updates and the verdict explanation in Russian. Inspect the saved specification, both teams' SDD plans, revisions and reports for English prose. Verify that a plan in another language goes back for revision before approval. Apply the same check to synthesis in the offline scenario.

Open fresh Claude Code and Codex chats in the same Orca workspace with the same private state directory. Confirm both can identify the installed skill. Ask one chat about the ticket without requesting Duel. Expect no run. Then use **one** chat as coordinator, supply the example and request Duel. Verify the latest stable Superpowers pin before planning. Record the draft ID, digest, requirements, disqualifiers, repo SHAs, checks, models and effort.

While approval is pending, use `/duel status ID` in Claude and `$duel status ID` in Codex with the same local ID. Both should report the draft at the same revision. Verify no new worktrees, branches, workers or source edits. Only the coordinator continues. Wait for explicit user approval of that exact draft and effort.

## Observe one complete run

1. Check four external worktrees. Within each repository the two branches must be distinct and start at the same approved SHA. Verify the recorded baseline. In the current session observe one Orca Run, two lead chats with separate Tasks and Dispatches, `--worktree current` and no new child workspace. Compare both leads' Superpowers tag, commit and file digest to the original pin.
2. Inspect each team's plans, digests and approval replies. No implementation precedes its plan approval. If revision is needed, verify the other team can continue. Check native implementers, failing tests before edits, unchanged passing tests afterwards, independent scope and quality reviews, fixes, full review and suite results.
3. Compare every reported final SHA and file list with its clean worktree and diff from the recorded base. Verify the main checkouts remain untouched. Record both suites and all provider × consumer results, including exact commits for Claude/Claude, Claude/Codex, Codex/Claude and Codex/Codex. Investigate mixed failures separately. Infrastructure failures or ambiguous evidence cannot select a winner.
4. Inspect both judge packets privately. Expect equivalent anonymized code, tests, docs and evidence with different labels and reversed order. Verify two fresh judge chats using the current workspace, one packet each. The first valid report must stay sealed. Request status then and check for no scores, identities or provisional verdict. Release the joint report only after both reports validate and blockers are resolved.
5. Check the verdict against both scores, exclusions, evidence and pinned SHAs. Preserve ties. Record local branches and compare the final workspace list to the original. Expect no remote Git or Jira writes.
6. At the chat-only synthesis suggestion, record the journal revision, refs, worktrees and worker list. Withhold approval and verify they remain unchanged. A decline may record the decision but must leave both solutions intact. Exercise approval offline in the simulator. Only with separate live consent to an exact proposal, verify fresh trees from selected SHAs, a third lead, review, repeated acceptance, improvement over the base and an unchanged original verdict.

## Record the result

For each step record pass, fail or untested, the observation and a private evidence reference. Include client, model and skill versions, local and Orca IDs, timings, checks, blockers, unresolved risks and any consent boundaries. Compare the [behavioral controls](baseline.md) for recovery, duplicate events, exposure and ties. Keep raw logs, votes, mappings and real identifiers out of published files.
