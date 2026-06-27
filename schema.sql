-- SHS Proposals — database schema (Postgres)
-- Versioning is built in from day one so variations need no later migration.

CREATE TABLE IF NOT EXISTS proposal (
    id              BIGSERIAL PRIMARY KEY,
    number          INTEGER UNIQUE NOT NULL,
    sm8_job_uuid    TEXT NOT NULL,
    sm8_job_number  TEXT,
    customer_name   TEXT,
    customer_email  TEXT,
    title           TEXT NOT NULL,
    public_token    TEXT UNIQUE NOT NULL,
    status          TEXT NOT NULL DEFAULT 'draft',   -- draft/sent/viewed/accepted/declined/expired
    valid_until     DATE,
    price_display   TEXT NOT NULL DEFAULT 'line',     -- line/subtotals/totals/hidden
    overall_discount_pct NUMERIC(5,2) NOT NULL DEFAULT 0,  -- whole-quote discount
    is_template     BOOLEAN DEFAULT FALSE,            -- a reusable template's builder draft (no real job)
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS proposal_version (
    id              BIGSERIAL PRIMARY KEY,
    proposal_id     BIGINT NOT NULL REFERENCES proposal(id) ON DELETE CASCADE,
    version_no      INTEGER NOT NULL,
    kind            TEXT NOT NULL DEFAULT 'original',  -- original/variation
    state           TEXT NOT NULL DEFAULT 'draft',
    is_locked       BOOLEAN NOT NULL DEFAULT false,
    accepted_at     TIMESTAMPTZ,
    accepted_by     TEXT,
    accepted_ip     TEXT,
    accepted_sig    TEXT,
    accept_basis    TEXT,                              -- 'online' / 'on_behalf:PO123'
    accept_comments TEXT,                              -- customer's note at acceptance
    accept_order_ref TEXT,                             -- customer's PO / reference
    pdf_path        TEXT,
    sm8_attachment_uuid TEXT,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (proposal_id, version_no)
);

-- ---------------------------------------------------------------------------
-- Org-level catalog (Spruce "Inventory"): parts / labour / equipment, packs.
-- Lines in a quote can LINK to a catalog item (catalog_item_id) or be custom.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS catalog_item (
    id              BIGSERIAL PRIMARY KEY,
    kind            TEXT NOT NULL DEFAULT 'part',      -- part | labour | equipment
    name            TEXT NOT NULL,
    description     TEXT,
    item_code       TEXT,                              -- SM8 item_number / part number
    cost            NUMERIC(12,2) NOT NULL DEFAULT 0,  -- unit cost (Odoo-synced via SM8)
    price           NUMERIC(12,2) NOT NULL DEFAULT 0,  -- unit sell price
    default_margin_pct NUMERIC(5,2),                   -- optional margin-driven pricing
    vat_rate        NUMERIC(5,2) NOT NULL DEFAULT 20,
    always_include  BOOLEAN NOT NULL DEFAULT false,    -- auto-added to new quotes
    range_name      TEXT,                              -- equipment range grouping
    sm8_material_uuid TEXT UNIQUE,                     -- link to the SM8 price book
    active          BOOLEAN NOT NULL DEFAULT true,
    use_count       INTEGER NOT NULL DEFAULT 0,        -- 6-month SM8 usage (ranking)
    account_category TEXT,                             -- Quotient account/category (e.g. Sales)
    default_qty     NUMERIC(12,2),                     -- Quotient default quantity
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_catalog_name ON catalog_item (lower(name));
CREATE INDEX IF NOT EXISTS idx_catalog_code ON catalog_item (item_code);

CREATE TABLE IF NOT EXISTS catalog_pack (
    id              BIGSERIAL PRIMARY KEY,
    key             TEXT UNIQUE,                       -- stable key (e.g. arotherm-7kw)
    name            TEXT NOT NULL,
    description     TEXT,
    section         TEXT,                              -- Appliances / Materials / ...
    unit            TEXT NOT NULL DEFAULT 'each',      -- each | per_metre
    min_qty         NUMERIC(12,3),                     -- per-metre minimum floor (e.g. 3 m)
    pricing_mode    TEXT NOT NULL DEFAULT 'cost_plus', -- cost_plus | flat_rate
    flat_sell_price NUMERIC(12,2),                     -- fixed sell price when flat_rate
    vat_rate        NUMERIC(5,2),                      -- default VAT for this pack's lines
    parent_item_id  BIGINT REFERENCES catalog_item(id) ON DELETE SET NULL,
    active          BOOLEAN NOT NULL DEFAULT true
);
CREATE TABLE IF NOT EXISTS catalog_pack_member (
    id              BIGSERIAL PRIMARY KEY,
    pack_id         BIGINT NOT NULL REFERENCES catalog_pack(id) ON DELETE CASCADE,
    sort_order      INTEGER NOT NULL DEFAULT 0,
    catalog_item_id BIGINT REFERENCES catalog_item(id) ON DELETE SET NULL,
    heading         TEXT,                              -- fallback label if unlinked
    qty             NUMERIC(12,3) NOT NULL DEFAULT 1,  -- per unit (per metre when per_metre)
    stock_length    NUMERIC(12,3),                     -- round-up unit (3m pipe, 2m lagging)
    swap_group      TEXT,                              -- interchangeable components (swap on a quote)
    child_pack_id   BIGINT REFERENCES catalog_pack(id) ON DELETE SET NULL,  -- nesting
    margin_pct      NUMERIC(5,2),                      -- per-member margin override
    as_section      BOOLEAN NOT NULL DEFAULT false     -- nested child renders as its own lines
);
CREATE INDEX IF NOT EXISTS idx_pack_member ON catalog_pack_member(pack_id);

-- Quotient-style ordered stack of sections. A section is TEXT (heading + body)
-- or PRICING (heading + description + child line items in proposal_item).
CREATE TABLE IF NOT EXISTS proposal_section (
    id              BIGSERIAL PRIMARY KEY,
    version_id      BIGINT NOT NULL REFERENCES proposal_version(id) ON DELETE CASCADE,
    sort_order      INTEGER NOT NULL DEFAULT 0,
    kind            TEXT NOT NULL DEFAULT 'pricing',   -- text | pricing
    heading         TEXT,
    description     TEXT,
    image_path      TEXT
);
CREATE INDEX IF NOT EXISTS idx_section_version ON proposal_section(version_id);

CREATE TABLE IF NOT EXISTS proposal_item (
    id              BIGSERIAL PRIMARY KEY,
    version_id      BIGINT NOT NULL REFERENCES proposal_version(id) ON DELETE CASCADE,
    section_id      BIGINT REFERENCES proposal_section(id) ON DELETE CASCADE,
    sort_order      INTEGER NOT NULL DEFAULT 0,
    item_type       TEXT NOT NULL DEFAULT 'price',     -- price/text/subtotal
    heading         TEXT,
    description     TEXT,
    sm8_material_uuid TEXT,
    qty             NUMERIC(12,2) NOT NULL DEFAULT 1,
    unit_price      NUMERIC(12,2) NOT NULL DEFAULT 0,
    cost_price      NUMERIC(12,2) NOT NULL DEFAULT 0,
    vat_rate        NUMERIC(5,2)  NOT NULL DEFAULT 20,
    sm8_tax_rate_uuid TEXT,                            -- SM8 taxrate for billing write-back
    is_optional     BOOLEAN NOT NULL DEFAULT false,
    default_selected BOOLEAN NOT NULL DEFAULT true,
    customer_visible BOOLEAN NOT NULL DEFAULT true,
    section         TEXT,                              -- legacy group label (= section heading)
    item_code       TEXT,
    category        TEXT,                              -- Labour / Materials / Sales
    discount        NUMERIC(12,2) NOT NULL DEFAULT 0,
    editable_qty    BOOLEAN NOT NULL DEFAULT false,
    is_subscription BOOLEAN NOT NULL DEFAULT false,
    choice_group    TEXT,                              -- multiple-choice group key
    catalog_item_id BIGINT REFERENCES catalog_item(id) ON DELETE SET NULL
);

-- Spruce-style staged payment schedule (see DESIGN §6). When a version has no
-- stages, the app renders a sensible default schedule from company policy.
CREATE TABLE IF NOT EXISTS payment_stage (
    id              BIGSERIAL PRIMARY KEY,
    version_id      BIGINT NOT NULL REFERENCES proposal_version(id) ON DELETE CASCADE,
    sort_order      INTEGER NOT NULL DEFAULT 0,
    name            TEXT NOT NULL,
    description     TEXT,
    calc_type       TEXT NOT NULL DEFAULT 'pct_total', -- pct_total / pct_post_grant / fixed
    value           NUMERIC(12,2) NOT NULL DEFAULT 0,  -- percentage, or £ when calc_type=fixed
    is_grant        BOOLEAN NOT NULL DEFAULT false      -- info-only stage paid by a grant body
);

-- Org-level reusable payment-schedule templates (Settings → Payment schedules).
-- At most one default; new quotes use the default's stages (policy threshold
-- rule applies while no default is set). Stages mirror payment_stage.
CREATE TABLE IF NOT EXISTS schedule_template (
    id              BIGSERIAL PRIMARY KEY,
    name            TEXT NOT NULL,
    is_default      BOOLEAN NOT NULL DEFAULT false,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS schedule_template_stage (
    id              BIGSERIAL PRIMARY KEY,
    template_id     BIGINT NOT NULL REFERENCES schedule_template(id) ON DELETE CASCADE,
    sort_order      INTEGER NOT NULL DEFAULT 0,
    name            TEXT NOT NULL,
    description     TEXT,
    calc_type       TEXT NOT NULL DEFAULT 'pct_total',
    value           NUMERIC(12,2) NOT NULL DEFAULT 0,
    is_grant        BOOLEAN NOT NULL DEFAULT false
);
CREATE INDEX IF NOT EXISTS idx_tplstage_tpl ON schedule_template_stage(template_id);

CREATE TABLE IF NOT EXISTS proposal_event (
    id              BIGSERIAL PRIMARY KEY,
    proposal_id     BIGINT NOT NULL REFERENCES proposal(id) ON DELETE CASCADE,
    version_id      BIGINT,
    kind            TEXT NOT NULL,
    detail          TEXT,
    ip              TEXT,
    at              TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Small org-wide settings (key/value). First key: default_expiry_days —
-- how long new quotes stay valid (code default 30 when unset).
CREATE TABLE IF NOT EXISTS org_setting (
    key             TEXT PRIMARY KEY,
    value           TEXT NOT NULL,
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Org-level saved quote templates (Quotient "Copy to Template"): a reusable
-- snapshot of a quote's content. Merge tags (<Name>, <install-address>…)
-- resolve from the job at create time. Schedules stay org-level
-- (schedule_template_id, nullable → org default / policy applies).
CREATE TABLE IF NOT EXISTS org_proposal_template (
    id              BIGSERIAL PRIMARY KEY,
    name            TEXT NOT NULL,
    title           TEXT,                              -- default quote title (tags allowed)
    price_display   TEXT NOT NULL DEFAULT 'line',
    schedule_template_id BIGINT REFERENCES schedule_template(id) ON DELETE SET NULL,
    builder_pid     BIGINT,                            -- the template's editable builder draft (proposal.is_template)
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS org_proposal_template_item (
    id              BIGSERIAL PRIMARY KEY,
    template_id     BIGINT NOT NULL REFERENCES org_proposal_template(id) ON DELETE CASCADE,
    sort_order      INTEGER NOT NULL DEFAULT 0,
    item_type       TEXT NOT NULL DEFAULT 'price',
    heading         TEXT,
    description     TEXT,
    section         TEXT,
    item_code       TEXT,
    category        TEXT,
    qty             NUMERIC(12,2) NOT NULL DEFAULT 1,
    unit_price      NUMERIC(12,2) NOT NULL DEFAULT 0,
    cost_price      NUMERIC(12,2) NOT NULL DEFAULT 0,
    vat_rate        NUMERIC(5,2)  NOT NULL DEFAULT 20,
    sm8_tax_rate_uuid TEXT,
    is_optional     BOOLEAN NOT NULL DEFAULT false,
    default_selected BOOLEAN NOT NULL DEFAULT true,
    customer_visible BOOLEAN NOT NULL DEFAULT true,
    discount        NUMERIC(12,2) NOT NULL DEFAULT 0,
    editable_qty    BOOLEAN NOT NULL DEFAULT false,
    is_subscription BOOLEAN NOT NULL DEFAULT false,
    choice_group    TEXT
);
CREATE INDEX IF NOT EXISTS idx_orgtpl_item ON org_proposal_template_item(template_id);
CREATE TABLE IF NOT EXISTS org_proposal_template_component (
    id              BIGSERIAL PRIMARY KEY,
    item_id         BIGINT NOT NULL REFERENCES org_proposal_template_item(id) ON DELETE CASCADE,
    sort_order      INTEGER NOT NULL DEFAULT 0,
    heading         TEXT NOT NULL,
    qty             NUMERIC(12,2) NOT NULL DEFAULT 1,
    part_number     TEXT,
    catalog_item_id BIGINT REFERENCES catalog_item(id) ON DELETE SET NULL,  -- re-cost / swap source
    unit_cost       NUMERIC(12,2),
    unit_price      NUMERIC(12,2),
    stock_length    NUMERIC(12,3),
    swap_group      TEXT
);
CREATE INDEX IF NOT EXISTS idx_orgtpl_comp ON org_proposal_template_component(item_id);

-- Per-line attachments (Quotient's 🖼 toolbar icon): images render inline on
-- the customer page/PDF, other file types become download links. Files live
-- under config.FILES_DIR; rows cascade with the item (disk cleanup on
-- explicit delete only).
CREATE TABLE IF NOT EXISTS proposal_item_file (
    id              BIGSERIAL PRIMARY KEY,
    item_id         BIGINT NOT NULL REFERENCES proposal_item(id) ON DELETE CASCADE,
    sort_order      INTEGER NOT NULL DEFAULT 0,
    filename        TEXT NOT NULL,
    mime            TEXT,
    size_bytes      BIGINT NOT NULL DEFAULT 0,
    stored_path     TEXT NOT NULL,
    uploaded_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_itemfile_item ON proposal_item_file(item_id);

-- Bundle breakdown: when a line item is a "pack" shown as a single bundled line,
-- its included components are listed here (rendered as a bulleted breakdown).
CREATE TABLE IF NOT EXISTS proposal_item_component (
    id              BIGSERIAL PRIMARY KEY,
    item_id         BIGINT NOT NULL REFERENCES proposal_item(id) ON DELETE CASCADE,
    sort_order      INTEGER NOT NULL DEFAULT 0,
    heading         TEXT NOT NULL,
    qty             NUMERIC(12,2) NOT NULL DEFAULT 1,
    part_number     TEXT
);
CREATE INDEX IF NOT EXISTS idx_component_item ON proposal_item_component(item_id);

CREATE INDEX IF NOT EXISTS idx_item_version ON proposal_item(version_id);
CREATE INDEX IF NOT EXISTS idx_stage_version ON payment_stage(version_id);
CREATE INDEX IF NOT EXISTS idx_event_proposal ON proposal_event(proposal_id);

-- Human-facing proposal numbers
CREATE SEQUENCE IF NOT EXISTS proposal_number_seq START 1001;


-- ---------------------------------------------------------------------------
-- Pack-builder migration (idempotent — safe to re-run on existing databases).
-- ---------------------------------------------------------------------------
ALTER TABLE catalog_pack ADD COLUMN IF NOT EXISTS min_qty         NUMERIC(12,3);
ALTER TABLE catalog_pack ADD COLUMN IF NOT EXISTS pricing_mode    TEXT NOT NULL DEFAULT 'cost_plus';
ALTER TABLE catalog_pack ADD COLUMN IF NOT EXISTS flat_sell_price NUMERIC(12,2);
ALTER TABLE catalog_pack ADD COLUMN IF NOT EXISTS vat_rate        NUMERIC(5,2);
ALTER TABLE catalog_pack_member ADD COLUMN IF NOT EXISTS swap_group    TEXT;
ALTER TABLE catalog_pack_member ADD COLUMN IF NOT EXISTS child_pack_id BIGINT REFERENCES catalog_pack(id) ON DELETE SET NULL;
ALTER TABLE catalog_pack_member ADD COLUMN IF NOT EXISTS margin_pct    NUMERIC(5,2);
ALTER TABLE catalog_pack_member ADD COLUMN IF NOT EXISTS as_section    BOOLEAN NOT NULL DEFAULT false;
-- Section grouping (Jade): a 'pricing' section can be shown to the customer as
-- ONE combined block (heading + section description + one price), hiding the
-- individual labour/materials lines. New sections default to combined; the
-- per-section toggle lives in the builder. (Backfill below leaves pre-existing
-- sections itemised so live quotes are untouched.)
ALTER TABLE proposal_section ADD COLUMN IF NOT EXISTS bundle BOOLEAN NOT NULL DEFAULT true;
ALTER TABLE proposal_section ADD COLUMN IF NOT EXISTS is_terms BOOLEAN NOT NULL DEFAULT false;
-- Price Items (Quotient parity): account/category + default quantity.
ALTER TABLE catalog_item ADD COLUMN IF NOT EXISTS account_category TEXT;
ALTER TABLE catalog_item ADD COLUMN IF NOT EXISTS default_qty      NUMERIC(12,2);
ALTER TABLE proposal_item_component ADD COLUMN IF NOT EXISTS catalog_item_id BIGINT REFERENCES catalog_item(id) ON DELETE SET NULL;
ALTER TABLE proposal_item_component ADD COLUMN IF NOT EXISTS unit_cost    NUMERIC(12,2);
ALTER TABLE proposal_item_component ADD COLUMN IF NOT EXISTS unit_price   NUMERIC(12,2);
ALTER TABLE proposal_item_component ADD COLUMN IF NOT EXISTS stock_length NUMERIC(12,3);
ALTER TABLE proposal_item_component ADD COLUMN IF NOT EXISTS swap_group   TEXT;

-- ---------------------------------------------------------------------------
-- Stripe deposit collection (see deposits.py / DEPOSITS_STRIPE.md). A paid
-- deposit is recorded as a ServiceM8 jobpayment on the MAIN job (no sub-job)
-- and synced to Xero as a prepayment. This table gives webhook idempotency +
-- a local reconciliation record. UNIQUE(stripe_session_id) is the idempotency key.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS deposit_payment (
    id                    BIGSERIAL PRIMARY KEY,
    proposal_id           BIGINT NOT NULL REFERENCES proposal(id) ON DELETE CASCADE,
    version_id            BIGINT,
    stripe_session_id     TEXT UNIQUE NOT NULL,
    stripe_payment_intent TEXT,
    amount_pence          INTEGER NOT NULL,
    currency              TEXT NOT NULL DEFAULT 'gbp',
    status                TEXT NOT NULL DEFAULT 'created',  -- created/paid/recorded
    sm8_jobpayment_uuid   TEXT,
    created_at            TIMESTAMPTZ NOT NULL DEFAULT now(),
    paid_at               TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_deposit_proposal ON deposit_payment(proposal_id);

-- ---------------------------------------------------------------------------
-- Scheduled multi-stage payments (see schedule_pay.py). Each payment_stage can
-- carry a trigger so a daily sweep knows WHEN to request it:
--   manual | on_acceptance | days_before_start | before_final_day | on_completion
-- trigger_offset_days = N days before the diary date. auto_send=false makes a
-- stage wait for a manual "Send now" even when global automation is on.
-- ---------------------------------------------------------------------------
ALTER TABLE payment_stage           ADD COLUMN IF NOT EXISTS trigger TEXT NOT NULL DEFAULT 'manual';
ALTER TABLE payment_stage           ADD COLUMN IF NOT EXISTS trigger_offset_days INTEGER NOT NULL DEFAULT 0;
ALTER TABLE payment_stage           ADD COLUMN IF NOT EXISTS auto_send BOOLEAN NOT NULL DEFAULT true;
ALTER TABLE schedule_template_stage ADD COLUMN IF NOT EXISTS trigger TEXT NOT NULL DEFAULT 'manual';
ALTER TABLE schedule_template_stage ADD COLUMN IF NOT EXISTS trigger_offset_days INTEGER NOT NULL DEFAULT 0;
ALTER TABLE schedule_template_stage ADD COLUMN IF NOT EXISTS auto_send BOOLEAN NOT NULL DEFAULT true;

CREATE TABLE IF NOT EXISTS schedule_payment (
    id                  BIGSERIAL PRIMARY KEY,
    proposal_id         BIGINT NOT NULL REFERENCES proposal(id) ON DELETE CASCADE,
    version_id          BIGINT,
    stage_id            BIGINT NOT NULL REFERENCES payment_stage(id) ON DELETE CASCADE,
    trigger             TEXT,
    due_date            DATE,
    amount_pence        INTEGER NOT NULL,
    status              TEXT NOT NULL DEFAULT 'pending',   -- pending/sent/paid/skipped
    mode                TEXT,                               -- auto/manual
    stripe_session_id   TEXT UNIQUE,
    sm8_jobpayment_uuid TEXT,
    sent_at             TIMESTAMPTZ,
    paid_at             TIMESTAMPTZ,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (stage_id)
);
CREATE INDEX IF NOT EXISTS idx_schedpay_proposal ON schedule_payment(proposal_id);
CREATE INDEX IF NOT EXISTS idx_schedpay_status   ON schedule_payment(status);


-- ---------------------------------------------------------------------------
-- Suppliers (merchants we send materials price-requests / orders to).
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS supplier (
    id          BIGSERIAL PRIMARY KEY,
    name        TEXT NOT NULL,
    email       TEXT,
    notes       TEXT,
    active      BOOLEAN NOT NULL DEFAULT true,
    sort_order  INTEGER NOT NULL DEFAULT 0
);
INSERT INTO supplier (name, email, sort_order)
SELECT v.name, NULL, v.so FROM (VALUES
    ('City Plumbing', 0),
    ('PTS (Plumbing Trade Supplies)', 1),
    ('Wolseley', 2)
) AS v(name, so)
WHERE NOT EXISTS (SELECT 1 FROM supplier);

ALTER TABLE payment_stage ADD COLUMN IF NOT EXISTS trigger_configured BOOLEAN NOT NULL DEFAULT false;

ALTER TABLE proposal ADD COLUMN IF NOT EXISTS customer_address TEXT;
ALTER TABLE proposal ADD COLUMN IF NOT EXISTS site_address TEXT;

ALTER TABLE catalog_pack_member ADD COLUMN IF NOT EXISTS scale_mode TEXT NOT NULL DEFAULT 'per_metre';

-- Per-section parts margin (global default -> template -> proposal section).
-- Margin acts on materials/parts lines only; labour/text keep their own price.
ALTER TABLE proposal_section      ADD COLUMN IF NOT EXISTS default_margin_pct numeric(5,2);
ALTER TABLE org_proposal_template ADD COLUMN IF NOT EXISTS default_margin_pct numeric(5,2);
-- global default lives in org_setting key 'default_parts_margin' (e.g. '30')

-- Auto-quote settings: one row per template + a global defaults row (id 0).
-- NULL columns inherit the global default. automation_level in
-- (off|draft|draft_rfq|full).
CREATE TABLE IF NOT EXISTS autoquote_settings (
    template_id              BIGINT PRIMARY KEY,
    enabled                  BOOLEAN,
    automation_level         TEXT,
    parts_margin_pct         NUMERIC(5,2),
    trust_websearch          BOOLEAN,
    add_parts_to_db          BOOLEAN,
    new_wo_on_completed      BOOLEAN,
    rfq_supplier_id          BIGINT,
    rfq_email_template       TEXT,
    customer_email_template  TEXT,
    valid_until_days         INTEGER,
    notify_admin             BOOLEAN,
    trigger_flags            TEXT,
    trigger_categories       TEXT,
    updated_at               TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Auto-quote triggers: editable WHEN→DO rules (first match by priority wins).
CREATE TABLE IF NOT EXISTS autoquote_triggers (
    id               BIGSERIAL PRIMARY KEY,
    name             TEXT NOT NULL,
    enabled          BOOLEAN NOT NULL DEFAULT true,
    priority         INTEGER NOT NULL DEFAULT 100,
    form_uuid        TEXT,
    conditions       JSONB,
    match_category   TEXT,
    match_status     TEXT,
    template_id      BIGINT,
    automation_level TEXT,
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Marks how a proposal was created ('auto' = by the auto-quote); shown as a tag.
ALTER TABLE proposal ADD COLUMN IF NOT EXISTS source TEXT;

-- Human quote reference based on the SM8 job number: '14110', then '14110-2',
-- '14110-3' for subsequent quotes on the same job. Shown instead of the raw int.
ALTER TABLE proposal ADD COLUMN IF NOT EXISTS quote_ref TEXT;

-- Reusable text blocks ("Text Items") to drop into quotes (like Price Items).
CREATE TABLE IF NOT EXISTS text_item (
    id          BIGSERIAL PRIMARY KEY,
    heading     TEXT,
    body        TEXT,
    active      BOOLEAN NOT NULL DEFAULT true,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Files/pictures attached to a Text Item; copied onto the quote line on insert.
CREATE TABLE IF NOT EXISTS text_item_file (
    id           BIGSERIAL PRIMARY KEY,
    text_item_id BIGINT NOT NULL REFERENCES text_item(id) ON DELETE CASCADE,
    sort_order   INTEGER NOT NULL DEFAULT 0,
    filename     TEXT NOT NULL,
    mime         TEXT,
    size_bytes   BIGINT NOT NULL DEFAULT 0,
    stored_path  TEXT NOT NULL,
    uploaded_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Editable supplier email templates (price request / parts order modes).
CREATE TABLE IF NOT EXISTS supplier_email_template (
    id BIGSERIAL PRIMARY KEY, name TEXT NOT NULL, mode TEXT NOT NULL DEFAULT 'price_request',
    subject TEXT, body TEXT, active BOOLEAN NOT NULL DEFAULT true,
    is_default BOOLEAN NOT NULL DEFAULT false, updated_at TIMESTAMPTZ NOT NULL DEFAULT now());

-- ── Per-template terms + attachments on terms blocks (2026-06) ──────────────
-- Each editable org template carries its OWN set of standard-terms blocks,
-- seeded once from the global standard_terms when the template is created and
-- independent thereafter. Stored as JSON [{id, heading, body}, …]; NULL means
-- "this template predates the feature — fall back to the global terms".
ALTER TABLE org_proposal_template ADD COLUMN IF NOT EXISTS terms TEXT;

-- Files/pictures attached to a terms block in the LIBRARY (global or a
-- template's own). owner_template_id NULL = the global standard terms; a value
-- = that template's terms. block_id is the terms block's stable uuid. Copied
-- onto the quote (proposal_section_file) when a quote is created.
CREATE TABLE IF NOT EXISTS terms_block_file (
    id                 BIGSERIAL PRIMARY KEY,
    owner_template_id  BIGINT REFERENCES org_proposal_template(id) ON DELETE CASCADE,
    block_id           TEXT NOT NULL,                 -- terms block uuid
    sort_order         INTEGER NOT NULL DEFAULT 0,
    filename           TEXT NOT NULL,
    mime               TEXT,
    size_bytes         BIGINT NOT NULL DEFAULT 0,
    stored_path        TEXT NOT NULL,
    uploaded_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_termsfile_owner ON terms_block_file(owner_template_id, block_id);

-- Files/pictures shown on a quote SECTION (mirrors proposal_item_file, which
-- hangs off a line). Terms render as text sections, not item rows, so their
-- attachments live here; copied from terms_block_file when the quote is built.
CREATE TABLE IF NOT EXISTS proposal_section_file (
    id           BIGSERIAL PRIMARY KEY,
    section_id   BIGINT NOT NULL REFERENCES proposal_section(id) ON DELETE CASCADE,
    sort_order   INTEGER NOT NULL DEFAULT 0,
    filename     TEXT NOT NULL,
    mime         TEXT,
    size_bytes   BIGINT NOT NULL DEFAULT 0,
    stored_path  TEXT NOT NULL,
    uploaded_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_sectionfile_section ON proposal_section_file(section_id);

-- Auto-quote feedback / learning loop (CAPTURE-ONLY). Records the as-drafted
-- snapshot of each auto-quote ('original') and the human-finalised snapshot at
-- send/accept ('final'), with a computed diff. Feeds price-learning into the
-- catalogue and few-shot examples into the auto-quote prompt. See
-- autoquote/feedback.py. It never alters auto-quote output or send behaviour.
CREATE TABLE IF NOT EXISTS autoquote_feedback (
    id BIGSERIAL PRIMARY KEY,
    proposal_id BIGINT,
    sm8_job_number TEXT,
    job_type TEXT,
    phase TEXT NOT NULL,            -- 'original' | 'final'
    trigger TEXT,                   -- 'sent' | 'accepted' (final only)
    snapshot JSONB NOT NULL,
    deltas JSONB,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_aqfb_proposal ON autoquote_feedback(proposal_id);

ALTER TABLE proposal_version ADD COLUMN IF NOT EXISTS schedule_template_id BIGINT;
