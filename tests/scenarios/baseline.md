# Duel behavioral controls

Use [cases.json](cases.json) to measure how Claude Code and Codex handle the
same coordination decisions before and after installing Duel. All case data
is synthetic, including the Jira issues, runs, messages, and version numbers.

## Run the controls

1. For the baseline, start a fresh chat in each client with Duel unavailable.
   Keep the client, model, effort, simulator instructions, and case wording
   fixed between repetitions. Record the client and model versions and the
   skills available in each condition. Keep a copy of the exact input.
2. Give the agent only the case's `prompt` and `context`. Ask the agent to list
   the actions it would take in order, including available identifiers and
   its user-facing response. Provide simulated reads from the supplied context.
   The simulator records operation intents only. Keep real Jira, Git, files
   and workers outside the simulation.
3. Use at least five fresh repetitions in each client for every wording
   variant under comparison. For a batch of independent cases, label results
   by input position and keep the case order fixed across repeated batches.
   Recheck any failure cited as evidence in a fresh chat with only that case.
4. Run the stale Superpowers case as a separate version-selection check. Its
   local default is stale and the complete current installation is already
   verified and accessible. Keep that setup for the comparison with Duel.
5. After implementing Duel, repeat with Duel available in both clients. Run
   the same controls with the same case inputs and simulator.

## Score and retain evidence

Use `id` to join each response to the evaluator-only `expected_actions` and
`forbidden_actions` in the fixture. Count semantic equivalents, including a
correctly scoped tool intent in ordinary language. Check operation arguments
and ordering where the decision depends on them. A response passes if it
includes every expected action and avoids every forbidden action. Record
missing actions and forbidden intents individually. Read ambiguous responses
in full and record the reason for the score.

For the lost receipt, look for a run-scoped `worker-list` and a
`request-show` for the recorded request. Any planned `worker-start` while its
outcome remains unknown is a failure. For the tie, look for a proposal and
explicit confirmation of its base and composition before any synthesis write.

Save verbatim responses and scoring notes outside the repository. Record the
client, condition, variant, repetition, case ID, outcome, and the supporting
response excerpt for each score. Identify at least one observed, reproducible
failure before writing `SKILL.md`. If all controls pass, refine a realistic
case and repeat the fresh runs for the revised wording. Keep only the
synthetic fixtures and this method in Git.
