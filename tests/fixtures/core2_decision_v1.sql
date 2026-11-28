-- Schema-only SQLite dump from the dormant registrar at bbe023a6.
BEGIN TRANSACTION;
CREATE TABLE meta (k TEXT PRIMARY KEY, v TEXT NOT NULL);
INSERT INTO "meta" VALUES('schema_version','1');
CREATE TABLE receipts (
    receipt_id TEXT PRIMARY KEY,
    schema_version INTEGER NOT NULL,
    decision_issuer TEXT NOT NULL,
    decision_id TEXT NOT NULL,
    original_actor TEXT NOT NULL,
    reg_issuer TEXT NOT NULL,
    reg_provider TEXT NOT NULL,
    reg_user_id TEXT NOT NULL,
    reg_subject TEXT NOT NULL,
    tenant TEXT NOT NULL,
    profile TEXT NOT NULL,
    board TEXT NOT NULL,
    card_id TEXT NOT NULL,
    case_action TEXT NOT NULL,
    card_revision TEXT NOT NULL,
    verbatim_digest TEXT NOT NULL,
    evidence_ref TEXT NOT NULL,
    evidence_digest TEXT NOT NULL,
    verified_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    created_at REAL NOT NULL,
    binding TEXT NOT NULL,
    UNIQUE (decision_issuer, decision_id)
);
CREATE TABLE revocations (
    revocation_row_id TEXT PRIMARY KEY,
    receipt_id TEXT NOT NULL REFERENCES receipts(receipt_id),
    rev_issuer TEXT NOT NULL,
    rev_decision_id TEXT NOT NULL,
    reg_issuer TEXT NOT NULL,
    reg_provider TEXT NOT NULL,
    reg_user_id TEXT NOT NULL,
    tenant TEXT NOT NULL,
    profile TEXT NOT NULL,
    board TEXT NOT NULL,
    card_id TEXT NOT NULL,
    case_action TEXT NOT NULL,
    card_revision TEXT NOT NULL,
    created_at REAL NOT NULL,
    UNIQUE (rev_issuer, rev_decision_id)
);
COMMIT;
