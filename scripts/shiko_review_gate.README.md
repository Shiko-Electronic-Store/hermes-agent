# Shiko review gate

`shiko_review_gate.py` lets protected release branches require an approval without a named person. For each open pull request on a gated branch, it posts at most one *final* review per head SHA:
- **APPROVED** only when every deterministic gate passes and a reviewer model returns a strict, confident approve.
- **REQUEST_CHANGES** when the model reports blocking findings.
- **COMMENT** otherwise. A COMMENT never approves.

Independence means a separate account and a separate execution boundary. It does not mean a different person, or a guaranteed different model: the agent fleet already uses several model families, and the author's model isn't recorded per PR.

It needs only the Python standard library and the `git` CLI.

## Everything is pinned to the head SHA read at the start
- **Diff, file list and file modes:** come from `git fetch --depth=1` of exactly `merge_base` and the head SHA, then `git diff` of those two trees. Pushing, reverting or force-pushing during a review cannot change what was reviewed.
- **Commits:** come from the compare API for `merge_base...sha`. The commit count must match `total_commits`, and the file list must match the git diff exactly.
- **CI:** each required status context must:
  - be `success`;
  - not have been posted by a user (`creator` is empty);
  - point at `/{repo}/actions/runs/N`.

  Run N must be a successful run of a workflow listed in `ci_workflows`, for an event listed in `ci_events`, with `head_sha == sha`. A user posting a fake "success" status is rejected.
- **Just before posting:** the PR is read again. Head, base branch, merge base, open state and draft/WIP status must all be unchanged. An approval also re-checks CI.

## Deterministic gates
| Gate | Result when it fails |
|---|---|
| PR is open, not draft, title not `WIP:`/`[WIP]`/`Draft:`, base branch gated, merge base known | silent skip |
| CI verified as above (still pending, failed, posted by a user, not pointing at an Actions run of this repo, or no matching run) | silent skip; it is re-evaluated on the next run |
| PR author is in `allowed_authors` and is not the reviewer | final `COMMENT` |
| Every commit's author and committer email is in `allowed_commit_emails`. Unless `require_signed_commits` is false, every commit is also `verified` and signed by someone in `allowed_signers` | final `COMMENT` |
| File names: no control characters, already NFKC-normalised, no absolute paths or `..` | final `COMMENT` |
| At most `max_files` files and `max_diff_bytes` bytes | final `COMMENT` |
| No binary, symlink (`120000`) or submodule (`160000`) changes, since the model can't see their content | final `COMMENT` |
| No protected path, matched case-insensitively and checking both the old and new path of a rename | final `COMMENT` ("needs an Owner GO") |

The built-in protected paths are:
- CI and workflow config: `.forgejo/**`, `.github/**`, `.gitea/**`;
- this gate and its tests;
- files that can make CI pass without testing: `conftest.py`, `pytest.ini`, `pyproject.toml`, `setup.*`, `tox.ini`, `requirements*.txt`, `uv.lock`, `scripts/run_tests*`, `scripts/ci/**`;
- `.gitattributes`, `.gitmodules`;
- secret-like files: `.env*`, `*secret*`, `*credential*`, keys;
- CODEOWNERS.

`protected_paths` adds repo-specific ones.

**Commit emails are not proof of identity on their own.** Git emails can be set to anything. Leave `require_signed_commits` on, which is the default, unless push access to PR branches is limited to the allowed actors. In that case the email check is advisory. With signing required and commits unsigned, the gate never approves; that is the fail-closed default.

## The model
- The PR title, description, file list and diff are wrapped in `BEGIN_UNTRUSTED <nonce>` / `END_UNTRUSTED <nonce>` markers. The nonce is random and appears only in the system prompt. Marker text inside the content is defused. The model gets no tools and runs at temperature 0.
- The reply must be exactly one JSON object with `verdict`, `blocking_findings`, `summary` and `confidence`.
- **Approve:** `approve` with no findings and `confidence >= min_confidence`.
- **Transport errors** (HTTP error, timeout, dropped connection) post no review. The claim is released and a later run retries, up to `max_attempts` claims per SHA.
- **Any other unusable reply** (malformed, low confidence, extra text) gives a COMMENT review. That review is final, so a verdict can't be re-rolled.

## No-replay ledger
The ledger is stored in Forgejo, and only items written by `reviewer_login` count.
- **Reviews:** *any* review by the reviewer account on a `commit_id` makes that SHA final. Its text is not consulted, so editing a review body changes nothing.
- **Claim comment:** posted before the model call.
- **Release comment:** posted when a run stops after its claim without a verdict (transport error, PR changed, CI changed, or posting failed).

A claim with no matching release is *ambiguous*. The gate does nothing more on that SHA until the owner deletes the claim comment or a new commit is pushed.

Comments can only grant transient-error retries. Every model verdict is posted as a review, so editing or deleting comments cannot re-roll a verdict.

If two runs overlap anyway, a run that finds more than one open claim for the SHA releases its own claim and stops, so the same SHA is never reviewed twice in parallel. If the head is unchanged, a final REQUEST_CHANGES or COMMENT is still posted after toggling draft or WIP, so toggling cannot re-roll a verdict.

