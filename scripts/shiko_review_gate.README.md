# Shiko review gate

`shiko_review_gate.py` reviews pull requests automatically, so protected release branches can require an approval without a named person.
- It posts at most one review per pull request and head SHA.
- It approves only when every deterministic gate passes and a reviewer model returns a strict, confident "approve".
- Anything else gets a `REQUEST_CHANGES` or a non-approving `COMMENT`.

Independence comes from a separate account and a separate execution boundary. It does not come from a different person, and it does not guarantee a different model: the agent fleet already uses several model families, and the author's model isn't recorded per PR.

## What it checks (all must pass before the model is asked)
| Gate | Failure result |
|---|---|
| PR is open, not draft, title not `WIP:`/`[WIP]`/`Draft:`, base branch is gated | silent skip |
| Every `required_contexts` CI status is `success` on the exact head SHA, and the combined state is `success` | skip while pending, `COMMENT` on failure |
| PR author is in `allowed_authors` and is not the reviewer account | `COMMENT` |
| Every commit's author and committer email is in `allowed_commit_emails`, and the head SHA is among the PR's commits | `COMMENT` |
| At most `max_files` files and `max_diff_bytes` bytes | `COMMENT` |
| No protected path is touched: built-ins (workflows, this gate and its tests, `.env`, secrets, keys, CODEOWNERS) plus `protected_paths` | `COMMENT` ("needs an Owner GO") |

The model gets the diff with the PR title, description and diff marked as untrusted data, no tools, and temperature 0. Its reply must be exactly one JSON object with `verdict`, `blocking_findings`, `summary` and `confidence`.
- **Approve:** `verdict: "approve"`, no findings, and `confidence >= min_confidence`.
- **Request changes:** `verdict: "request_changes"`.
- **Anything else** (low confidence, extra text, wrong keys, a timeout) gets `COMMENT`, with no approval.

Just before it posts, the gate re-reads the PR. It aborts if the head SHA moved, the PR became draft or WIP, or (for an approval) CI is no longer green. Every review is bound to the head SHA through `commit_id`.

**No replay.** Before calling the model, the gate posts a claim comment as the reviewer account. On a later run:
- a review by the reviewer for that SHA means the SHA is done;
- a claim with no review means the earlier run was ambiguous, so the gate does nothing.

To retry, the owner deletes the claim comment or pushes a new commit.

## Where it may run
This is the security boundary. The reviewer token and the model key must be readable only by the owner.
- **Not on `shiko-hermes-ops`.** The fleet runs there as `ubuntu`, which has passwordless sudo, so any agent could read the token and approve its own PRs.
- **Not as repo secrets of a repo the agents can push to.** A workflow on any pushed branch could read them.
- **Use an owner-only repository** (for example `ShikoGameStore/shiko-review-gate`, with no `bots` team or bot collaborators). Run it on a schedule, on a runner only the owner controls. Pin the gate file by SHA. An owner-only host with a systemd timer also works.

Example scheduled workflow for that owner-only repository:

```yaml
name: review-gate
on:
  schedule: [{cron: "*/10 * * * *"}]
  workflow_dispatch: {}
permissions: {contents: read}
jobs:
  gate:
    runs-on: OWNER-ONLY-RUNNER-LABEL
    timeout-minutes: 20
    steps:
      - uses: actions/checkout@v4
        with: {persist-credentials: false}
      - run: python3 shiko_review_gate.py --config gate.json
        env:
          SHIKO_GATE_FORGEJO_TOKEN: ${{ secrets.SHIKO_GATE_FORGEJO_TOKEN }}
          SHIKO_GATE_MODEL_API_KEY: ${{ secrets.SHIKO_GATE_MODEL_API_KEY }}
```

## Owner setup
1. Create the Forgejo user `shiko-review-bot`. It must not be a site admin or a member of `bots`. Give it read access plus permission to review on each gated repo. Create a token with repository read and issue/PR write scopes.
2. Create the owner-only gate repo and runner. Add `SHIKO_GATE_FORGEJO_TOKEN` and `SHIKO_GATE_MODEL_API_KEY` as its secrets. Copy `shiko_review_gate.py` (from a reviewed commit) and a `gate.json` based on `shiko_review_gate.example.json`.
3. On each gated branch (for example `release/shiko-live-0.23.5`), set branch protection:
   - required approvals: 1
   - approvals whitelist: `shiko-review-bot` only
   - dismiss stale approvals: on
   - block on rejected reviews: on
   - required status checks: the CI context
   - block merge on outdated branch: on
4. Run once with `--dry-run --pr N`, then let the schedule take over.

## Acceptance checks only the owner can run
- [ ] An approval from `Shiko` or `shiko-storeops-bot` does not satisfy the protection rule.
- [ ] A gate approval is dismissed when a new commit is pushed.
- [ ] `shiko-review-bot` is refused when reviewing a PR it authored (the gate also refuses this).
- [ ] Neither the token nor the model key exists anywhere on `shiko-hermes-ops`, and neither is readable by any `bots` account.

## Approved-actor policy (owner decision)
The owner's standing rule allows cross-agent approval only where the project's approved-actor policy permits it.
- Setting the gate's `allowed_authors`, `allowed_commit_emails` and the approvals whitelist above *is* that policy.
- Merging the gate does not enable it; the owner enables it by completing the setup steps.
