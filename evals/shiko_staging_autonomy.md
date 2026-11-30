# Shiko staging autonomy rehearsal

Run from the repository root with `python -m evals.shiko_staging_autonomy -v`.

The fixture walks a normal release, review or CI holds, stale revisions, wrong identities, scope
changes, replay, failed health checks and unverified rollback. It makes no changes to Forgejo or a
deployment target and reads no credentials. The fixture's names are not actual grants or targets.

Before adapting this into a staging integration, verify the real protected branch, disposable
staging target, and separate developer, independent reviewer, and release identities. Bind trusted
review and CI records to the candidate and target base, and the deployment artifact to the
verified merge. Exercise the denied cases again in staging. Do not let a profile mint its own
permissions, impersonate a human approver, or interpret an unresolved Jev hold as a pass.
Keep this rehearsal out of any production release workflow.

## Disposable integration fixture

Run `python -m evals.shiko_staging_integration` from the repository root.
It creates a temporary Git repository with no remotes, makes a real local merge, and serves the
selected artifact via a temporary loopback-only health endpoint. It checks promotion, a failing
health check followed by verified rollback, and a review hold with neither merge nor deploy.
All resources are scoped to a temporary directory and removed after the run. Review and CI evidence
are fixture data. No Hermes agent, Forgejo approval, or actual staging deployment is exercised.
