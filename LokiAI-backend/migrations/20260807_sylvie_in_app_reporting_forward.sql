-- SylvieAI in-app reporting: local receipt ownership and accepted reply history.
--
-- SylvieAI remains the system of record for report status and clarification
-- questions. These rows retain the receipt and signing identity needed to
-- refresh that upstream thread; they are not a competing local inbox.
-- Safe to run repeatedly.

CREATE TABLE IF NOT EXISTS sylvie_reports (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    account_id TEXT NOT NULL,
    signing_role TEXT NOT NULL,
    request_id TEXT NOT NULL,
    receipt_id TEXT NOT NULL,
    request_kind TEXT NOT NULL,
    user_text TEXT NOT NULL,
    app_route TEXT NOT NULL,
    case_reference TEXT,
    delivery_status TEXT NOT NULL DEFAULT 'pending',
    status TEXT,
    last_clarification_id TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    CONSTRAINT sylvie_reports_request_id_unique UNIQUE (request_id),
    CONSTRAINT sylvie_reports_receipt_id_unique UNIQUE (receipt_id),
    CONSTRAINT sylvie_reports_request_kind_check
        CHECK (request_kind IN ('issue_report', 'change_request', 'question')),
    CONSTRAINT sylvie_reports_delivery_status_check
        CHECK (delivery_status IN ('pending', 'delivered', 'failed')),
    CONSTRAINT sylvie_reports_status_check
        CHECK (
            status IS NULL
            OR status IN ('received', 'needs_clarification', 'in_progress', 'resolved')
        ),
    CONSTRAINT sylvie_reports_user_text_length_check
        CHECK (char_length(user_text) BETWEEN 8 AND 10000),
    CONSTRAINT sylvie_reports_request_id_contract_check
        CHECK (
            char_length(request_id) BETWEEN 16 AND 128
            AND request_id ~ '^[A-Za-z0-9_-]{16,128}$'
        ),
    CONSTRAINT sylvie_reports_receipt_id_contract_check
        CHECK (
            char_length(receipt_id) BETWEEN 32 AND 128
            AND receipt_id ~ '^[A-Za-z0-9_-]{32,128}$'
        ),
    CONSTRAINT sylvie_reports_account_id_check
        CHECK (
            char_length(account_id) BETWEEN 1 AND 256
            AND account_id !~ '[[:cntrl:]]'
        ),
    CONSTRAINT sylvie_reports_signing_role_check
        CHECK (
            char_length(signing_role) BETWEEN 1 AND 256
            AND signing_role !~ '[[:cntrl:]]'
        ),
    CONSTRAINT sylvie_reports_app_route_check
        CHECK (
            char_length(app_route) BETWEEN 1 AND 2048
            AND app_route ~ '^/'
            AND app_route !~ '[[:cntrl:]]'
        )
);

CREATE INDEX IF NOT EXISTS sylvie_reports_user_created_idx
    ON sylvie_reports (user_id, created_at DESC);

-- A reply is recorded only after SylvieAI accepts it. The question and its
-- timestamp are copied from that upstream clarification so the local history
-- shows exactly what the user answered, even after the receipt advances.
CREATE TABLE IF NOT EXISTS sylvie_report_replies (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    report_id UUID NOT NULL REFERENCES sylvie_reports(id) ON DELETE CASCADE,
    clarification_id TEXT NOT NULL,
    question TEXT NOT NULL,
    asked_at TIMESTAMPTZ NOT NULL,
    answer_text TEXT NOT NULL,
    answered_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    CONSTRAINT sylvie_report_replies_report_clarification_unique
        UNIQUE (report_id, clarification_id),
    CONSTRAINT sylvie_report_replies_clarification_id_check
        CHECK (
            char_length(clarification_id) BETWEEN 1 AND 256
            AND clarification_id !~ '[[:cntrl:]]'
        ),
    CONSTRAINT sylvie_report_replies_answer_text_check
        CHECK (
            char_length(answer_text) <= 4000
            AND char_length(btrim(answer_text)) > 0
        )
);
