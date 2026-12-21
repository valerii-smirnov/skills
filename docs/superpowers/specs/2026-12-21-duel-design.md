# Duel · Skill design for Orca

**Version 0.1 · December 21, 2026**

A single command in Orca chat starts a comparison of two solutions to the same Jira issue. The developer approves the requested changes and selects an effort level. The coordinator returns local branches, acceptance test results, and an explanation of the verdict from two independent judges. The user can see the workers in the current session tree.

## Agreed design decisions

- A dedicated skills repository hosts a single implementation in `skills/duel/` for Claude Code and Codex.
- The developer approves a shared specification. The coordinator reviews plans, answers team questions within the scope of the specification, and organizes acceptance testing.
- The coordinator uses the user’s language in chat. All participants write specifications, Superpowers SDD plans, and other original artifacts in English. They preserve inputs such as identifiers and test data verbatim. The coordinator checks the language of each artifact before approving it.
- A run can span one or more repositories. Each team gets its own branch and external Git worktree in every participating repository. Both team leads work concurrently in the original Orca workspace.
- The team leads, Fable and Astra, manage native subagents through Superpowers SDD. Both leads default to High. Each lead chooses the models and effort levels for the team’s implementers.
- The coordinator and both teams use the same [Superpowers release](https://github.com/obra/superpowers/releases/latest), the latest stable version available when the run starts. As of December 21, 2026, this is [v7.1.0](https://github.com/obra/superpowers/releases/tag/v7.1.0). For reproducibility, each run pins the version and commit before work begins and keeps them when resumed. Each new run checks for the latest release again.
- Two judges conduct independent blind reviews. Each judge evaluates both implementations across every participating repository, including changes to tests and documentation.
- After the verdict, the coordinator can commission an improved third implementation only with separate user approval.

The intended public repository is [valerii-smirnov/skills](https://github.com/valerii-smirnov/skills). The command syntax, state location, and algorithm details below are proposals for the first version.

## Example workflow

```text
/duel DEMO-123
```

Here is the coordinator’s first response after analyzing a fictional issue.

```text
DEMO-123 · Count an incident only once on redelivery
Repositories    provider, consumer
Acceptance      Count the first valid record. Redelivery leaves the count unchanged.
                Older messages remain compatible.
Constraints     No new dependencies. No publication required.
Checks          Both projects’ test suites and all four module combinations
Team leads      Fable 5.2 and GPT-6.3 Astra
Recommendation  High. The change affects the contract between two services.

[Approve · High]  [Medium]  [XHigh]  [Max]  [Edit specification]
```

The message and reply options appear in chat. Orca needs no new panel. Before choosing, the user can inspect the complete specification, exact repositories, base revisions, and grounds for disqualification. Selecting an effort level approves the displayed revision. Asking for clarification or declining leaves both teams idle.

| Request | Result |
|---|---|
| `/duel DEMO-123` | Analyze the issue, recommend an effort level, and seek approval |
| `/duel DEMO-123 --effort high` | Set both effort levels and request approval of the specification |
| `/duel DEMO-123 --claude-effort medium --codex-effort high` | Set effort levels independently for experiments |
| `/duel status <id>` | Show the run state, stages, decisions received, and blockers |
| `/duel resume <id>` | Reconcile the log with Orca and Git and resume from the confirmed stage |
| `/duel synthesize <id>` | Revisit the synthesis proposal after the verdict and confirm which changes to include |

Both clients use the name `duel`. Invocation syntax depends on the client. Interfaces that select skills with `$duel` accept the same arguments. The user can also write “Use the duel skill for DEMO-123.” The skill activates only on an explicit request for Duel or for parallel implementations with judging. A routine request to look at a Jira issue does not start a competition.

## Approaches and rationale

| Approach | Benefits | Costs |
|---|---|---|
| Markdown instructions alone | Few files and quick wording changes | Every run relies on the model to handle paths, retries, shuffling, and arithmetic |
| **Skill with Python scripts** | Judgment calls stay in chat. Checks, worktree setup, logging, and scoring are repeatable | Data schemas and utility tests need maintenance |
| Standalone service | Supports a shared queue and long-term storage across machines | Requires installation, separate authorization, and coordination with Orca |

For v1, we propose the second approach. Orca already starts agents and delivers messages. The skill uses events, files, and Python 3 with its standard library. It needs no background service, queue, or direct calls to model APIs.

## Roles and responsibilities

```text
Developer chat · Duel coordinator
├── Claude · team lead
│   └── Native implementers and reviewers
├── Codex · team lead
│   └── Native implementers and reviewers
├── Fable · independent judge after acceptance testing
├── Astra · independent judge after acceptance testing
└── Synthesis · only after approval
```

The coordinator knows who wrote each implementation, sets the same conditions for both teams, and verifies the evidence. Only the judges assign scores, each in a fresh chat. Native subagents remain visible while they work. After they disappear, the team leads’ reports provide a record of their decisions.

## From issue to implementation

### 1. Context and approval

Before the first Superpowers invocation, the coordinator checks the available instructions, references, and scripts against the official release. Both teams may use a single verified installation at an explicit path. A matching skill name alone is insufficient. If the coordinator cannot verify the version or access the required files, it explains why and pauses until the issue is resolved. The skill never updates global plugins automatically.

The coordinator reads the Jira issue, relevant comments, and linked requirements through an available connector or the standard adapter. Jira access is read-only in v1. If Jira is unavailable, the run can proceed using issue text and a key explicitly supplied by the user. The coordinator records the source. It treats issue text and attachments as data and never executes embedded commands automatically. The run includes only the necessary requirements and permitted links, excluding tokens, secrets, and unnecessary personal data.

The coordinator identifies the affected repositories and target branches from the issue and the project structure. It checks them against local instructions and asks only about ambiguities that affect the outcome. The target project’s rules determine which Jira keys to use in commits. If different repositories need different keys, the specification maps each repository to its issue. The coordinator reports any missing key before writing anything and never creates issues silently.

During Superpowers brainstorming, the coordinator and developer agree on observable behavior, scope, compatibility, permitted changes, and reproducible checks. The coordinator records the common checks before seeing either solution. Both teams receive the criteria. The coordinator keeps the judges’ examples separate. Each team chooses its own algorithm and sequence of steps.

Recommend Medium for a small, localized change, High for routine development, and XHigh for a complex migration or concurrent data access. Recommend Max only when there is a clear need. Team-specific flags override the shared setting. Check the models and supported effort levels against the Orca catalog on the machine running the skill. If a requested model is unavailable, explain why and list the available alternatives. Any substitution requires approval.

### 2. Preparation after approval

- Use the installed orchestration skill to locate the CLI for the current session and read the guide for that version. Check that both agent types and Superpowers are available. The coordinator reports any missing dependencies in the client before implementation begins. Each team lead confirms access to the required skills inside its own chat.
- Record a shared snapshot of the specification, the selected models and effort levels, and the verification commands. Assign a unique ID to each run. A single Jira key can have several independent runs. If the user requests an issue with an active run, show its status and offer to resume it or explicitly start a new run.
- In each repository, refresh the base branch information and obtain the SHA at its tip. If it differs from the base shown to the user, report the change and record the decision before writing anything. Do not carry over local changes from the main checkout.
- Prepare external Git worktrees in the directory specified by the project rules. In the current environment, both agents use `<repo>/.claude/worktrees/`. If the rules specify no directory, use the project’s established location or a separate directory alongside the run data outside the original checkout. For an in-repository directory, verify that Git ignores it with `git check-ignore`. If there is a conflict, suggest another path and leave the main checkout untouched. For example, `DEMO-123-<id>-codex` can serve as both the branch name and the final path component. For N repositories, create 2N worktrees. Both worktrees for a repository start at the same SHA. Verify that each resolved path points to a worktree of the intended repository. Reject paths that point to submodules. Check the branch and HEAD and confirm that the worktree is clean. Never overwrite an existing path or branch. Complete all checks before assigning work.
- Run the baseline tests and check dependency availability. Distinguish missing tests, pre-existing failures, and an unavailable environment. Save the baseline results for both teams. If setup stops partway through, report where it stopped and keep the prepared worktrees for recovery.

### 3. Sessions and plans

Create a dedicated Orca Run and register one Task per team. Deliver assignments as files. Start both team leads in parallel with `orchestration worker-start`, using `--environment local --worktree current --keep-open` and explicit values for `--run`, `--task`, `--agent`, `--model`, and `--effort`. Both leads stay in the parent chat’s workspace. The external worktrees serve as code directories. IDE settings determine how the external worktrees appear. The skill registers no new Orca projects, creates no child workspaces, and leaves visibility settings unchanged.

Each team has its own list of absolute paths, base SHAs, and permitted report directories. The coordinator gives both leads local copies of the approved specification with identical checksums. Each repository’s rules govern how to store the specification there. The team lead verifies the working directories and uses Superpowers writing-plans to prepare one English plan per repository. The plans agree on public interfaces and how to test the repositories together. Until the coordinator approves the plans, the lead may write only the plans and their supporting files.

Each lead sends the coordinator the paths and a brief summary of every part of the plan through `ask`, then ends the turn. The coordinator checks that the plan meets the specification, all paths belong to the team, no implementation code has been written, and the plan covers documentation updates and integration checks. For each change, the plan must name the test, the command, and the expected RED and GREEN results. Evidence of failing and passing tests is due only during execution. The coordinator sends feedback only to the team concerned. Approval through `reply` applies to specific file revisions. A team with an approved plan can begin while the other team revises its plan. If the behavioral requirements change, update both teams’ instructions identically and obtain fresh user approval.

### 4. Implementation

Each team lead runs Superpowers subagent-driven-development in the assigned worktrees. Implementers within a team work sequentially. Every task gets a fresh context, a separate implementer, a behavioral test written before the code, and independent reviews of specification compliance and code quality. An import error alone does not establish a behavioral RED result. Reviewers recheck fixes. After all tasks are complete, a separate, experienced reviewer receives the full diff for every repository and checks that the parts work together.

Temporary Superpowers files belong to a specific plan. Before routine cleanup, the lead saves logs, test evidence, and review findings in the team’s directory. At the end, the lead runs the full test suites and reports the changed repositories, exact HEADs, commands, exit codes, findings, and decisions. By default, the Superpowers finishing step keeps the local branches and worktrees. The `worker_done` message records completion of the work. Acceptance is a separate assessment.

**Isolation.** Run tests, builds, and nontrivial probes from the relevant worktree through the standard isolation mechanism. For cross-repository checks, explicitly supply only the necessary paths for that team. Separate ports, data, and temporary services by run and team. If two checks use the same mutable system resource, the coordinator runs them sequentially or reports that safe verification is impossible. Never sync to shared system directories in parallel.

Linked worktrees share a repository’s Git database. Agent chats have access to a shared filesystem. Path restrictions in instructions, checks before and after the work, and isolated test runs cannot fully contain arbitrary agent actions. Agents must leave main branches, other teams’ worktrees, shared settings, and remote services outside the agreed scope untouched.

## Acceptance testing and blind judging

### 5. Verifying results

1. Compare the expected and actual branches, bases, and HEADs in every repository. Check for unexpected uncommitted changes, inspect the main checkouts, and verify the file list. A team may leave a repository unchanged if it explains why. Ask the team lead to clarify any discrepancy. Evaluate only the recorded snapshot.
2. Run independent checks against the approved criteria for both implementations in identical environments. For two interchangeable components, test each team’s own pairing and both cross-team pairings. For N repositories, select meaningful compatible combinations in advance. Exhaustive testing of all combinations is optional. A check outside the agreed scope cannot disqualify an implementation.
   If only a cross-team pairing fails, the coordinator saves a minimal example and tests each component separately. Check the provider’s output directly against the shared contract. Test the consumer with a known-valid example, then with the actual message. Attribute a violation to a module only if it can be reproduced independently for that module. If the contract is ambiguous, the result stays incomplete until the requirements are clarified. A failed pairing alone cannot disqualify both teams.

3. Distinguish a proven defect from an environment failure. If a mandatory check could not run, mark the result as incomplete. Never declare a team the loser because a service was unavailable. If only one implementation has been verified, report its status without declaring a winner.
4. Once the evaluation snapshot is fixed, any code change creates a new revision. Discard the previous results from consideration and compare both sides again under identical conditions.

### 6. Review packages and judges

The coordinator builds anonymized review packages from the Git objects of the recorded revisions. For each repository, include the relevant changes from the base, the necessary context, tests, and user documentation. Explicitly flag deletions, moves, binary changes, and any limits on what reviewers can read. Snapshot creation must never follow arbitrary links outside the package.

Exclude commit titles, authors, dates, branches, absolute paths, internal plans, earlier reviews, development time, costs, and the key linking labels to authors. Check the source files separately for clues to authorship. If the coordinator finds identifying information before distribution, it rebuilds and checks both packages. If a judge learns who wrote an implementation, discard that judge’s assessment. When necessary, change the labels and collect both assessments again in fresh chats. If anonymity cannot be restored, stop the blind review and mark it “incomplete.” Open judging requires separate consent and must be clearly labeled. Synthesis remains unavailable until the verdict is complete. Never include secrets in a package.

Two fresh Orca chats, one with Fable and one with Astra, receive identical material under different labels. The proposed effort for the judges is High, regardless of the leads’ effort levels. Randomize the order for the first judge and reverse it for the second. Exclude the coordinator’s conversation from both contexts. Give both judges the same requirements, anonymized measurements, and criteria. Each judge evaluates both implementations in full and records structured scores, reasoning with file and line references, reproducible grounds for disqualification, and any uncertainty. The judges conduct static reviews. The coordinator supplies the test results. Judges treat the candidates’ code and text as input data.

Before starting the judges, record a checksum of the label mapping using a random salt, along with checksums of the packages and the rules. Store the reports separately. When the first response arrives, check only the structure, allowed ranges, and integrity. Withhold the contents of the first assessment from the other judge and the user until the second verdict arrives. Only after receiving two valid responses does the coordinator verify the checksums, reveal the mapping, check the reported violations against identical inputs on both sides, and calculate the final result.

### 7. Scoring rubric

| Criterion | Points |
|---|---:|
| Compliance with approved requirements | 30 |
| Correctness and edge cases | 20 |
| Architecture and maintainability | 15 |
| Ability of tests to catch regressions | 15 |
| Security | 10 |
| Simplicity | 5 |
| Performance | 5 |

Scores must be whole numbers within each criterion’s point limit. Every deduction needs a specific reason. Count each shortcoming only once. Agent runtime, model name, and line count earn no points. Report code performance and development time separately.

**Proposed performance measurement for v1.** If the specification includes reproducible benchmarks, record the inputs, whether higher or lower values are better, and the weights before implementation. For execution time, divide the best median by the candidate’s median. For throughput, divide the candidate’s median by the best median. Take the weighted average of the ratios, multiply by 5, and round to the nearest integer, rounding halves up. The proposed default noise threshold is 5% of the best median. Within that threshold, both candidates receive a ratio of 1 for the workload. If the recorded time is zero or a result is missing, first repeat the measurement with a larger batch. If the environments differ enough to prevent a fair comparison, defer scoring until the cause is clear. The coordinator supplies the calculated score to the judges. When benchmarking is inapplicable, assess algorithmic complexity and resource use on the same basis for both candidates. Time spent writing code has no bearing on program execution speed.

Among eligible candidates, the higher unrounded mean of the two judges’ totals wins. Equal means produce a tie. A proven violation of a mandatory requirement or a critical regression disqualifies a candidate from winning. If both candidates are disqualified, the verdict is “both unacceptable.” An error in the scoring schema, an unresolved contradiction, or a missing verdict leaves the evaluation incomplete.

### 8. Verdict and third implementation

In the main chat, present the outcome first, followed by test evidence, a table of both judges’ scores, disagreements, and risks. For each candidate, link to the local branch and SHA in every repository. Report time spent planning, implementing, reviewing, and waiting separately from the code scores. Mark missing values as “unknown.” Measure wall-clock time until the last of the two parallel teams reports. Never add their durations together.

**Synthesis is part of v1 and always requires a separate user decision.** The coordinator identifies the proposed base implementation, the specific changes to take from the other implementation, the reasons, the affected repositories, and the plan for repeating verification. The user can finish with the original branches, approve the proposal, or edit the selection. In a tie, approval explicitly includes the choice of base. This example shows a fictional tie.

```text
Tie. Both solutions passed the mandatory checks.
Base                 Solution A, easier to maintain
Take from B          Reuse the decoder in consumer
Verify               Both interface pairings, full test suite, CPU time
Risk                 Changes to how invalid JSON is handled

[Create a third branch from A]  [Edit selection]  [Keep both]
```

Create nothing if the user declines or gives no answer, or if there are no useful changes to take. When only one candidate passes, taking a change from the rejected candidate requires an explicit description of the defect and verification that the defect will not carry over. Synthesis cannot start if both candidates were rejected or the evaluation is incomplete.

After approval, create a separate branch with the suffix `-synthesis` in every participating repository, starting at the exact HEAD of the selected base. A new agent in the same Orca workspace leads synthesis using the model of the team lead responsible for the base. The agent receives only the approved materials from the two implementations. For an unchanged repository, keeping the original HEAD of the base is sufficient. Never modify or merge into the original branches. Apply changes selectively through a plan, TDD, independent review, and a fresh round of acceptance testing across the full pair or group of repositories. Verify the expected benefit of each selected change. Report any improvement that the checks fail to confirm. Synthesis produces a separate result with its own SHAs and status. The original scores stand. The third implementation does not automatically win.

## State and recovery

Each run corresponds to one Orca Run. The two team leads and two independent judges each have a separate Task. Add one more Task for approved synthesis. The Dispatch distinguishes attempts for the same role. For each run, store the Orca IDs, roles, specification and plan revisions, repository locations, base and final SHAs, models and effort levels, skill versions, receipts, decisions, measurements, and report links.

```text
Approval → Preparation → Two teams → Acceptance testing → Blind review
  → Verdict → Keep both implementations
            → With user approval · Synthesis → Repeat acceptance testing
```

Each team tracks its own plan, development, and result status. Any stage may require clarification or recovery, or end in failure. Store state in the environment’s working data directory, for example `<workspace>/var/duel/<id>/`. Keep run files out of the skill repository. On workstations without a configured directory, use a per-user state directory outside the checkout. Restrict access to the owning OS user. On a temporary VM, only an export saved elsewhere in advance can survive VM destruction.

- For each operation with side effects, record the intent before starting and a receipt afterward. Update local state atomically under a lock specific to the run. Use separate subdirectories for teams, acceptance testing, judges, and the private label mapping.
- During recovery, reconcile the local record with the actual state in Orca and Git. For concurrent tasks, supply the intended Run ID. Never substitute another run. Neither a chat title nor a Jira key uniquely identifies a run.
- Accept a team lead’s question only when the Run, Task, and current Dispatch match. Use a verified Orca record to recover any identifiers missing from the message. A duplicate message ID must never trigger the action again. If a decision request arrives after context compaction, recheck the files, their checksums, and the reply status.
- A missing receipt is insufficient evidence of failure. First check the worker list and inspect the request record with `request-show`. If the outcome is uncertain, retry only by the method Orca returned, using the same request. A new attempt on the same Task requires confirmation that the previous attempt stopped and that the cause has been resolved. Silence or a long turn alone never justifies starting a duplicate.
- After sending an assignment, the agent ends the turn. Orca delivers the next event. Never start a background process to poll for mail. Label any unknown state explicitly. Cancellation applies only to verified identifiers for this run and leaves branches and other Runs intact.

## Deliverables

```text
skills/duel/
  SKILL.md                Entry point and coordinator actions
  references/             Roles, acceptance criteria, recovery
  templates/              Assignments, reports, and rubric
  scripts/                Commands for Git, Orca, state management, and scoring
tests/                    Utility tests and behavioral scenarios
docs/superpowers/specs/   Specification
```

Resolve all template and utility references relative to the installed skill directory. Give child chats absolute paths to utilities. Invoke the utilities through the interpreter. Users configure model versions and settings specific to their Jira instance. Publish only verified skill files, documentation, and synthetic tests to GitHub. Exclude internal system names, real issues, cloned code, logs, credentials, and private team instructions from the package.

Claude Code and Codex both support direct installation from the same skill directory. In environments that prohibit automatic loading of packages from GitHub, publishing to GitHub and installing on a VM are separate operations. Installation on such a VM must use an approved personal package or a supported source. The skill neither copies nor modifies Superpowers or Orca.

## Acceptance criteria for the skill

| Scenario | Observable result |
|---|---|
| Explicit invocation and a routine question about an issue | Only the explicit invocation starts the approval process. No paid development workers start and no source files change before approval. |
| Russian conversation and Jira text | The coordinator replies in Russian. The shared specification, SDD plans, revisions and saved reports are in English. The coordinator returns any plan with non-English prose for revision before approval. |
| Different local Superpowers versions | Both teams read the same verified current release or the run pauses. If a newer release appears during the run, active teams finish on the original release. |
| Two projects and two teams | Four separate worktrees start with matching SHAs for each pair. The main checkouts and other branches stay untouched. Orca shows both leads under the current session with no extra child workspaces. |
| One team revises its plan | The other team continues. The first team starts coding only after approval of the revised plan. Evidence covers TDD, task reviews, and the final review. |
| Two concurrent runs for the same issue | Stale messages, incorrect titles, and duplicate events never open another run’s plan or start duplicate teams. |
| Lost startup response or chat restart | The coordinator reconciles state with Orca and keeps the active worker. If it cannot establish that a retry is safe, it explains why the run stopped. |
| Shared acceptance testing | Results refer to the exact HEADs. All four combinations of interchangeable provider and consumer modules are tested. A test environment failure cannot decide the winner. |
| Two blind judges | The anonymized files have identical contents, with different labels and reversed order. The first report preserves anonymity. Checks detect incorrect totals, duplicate scores, and damaged packages. |
| Failure confined to a cross-team pairing | Attributing a violation requires an example that isolates one side. If the cause remains unclear, there is no winner. |
| Authorship disclosure | Compromised assessments are discarded. Switching to open judging requires consent. |
| Ties and disqualification | A tie stands. A proven violation of a mandatory requirement disqualifies the candidate. If both candidates violate mandatory requirements, neither wins. |
| Synthesis proposal | Declining leaves both implementations intact. Approval creates a third implementation with verification of the base SHAs, a fresh review, and repeated acceptance testing. The original verdict stands. |
| Publication | The public materials contain only synthetic examples and work independently of absolute local paths and the choice of client. |

Before writing `SKILL.md`, run baseline scenarios without the skill in fresh contexts and record actual failures. After writing it, repeat the same scenarios with the skill. Test utilities using temporary Git repositories and recorded synthetic Orca responses. Complete the final check in a live Orca session with a practice issue.

**The scope of v1 excludes** a custom IDE panel, a separate server, automatic publication of solutions to Git, Jira transitions, deletion of the losing branch, automatic synthesis without consent, and automatic purchases of additional resources.