## Known limits
- **"CI green" doesn't prove the tests ran.** A test or source module can exit early on import, or skip itself. Files that control the test runner are protected (see above). Spotting tests that quietly do nothing is left to the model. Making CI assert a minimum number of collected tests would close most of this gap.
- **Accounts that can delete the reviewer's comments** (repo admins, and possibly writers) can remove the ambiguous-claim hold. At worst this allows extra retries after a transport error, never a second verdict. Keep agent accounts below admin.
- **The agent fleet can act as `Shiko`.** As of 2026-11-30 the WSL build copy pushes and opens PRs as `Shiko`, the same account that authors most PRs. Anything that only checks "is it `Shiko`" therefore does not separate the owner from the agents. Keep the gate repo, its secrets and the branch protection settings out of reach of every credential the agents hold, including that one.
- **Owner sign-off (decided 2026-11-30): a separate owner-only account approves the PRs the gate withholds.** This covers, for example, any PR touching `.forgejo/` or CI-control files.
  - The account (suggested name `shiko-owner`) goes on the approvals whitelist next to `shiko-review-bot`. Set it as `owner_approver`, so every withheld COMMENT names it.
  - Its password, tokens and SSH keys must never be stored on `shiko-hermes-ops`, in WSL, or anywhere else an agent runs. It must not be `Shiko`, which the agents already use.
  - Its approvals are tied to the head SHA and dismissed on a new push, just like the bot's.
- **The exact-SHA diff is the source of truth.** The compare API may also list files that were changed and later reverted. The gate only requires every reviewed path to appear there.

## Where it may run
This is the security boundary. The reviewer token and the model key must be readable only by the owner.
- **Not on `shiko-hermes-ops`.** The fleet runs there as `ubuntu`, which has passwordless sudo.
- **Not as secrets of a repo the agents can push to.** A workflow on any pushed branch could read them.
- **Use an owner-only repository** (for example `ShikoGameStore/shiko-review-gate`, with no `bots` team or bot collaborators), on a runner only the owner controls. Pin `shiko_review_gate.py` by commit SHA. An owner-only host with a systemd timer also works.

```yaml
name: review-gate
on:
  schedule: [{cron: "*/10 * * * *"}]
  workflow_dispatch: {}
permissions: {contents: read}
concurrency: {group: shiko-review-gate, cancel-in-progress: false}  # one run at a time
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
0. **Owner sign-off account.** Create `shiko-owner`, used only by the owner and only from the owner's own browser or device. Don't make it an org owner unless needed, and turn on 2FA.
1. **Reviewer account.** Create the Forgejo user `shiko-review-bot`. It must not be a site admin or a member of `bots`. Give it read access plus permission to review on each gated repo. Create a token with repository read and issue/PR write scopes.
2. **Gate repo and runner.** Create the owner-only gate repo and runner. Add the two secrets. Copy `shiko_review_gate.py` from a reviewed commit, and write a `gate.json` based on `shiko_review_gate.example.json`. Choose the reviewer model and endpoint there.
3. **Commit signing.** Either set up commit signing for every allowed actor (signing keys registered on their Forgejo accounts), or set `require_signed_commits: false` and restrict pushes to PR branches to the allowed actors.
4. **Trial run before any protection change.** Run `--dry-run --no-model --pr N` on a real open PR, then `--dry-run --pr N`. Check the logs against the live-API assumptions below. If any assumption fails, the gate never approves, and enabling protection would block every merge.
5. **Branch protection** on each gated branch:
   - required approvals: 1
   - approvals whitelist: `shiko-review-bot` and the owner-only account (`shiko-owner`), nobody else
   - dismiss stale approvals: on
   - block on rejected reviews: on
   - required status check: the CI context
   - block merge on outdated branch: on
6. **Go live.** Let the schedule take over and run the acceptance checks below.

## Live-API assumptions (tested only against fakes; confirm in step 4)
- `GET /repos/{r}/pulls/{n}` returns `merge_base`.
- Commits from `GET /repos/{r}/compare/{base}...{head}` carry `commit.author.email`, `commit.committer.email` and `commit.verification.{verified,signer.username}`. Without `verification`, set `require_signed_commits: false` deliberately.
- `GET /repos/{r}/actions/runs?head_sha=` returns `workflow_runs[]` with `html_url`, `status`, `workflow_id`, `event`, and `head_sha` or `commit_sha`.
- In the combined status, Actions-posted entries have an empty `creator`, and `target_url` is `/{repo}/actions/runs/N/...`. Confirmed on 2026-11-30 for runs 86 and 88.
- `git fetch --depth=1 https://.../{repo}.git <sha>` with an `Authorization: token` header works for both the head and the merge base. The tests only exercise `file://`.

## Acceptance checks only the owner can run
- [ ] An approval from `Shiko` or `shiko-storeops-bot` does not satisfy the protection rule. An approval from `shiko-owner` or `shiko-review-bot` does.
- [ ] No credential for `shiko-owner` exists on `shiko-hermes-ops`, in WSL, or in any agent profile.
- [ ] A gate approval is dismissed when a new commit is pushed, and when the PR is retargeted to another branch.
- [ ] `shiko-review-bot` can't approve a PR it authored. The gate also refuses this.
- [ ] Neither secret exists anywhere on `shiko-hermes-ops`, and neither is readable by any `bots` account.
- [ ] On the live instance, `GET /repos/{repo}/actions/runs?head_sha=...` returns `head_sha` and `html_url`. Without them the gate never approves.

## Approved-actor policy (owner decision)
The owner's standing rule allows cross-agent approval only where the project's approved-actor policy permits it.
- Setting `allowed_authors`, `allowed_commit_emails`, `allowed_signers` and the approvals whitelist above *is* that policy.
- Merging this code does not enable the gate; the owner enables it by completing the setup steps.
