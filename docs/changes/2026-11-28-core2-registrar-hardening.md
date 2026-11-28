# 2026-11-28 — Core decision registrar hardening

Scope: dormant registrar and HTTP cache controls only; no storage provisioned or flags enabled. Core registrar schema v2 preserves verified revocation evidence and the original recording actor. It rejects a v1 or partial store rather than rewriting it. If unexpected existing storage is found, keep the feature off and arrange a separately reviewed migration.

`RevocationVerifier.verify_revocation` now resolves the target from the verified original decision using the reference and expected scope. In-tree implementations are the deny-by-default adapter and two test doubles; no runtime migration adapter is supplied. The first registrar remains in audit history even when an independently entitled operator retries the same verified decision. A typed readback 503 after a commit may still represent a durable receipt; exact retry does not create a duplicate. The scoped miss-path query is not a constant-time guarantee.

The dashboard marks routing responses under the registrar namespace `no-store`. The registrar is still disabled with deny-all adapters and no repository by default. That boundary must remain unchanged until separate release and activation approval.
