-- =====================================================================
-- Parametric Marketplace: PostgreSQL schema DRAFT (design deliverable)
-- Target: PostgreSQL 14+. Owned by the backend repo (Alembic will
-- implement it). This file is the reference for review, not a migration.
-- All seed/product data elsewhere in the docs is PLACEHOLDER data.
-- =====================================================================

BEGIN;

-- ---------------------------------------------------------------------
-- Shared helper: maintain updated_at
-- ---------------------------------------------------------------------
CREATE FUNCTION set_updated_at() RETURNS trigger AS $$
BEGIN
    NEW.updated_at := now();
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

-- ---------------------------------------------------------------------
-- 1. Identity and access
-- ---------------------------------------------------------------------
CREATE TABLE users (
    id            UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    name          TEXT        NOT NULL,
    email         TEXT        NOT NULL,
    password_hash TEXT        NOT NULL,
    role          TEXT        NOT NULL DEFAULT 'CUSTOMER'
                  CHECK (role IN ('CUSTOMER', 'ADMIN')),
    is_active     BOOLEAN     NOT NULL DEFAULT TRUE,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX ux_users_email_lower ON users (lower(email));

-- Rotating refresh tokens. Only the SHA-256 hash is stored. A reused (already replaced) token
-- revokes the whole family.
CREATE TABLE refresh_tokens (
    id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id     UUID        NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    family_id   UUID        NOT NULL,
    token_hash  BYTEA       NOT NULL UNIQUE,
    expires_at  TIMESTAMPTZ NOT NULL,
    used_at     TIMESTAMPTZ,
    revoked_at  TIMESTAMPTZ,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK (expires_at > created_at)
);
CREATE INDEX ix_refresh_tokens_user   ON refresh_tokens (user_id);
CREATE INDEX ix_refresh_tokens_family ON refresh_tokens (family_id);

-- ---------------------------------------------------------------------
-- 2. Product catalog and configuration
-- ---------------------------------------------------------------------
CREATE TABLE products (
    id                       UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    code                     TEXT        NOT NULL UNIQUE,
    name                     TEXT        NOT NULL,
    description              TEXT,
    category                 TEXT,
    product_type             TEXT        NOT NULL DEFAULT 'SELLABLE'
                             CHECK (product_type IN ('SELLABLE', 'COMPONENT')),
    image_reference          TEXT,
    -- Logical template id resolved by the CAD worker allowlist. Never a path.
    inventor_template_id      TEXT,
    inventor_template_version TEXT,
    is_active                BOOLEAN     NOT NULL DEFAULT TRUE,
    created_at               TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at               TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK (product_type = 'COMPONENT' OR inventor_template_id IS NOT NULL)
);

CREATE TABLE product_parameters (
    id                       UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    product_id               UUID        NOT NULL REFERENCES products (id) ON DELETE CASCADE,
    name                     TEXT        NOT NULL,        -- stable key used in configuration JSON and formulas
    display_name             TEXT        NOT NULL,
    inventor_parameter_name  TEXT,                        -- mapping to the Inventor parameter
    data_type                TEXT        NOT NULL
                             CHECK (data_type IN ('NUMBER', 'INTEGER', 'ENUM', 'BOOLEAN')),
    default_value            JSONB,
    min_value                NUMERIC(18,4),
    max_value                NUMERIC(18,4),
    step_value               NUMERIC(18,4) CHECK (step_value IS NULL OR step_value > 0),
    unit                     TEXT,
    options                  JSONB,                       -- ENUM: array of {value,label}
    is_required              BOOLEAN     NOT NULL DEFAULT TRUE,
    display_order            INTEGER     NOT NULL DEFAULT 0,
    UNIQUE (product_id, name),
    CHECK (name ~ '^[a-z][a-z0-9_]*$'),
    CHECK (min_value IS NULL OR max_value IS NULL OR min_value <= max_value),
    CHECK (data_type <> 'ENUM' OR (options IS NOT NULL AND jsonb_typeof(options) = 'array')),
    CHECK (data_type IN ('NUMBER', 'INTEGER') OR (min_value IS NULL AND max_value IS NULL AND step_value IS NULL))
);

-- ---------------------------------------------------------------------
-- 3. Materials, stock and prices (single global stock location, A-05)
-- ---------------------------------------------------------------------
CREATE TABLE materials (
    id                         UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    code                       TEXT          NOT NULL UNIQUE,
    name                       TEXT          NOT NULL,
    description                TEXT,
    unit                       TEXT          NOT NULL,       -- e.g. 'kg', 'm', 'unit'
    on_hand_quantity           NUMERIC(18,4) NOT NULL DEFAULT 0 CHECK (on_hand_quantity >= 0),
    reserved_quantity          NUMERIC(18,4) NOT NULL DEFAULT 0 CHECK (reserved_quantity >= 0),
    -- NULL = unknown lead time (never treated as zero). Working days.
    procurement_lead_time_days NUMERIC(8,2)  CHECK (procurement_lead_time_days IS NULL OR procurement_lead_time_days >= 0),
    is_active                  BOOLEAN       NOT NULL DEFAULT TRUE,
    created_at                 TIMESTAMPTZ   NOT NULL DEFAULT now(),
    updated_at                 TIMESTAMPTZ   NOT NULL DEFAULT now(),
    CHECK (reserved_quantity <= on_hand_quantity)
);

CREATE TABLE material_prices (
    id             UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    material_id    UUID          NOT NULL REFERENCES materials (id) ON DELETE RESTRICT,
    unit_price     NUMERIC(18,4) NOT NULL CHECK (unit_price >= 0),
    currency       CHAR(3)       NOT NULL CHECK (currency ~ '^[A-Z]{3}$'),
    effective_from TIMESTAMPTZ   NOT NULL,
    created_by     UUID          NOT NULL REFERENCES users (id) ON DELETE RESTRICT,
    note           TEXT,
    created_at     TIMESTAMPTZ   NOT NULL DEFAULT now(),
    UNIQUE (material_id, effective_from)
);
-- Current price = row with the greatest effective_from <= now(). Rows are never updated.

CREATE TABLE pricing_parameters (
    id             UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    key            TEXT          NOT NULL,   -- e.g. 'labor_rate_per_day.FABRICATION' (see phase2 doc)
    value          NUMERIC(18,6) NOT NULL,
    unit           TEXT,
    description    TEXT,
    effective_from TIMESTAMPTZ   NOT NULL,
    created_by     UUID          NOT NULL REFERENCES users (id) ON DELETE RESTRICT,
    created_at     TIMESTAMPTZ   NOT NULL DEFAULT now(),
    UNIQUE (key, effective_from)
);

CREATE TABLE transport_rates (
    id             UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    country_code   CHAR(2)       NOT NULL CHECK (country_code ~ '^[A-Z]{2}$'),
    region_code    TEXT,
    -- NULL = unknown, which yields "estimate unavailable".
    duration_days  NUMERIC(8,2)  CHECK (duration_days IS NULL OR duration_days >= 0),
    price          NUMERIC(18,2) CHECK (price IS NULL OR price >= 0),
    currency       CHAR(3)       NOT NULL CHECK (currency ~ '^[A-Z]{3}$'),
    is_active      BOOLEAN       NOT NULL DEFAULT TRUE,
    updated_at     TIMESTAMPTZ   NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX ux_transport_rates_dest ON transport_rates (country_code, COALESCE(region_code, ''));

CREATE TABLE admin_audit_log (
    id             UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    actor_user_id  UUID        NOT NULL REFERENCES users (id) ON DELETE RESTRICT,
    action         TEXT        NOT NULL,
    entity_type    TEXT        NOT NULL,
    entity_id      TEXT        NOT NULL,
    before_value   JSONB,
    after_value    JSONB,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- ---------------------------------------------------------------------
-- 4. Product composition (BOM) and production operations
-- ---------------------------------------------------------------------
CREATE TABLE product_components (
    id                   UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    parent_product_id    UUID        NOT NULL REFERENCES products (id) ON DELETE CASCADE,
    -- Reusable catalog component, or NULL for an internal (non-catalog) component.
    component_product_id UUID        REFERENCES products (id) ON DELETE RESTRICT,
    name                 TEXT        NOT NULL,
    quantity_formula     TEXT        NOT NULL DEFAULT '1',   -- restricted expression, see phase1/02
    is_active            BOOLEAN     NOT NULL DEFAULT TRUE,
    UNIQUE (parent_product_id, name),
    CHECK (component_product_id IS NULL OR component_product_id <> parent_product_id)
);

CREATE TABLE production_operations (
    id                   UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    -- Product that owns the operation. For an operation of a reusable component this is the component product.
    product_id           UUID        NOT NULL REFERENCES products (id) ON DELETE CASCADE,
    -- Only for operations of an internal component (component_product_id IS NULL on that row).
    product_component_id UUID        REFERENCES product_components (id) ON DELETE CASCADE,
    name                 TEXT        NOT NULL,
    operation_type       TEXT        NOT NULL
                         CHECK (operation_type IN ('FABRICATION', 'ASSEMBLY', 'PACKAGING', 'TRANSPORTATION')),
    -- FIXED uses duration_days. TRANSPORT_RATE takes the duration from transport_rates.
    duration_source      TEXT        NOT NULL DEFAULT 'FIXED'
                         CHECK (duration_source IN ('FIXED', 'TRANSPORT_RATE')),
    duration_days        NUMERIC(8,2) CHECK (duration_days IS NULL OR duration_days >= 0),  -- NULL = unknown
    condition_expr       TEXT,                    -- optional boolean expression over parameters
    sequence_hint        INTEGER     NOT NULL DEFAULT 0,   -- presentation only, never used for scheduling
    is_active            BOOLEAN     NOT NULL DEFAULT TRUE,
    CHECK (duration_source <> 'TRANSPORT_RATE' OR (operation_type = 'TRANSPORTATION' AND duration_days IS NULL))
);

CREATE TABLE operation_dependencies (
    id                      UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    predecessor_operation_id UUID NOT NULL REFERENCES production_operations (id) ON DELETE CASCADE,
    successor_operation_id   UUID NOT NULL REFERENCES production_operations (id) ON DELETE CASCADE,
    UNIQUE (predecessor_operation_id, successor_operation_id),
    CHECK (predecessor_operation_id <> successor_operation_id)
);

-- An operation may require a whole component to be finished (all terminal operations of it).
CREATE TABLE operation_component_inputs (
    id                   UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    operation_id         UUID NOT NULL REFERENCES production_operations (id) ON DELETE CASCADE,
    product_component_id UUID NOT NULL REFERENCES product_components (id) ON DELETE CASCADE,
    UNIQUE (operation_id, product_component_id)
);

CREATE TABLE operation_materials (
    id               UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    operation_id     UUID NOT NULL REFERENCES production_operations (id) ON DELETE CASCADE,
    material_id      UUID NOT NULL REFERENCES materials (id) ON DELETE RESTRICT,
    quantity_formula TEXT NOT NULL,        -- restricted expression, in the material's unit
    UNIQUE (operation_id, material_id)
);

-- ---------------------------------------------------------------------
-- 5. Quotations and snapshots
-- ---------------------------------------------------------------------
CREATE TABLE quotations (
    id                           UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id                      UUID        NOT NULL REFERENCES users (id) ON DELETE RESTRICT,
    product_id                   UUID        NOT NULL REFERENCES products (id) ON DELETE RESTRICT,
    status                       TEXT        NOT NULL DEFAULT 'PENDING'
                                 CHECK (status IN ('PENDING', 'CALCULATING', 'GENERATING_CAD', 'GENERATING_PDF',
                                                   'SENDING_EMAIL', 'SENT', 'ACCEPTED', 'EXPIRED', 'FAILED',
                                                   'REQUIRES_REVIEW')),
    -- Snapshots (immutable once status passes CALCULATING)
    configuration                JSONB       NOT NULL,     -- normalized, validated
    destination                  JSONB       NOT NULL,     -- address fields used for transport estimate
    destination_country_code     CHAR(2)     NOT NULL CHECK (destination_country_code ~ '^[A-Z]{2}$'),
    destination_region_code      TEXT,
    production_schedule_snapshot JSONB,                    -- nodes, ES/EF, critical path, assumptions
    pricing_snapshot             JSONB,                    -- inputs, rules and breakdown
    assumptions_snapshot         JSONB,                    -- calendar, policy flags, rule versions
    -- Derived summary columns (stage durations in working days)
    procurement_duration         NUMERIC(8,2),
    fabrication_duration         NUMERIC(8,2),
    assembly_duration            NUMERIC(8,2),
    packaging_duration           NUMERIC(8,2),
    transportation_duration      NUMERIC(8,2),
    estimated_total_duration     NUMERIC(8,2),
    estimate_status              TEXT        NOT NULL DEFAULT 'PENDING'
                                 CHECK (estimate_status IN ('PENDING', 'AVAILABLE', 'UNAVAILABLE')),
    estimated_delivery_date      DATE,
    total_price                  NUMERIC(18,2) CHECK (total_price IS NULL OR total_price >= 0),
    currency                     CHAR(3)     NOT NULL CHECK (currency ~ '^[A-Z]{3}$'),
    validity_days                INTEGER     NOT NULL CHECK (validity_days > 0),
    expires_at                   TIMESTAMPTZ NOT NULL,
    failure_reason               TEXT,
    created_at                   TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at                   TIMESTAMPTZ NOT NULL DEFAULT now(),
    sent_at                      TIMESTAMPTZ,
    completed_at                 TIMESTAMPTZ,
    CHECK (expires_at > created_at),
    CHECK (estimate_status <> 'AVAILABLE' OR estimated_delivery_date IS NOT NULL)
);

CREATE TABLE quotation_materials (
    id                      UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    quotation_id            UUID          NOT NULL REFERENCES quotations (id) ON DELETE CASCADE,
    material_id             UUID          NOT NULL REFERENCES materials (id) ON DELETE RESTRICT,
    material_code           TEXT          NOT NULL,       -- snapshot
    material_name           TEXT          NOT NULL,       -- snapshot
    unit                    TEXT          NOT NULL,       -- snapshot
    required_quantity       NUMERIC(18,4) NOT NULL CHECK (required_quantity >= 0),
    stock_available_quantity NUMERIC(18,4) NOT NULL CHECK (stock_available_quantity >= 0),  -- assumed at quote time
    planned_stock_quantity  NUMERIC(18,4) NOT NULL CHECK (planned_stock_quantity >= 0),     -- min(required, available)
    missing_quantity        NUMERIC(18,4) NOT NULL CHECK (missing_quantity >= 0),
    procurement_lead_time_days NUMERIC(8,2) CHECK (procurement_lead_time_days IS NULL OR procurement_lead_time_days >= 0),
    unit_price              NUMERIC(18,4) NOT NULL CHECK (unit_price >= 0),   -- snapshot
    subtotal                NUMERIC(18,4) NOT NULL CHECK (subtotal >= 0),
    UNIQUE (quotation_id, material_id),
    CHECK (planned_stock_quantity + missing_quantity = required_quantity)
);

-- ---------------------------------------------------------------------
-- 6. Confirmation tokens, orders and reservations
-- ---------------------------------------------------------------------
CREATE TABLE confirmation_tokens (
    id            UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    quotation_id  UUID        NOT NULL REFERENCES quotations (id) ON DELETE CASCADE,
    token_hash    BYTEA       NOT NULL UNIQUE,     -- SHA-256 of a >=256-bit random token. Raw token only in the email
    expires_at    TIMESTAMPTZ NOT NULL,
    used_at       TIMESTAMPTZ,
    revoked_at    TIMESTAMPTZ,
    last_outcome  TEXT        CHECK (last_outcome IN ('CONFIRMED', 'REJECTED_EXPIRED', 'REJECTED_STOCK', 'REJECTED_STATUS')),
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);
-- At most one live token per quotation.
CREATE UNIQUE INDEX ux_confirmation_tokens_live ON confirmation_tokens (quotation_id) WHERE revoked_at IS NULL;

CREATE TABLE orders (
    id            UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    quotation_id  UUID        NOT NULL UNIQUE REFERENCES quotations (id) ON DELETE RESTRICT,  -- idempotency guard
    user_id       UUID        NOT NULL REFERENCES users (id) ON DELETE RESTRICT,
    status        TEXT        NOT NULL DEFAULT 'CONFIRMED'
                  CHECK (status IN ('CONFIRMED', 'RESERVATION_FAILED', 'IN_PRODUCTION', 'COMPLETED', 'CANCELLED')),
    confirmed_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    cancelled_at  TIMESTAMPTZ,
    completed_at  TIMESTAMPTZ,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE inventory_reservations (
    id           UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    order_id     UUID          NOT NULL REFERENCES orders (id) ON DELETE RESTRICT,
    material_id  UUID          NOT NULL REFERENCES materials (id) ON DELETE RESTRICT,
    quantity     NUMERIC(18,4) NOT NULL CHECK (quantity > 0),
    status       TEXT          NOT NULL DEFAULT 'ACTIVE'
                 CHECK (status IN ('ACTIVE', 'RELEASED', 'CONSUMED', 'EXPIRED')),
    reserved_at  TIMESTAMPTZ   NOT NULL DEFAULT now(),
    released_at  TIMESTAMPTZ,
    consumed_at  TIMESTAMPTZ,
    UNIQUE (order_id, material_id)
);

-- ---------------------------------------------------------------------
-- 7. Jobs (PostgreSQL queue) and email audit
-- ---------------------------------------------------------------------
CREATE TABLE jobs (
    id               UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    job_type         TEXT        NOT NULL
                     CHECK (job_type IN ('CALCULATE_QUOTATION', 'GENERATE_CAD_PDF', 'SEND_QUOTATION_EMAIL',
                                         'CLEANUP_TEMP_PDF', 'EXPIRE_QUOTATIONS', 'SEND_ORDER_CONFIRMATION_EMAIL')),
    worker_type      TEXT        NOT NULL CHECK (worker_type IN ('BACKEND', 'CAD')),
    quotation_id     UUID        REFERENCES quotations (id) ON DELETE CASCADE,
    order_id         UUID        REFERENCES orders (id) ON DELETE CASCADE,
    status           TEXT        NOT NULL DEFAULT 'PENDING'
                     CHECK (status IN ('PENDING', 'PROCESSING', 'SUCCEEDED', 'FAILED', 'DEAD')),
    idempotency_key  TEXT        NOT NULL UNIQUE,
    payload          JSONB       NOT NULL DEFAULT '{}'::jsonb,
    result           JSONB,
    attempts         INTEGER     NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    max_attempts     INTEGER     NOT NULL DEFAULT 5 CHECK (max_attempts > 0),
    available_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    locked_at        TIMESTAMPTZ,
    locked_by        TEXT,
    last_error       TEXT,
    completed_at     TIMESTAMPTZ,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK (status <> 'PROCESSING' OR (locked_at IS NOT NULL AND locked_by IS NOT NULL))
);

CREATE TABLE email_logs (
    id                  UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    quotation_id        UUID        REFERENCES quotations (id) ON DELETE SET NULL,
    order_id            UUID        REFERENCES orders (id) ON DELETE SET NULL,
    job_id              UUID        REFERENCES jobs (id) ON DELETE SET NULL,
    recipient           TEXT        NOT NULL,
    message_type        TEXT        NOT NULL CHECK (message_type IN ('QUOTATION', 'ORDER_CONFIRMATION')),
    delivery_mode       TEXT        NOT NULL DEFAULT 'ATTACHMENT' CHECK (delivery_mode IN ('ATTACHMENT', 'DOWNLOAD_LINK')),
    status              TEXT        NOT NULL DEFAULT 'PENDING' CHECK (status IN ('PENDING', 'ACCEPTED', 'FAILED')),
    attempt             INTEGER     NOT NULL DEFAULT 1 CHECK (attempt > 0),
    provider_message_id TEXT,
    accepted_at         TIMESTAMPTZ,
    error_details       TEXT,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- ---------------------------------------------------------------------
-- 8. Indexes (FKs, status, expiry, job availability, user history)
-- ---------------------------------------------------------------------
CREATE INDEX ix_product_parameters_product       ON product_parameters (product_id, display_order);
CREATE INDEX ix_material_prices_lookup           ON material_prices (material_id, effective_from DESC);
CREATE INDEX ix_pricing_parameters_lookup        ON pricing_parameters (key, effective_from DESC);
CREATE INDEX ix_product_components_parent        ON product_components (parent_product_id);
CREATE INDEX ix_product_components_component     ON product_components (component_product_id);
CREATE INDEX ix_operations_product               ON production_operations (product_id);
CREATE INDEX ix_operations_component             ON production_operations (product_component_id);
CREATE INDEX ix_op_deps_successor                ON operation_dependencies (successor_operation_id);
CREATE INDEX ix_op_comp_inputs_component         ON operation_component_inputs (product_component_id);
CREATE INDEX ix_operation_materials_material     ON operation_materials (material_id);
CREATE INDEX ix_quotations_user_history          ON quotations (user_id, created_at DESC);
CREATE INDEX ix_quotations_product               ON quotations (product_id);
CREATE INDEX ix_quotations_status                ON quotations (status);
CREATE INDEX ix_quotations_expiry_open           ON quotations (expires_at) WHERE status IN ('SENT', 'SENDING_EMAIL');
CREATE INDEX ix_quotation_materials_material     ON quotation_materials (material_id);
CREATE INDEX ix_confirmation_tokens_quotation    ON confirmation_tokens (quotation_id);
CREATE INDEX ix_orders_user_history              ON orders (user_id, created_at DESC);
CREATE INDEX ix_orders_status                    ON orders (status);
CREATE INDEX ix_reservations_material_active     ON inventory_reservations (material_id) WHERE status = 'ACTIVE';
CREATE INDEX ix_jobs_claim                       ON jobs (worker_type, available_at) WHERE status = 'PENDING';
CREATE INDEX ix_jobs_stuck                       ON jobs (locked_at) WHERE status = 'PROCESSING';
CREATE INDEX ix_jobs_quotation                   ON jobs (quotation_id);
CREATE INDEX ix_jobs_order                       ON jobs (order_id);
CREATE INDEX ix_email_logs_quotation             ON email_logs (quotation_id);
CREATE INDEX ix_email_logs_order                 ON email_logs (order_id);
CREATE INDEX ix_audit_entity                     ON admin_audit_log (entity_type, entity_id, created_at DESC);

-- ---------------------------------------------------------------------
-- 9. Triggers
-- ---------------------------------------------------------------------
DO $$
DECLARE t TEXT;
BEGIN
    FOREACH t IN ARRAY ARRAY['users', 'products', 'materials', 'transport_rates', 'quotations', 'orders', 'jobs']
    LOOP
        EXECUTE format('CREATE TRIGGER trg_%I_updated_at BEFORE UPDATE ON %I
                        FOR EACH ROW EXECUTE FUNCTION set_updated_at()', t, t);
    END LOOP;
END $$;

-- Snapshots are immutable after calculation (source plan: later admin changes must not alter quotations).
CREATE FUNCTION quotation_snapshot_guard() RETURNS trigger AS $$
BEGIN
    IF OLD.status IN ('GENERATING_CAD', 'GENERATING_PDF', 'SENDING_EMAIL', 'SENT', 'ACCEPTED', 'EXPIRED')
       AND (NEW.configuration, NEW.destination, NEW.production_schedule_snapshot, NEW.pricing_snapshot,
            NEW.assumptions_snapshot, NEW.total_price, NEW.currency, NEW.expires_at, NEW.estimated_delivery_date)
           IS DISTINCT FROM
           (OLD.configuration, OLD.destination, OLD.production_schedule_snapshot, OLD.pricing_snapshot,
            OLD.assumptions_snapshot, OLD.total_price, OLD.currency, OLD.expires_at, OLD.estimated_delivery_date)
    THEN
        RAISE EXCEPTION 'quotation % snapshot is immutable in status %', OLD.id, OLD.status;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER trg_quotations_snapshot_guard BEFORE UPDATE ON quotations
    FOR EACH ROW EXECUTE FUNCTION quotation_snapshot_guard();

CREATE FUNCTION quotation_materials_guard() RETURNS trigger AS $$
DECLARE s TEXT;
BEGIN
    SELECT status INTO s FROM quotations WHERE id = COALESCE(OLD.quotation_id, NEW.quotation_id);
    IF s NOT IN ('PENDING', 'CALCULATING') THEN
        RAISE EXCEPTION 'quotation_materials are immutable once quotation status is %', s;
    END IF;
    RETURN COALESCE(NEW, OLD);
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER trg_quotation_materials_guard BEFORE UPDATE OR DELETE ON quotation_materials
    FOR EACH ROW EXECUTE FUNCTION quotation_materials_guard();

COMMIT;
