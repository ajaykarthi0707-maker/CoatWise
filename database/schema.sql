-- ============================================================
--  CoatWise database schema (Phases 1-6)
--  Run with:  mysql -u root -p < database/schema.sql
--  or:        flask --app app init-db
-- ============================================================

CREATE DATABASE IF NOT EXISTS coatwise_db
    CHARACTER SET utf8mb4
    COLLATE utf8mb4_unicode_ci;

USE coatwise_db;

-- ------------------------------------------------------------
--  users
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS users (
    id              INT UNSIGNED NOT NULL AUTO_INCREMENT,
    full_name       VARCHAR(120) NOT NULL,
    company_name    VARCHAR(150) NOT NULL,
    email           VARCHAR(255) NOT NULL,
    phone           VARCHAR(20)  NOT NULL,
    company_address VARCHAR(500) NOT NULL,
    password_hash   VARCHAR(255) NOT NULL,
    role            ENUM('MANUFACTURER', 'DISTRIBUTOR', 'DEALER', 'ADMIN') NOT NULL,
    account_status  ENUM('PENDING', 'APPROVED', 'REJECTED', 'INACTIVE') NOT NULL DEFAULT 'PENDING',
    created_at      TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at      TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    UNIQUE KEY uq_users_email (email),
    KEY idx_users_status (account_status),
    KEY idx_users_role (role)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ------------------------------------------------------------
--  login_attempts  (failed sign-ins, used for brute-force lockout)
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS login_attempts (
    id           BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    email        VARCHAR(255) NOT NULL,
    ip_address   VARCHAR(45)  NOT NULL,
    attempted_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    KEY idx_attempts_email_time (email, attempted_at),
    KEY idx_attempts_ip_time (ip_address, attempted_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ------------------------------------------------------------
--  activity_log  (Phase 2: "recent activity" on dashboards)
--  user_id  = the account the event is about
--  actor_id = who did it; NULL when the user acted on their own account
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS activity_log (
    id         BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    user_id    INT UNSIGNED NOT NULL,
    actor_id   INT UNSIGNED NULL,
    action     VARCHAR(40)  NOT NULL,
    detail     VARCHAR(255) NULL,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    KEY idx_activity_user_time (user_id, created_at),
    KEY idx_activity_time (created_at),
    CONSTRAINT fk_activity_user FOREIGN KEY (user_id)
        REFERENCES users (id) ON DELETE CASCADE,
    CONSTRAINT fk_activity_actor FOREIGN KEY (actor_id)
        REFERENCES users (id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ============================================================
--  Phase 3: products, raw materials and formulations
--  Every record belongs to one manufacturer (users.id). The composite
--  foreign keys make the database itself refuse a formulation, or an
--  ingredient, that mixes records of two different manufacturers.
--  Units: kg, g (mass), L, ml (volume), pcs (count).
-- ============================================================

-- ------------------------------------------------------------
--  products  (the manufacturer's paint catalogue)
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS products (
    id               INT UNSIGNED NOT NULL AUTO_INCREMENT,
    manufacturer_id  INT UNSIGNED NOT NULL,
    product_code     VARCHAR(40)  NOT NULL,
    product_name     VARCHAR(150) NOT NULL,
    category         VARCHAR(80)  NOT NULL,
    paint_type       VARCHAR(80)  NOT NULL,
    description      VARCHAR(1000) NULL,
    packaging_sizes  VARCHAR(255) NOT NULL,
    unit             ENUM('kg', 'g', 'L', 'ml', 'pcs') NOT NULL,
    base_price       DECIMAL(12, 2) NOT NULL,
    -- Months from manufacture to expiry; NULL = the default for the category.
    shelf_life_months SMALLINT UNSIGNED NULL,
    status           ENUM('ACTIVE', 'INACTIVE') NOT NULL DEFAULT 'ACTIVE',
    created_at       TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at       TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    UNIQUE KEY uq_products_code (manufacturer_id, product_code),
    UNIQUE KEY uq_products_owner (id, manufacturer_id),
    KEY idx_products_category (manufacturer_id, category),
    KEY idx_products_status (manufacturer_id, status),
    CONSTRAINT fk_products_manufacturer FOREIGN KEY (manufacturer_id)
        REFERENCES users (id) ON DELETE CASCADE,
    CONSTRAINT chk_products_price CHECK (base_price >= 0)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ------------------------------------------------------------
--  raw_materials  (stock is maintained by hand until Phase 4)
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS raw_materials (
    id               INT UNSIGNED NOT NULL AUTO_INCREMENT,
    manufacturer_id  INT UNSIGNED NOT NULL,
    material_code    VARCHAR(40)  NOT NULL,
    material_name    VARCHAR(150) NOT NULL,
    category         VARCHAR(80)  NOT NULL,
    description      VARCHAR(1000) NULL,
    unit             ENUM('kg', 'g', 'L', 'ml', 'pcs') NOT NULL,
    opening_stock    DECIMAL(14, 3) NOT NULL DEFAULT 0,
    current_stock    DECIMAL(14, 3) NOT NULL DEFAULT 0,
    minimum_stock    DECIMAL(14, 3) NOT NULL DEFAULT 0,
    unit_price       DECIMAL(12, 2) NOT NULL,
    supplier_name    VARCHAR(150) NOT NULL,
    supplier_contact VARCHAR(150) NULL,
    storage_location VARCHAR(120) NULL,
    -- Set only on the five empty-bucket materials of the Packaging module (1, 2, 4, 10, 20 L).
    bucket_litres    TINYINT UNSIGNED NULL,
    status           ENUM('ACTIVE', 'INACTIVE') NOT NULL DEFAULT 'ACTIVE',
    created_at       TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at       TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    UNIQUE KEY uq_materials_code (manufacturer_id, material_code),
    UNIQUE KEY uq_materials_bucket (manufacturer_id, bucket_litres),
    UNIQUE KEY uq_materials_owner (id, manufacturer_id),
    KEY idx_materials_category (manufacturer_id, category),
    KEY idx_materials_status (manufacturer_id, status),
    CONSTRAINT fk_materials_manufacturer FOREIGN KEY (manufacturer_id)
        REFERENCES users (id) ON DELETE CASCADE,
    CONSTRAINT chk_materials_opening CHECK (opening_stock >= 0),
    CONSTRAINT chk_materials_current CHECK (current_stock >= 0),
    CONSTRAINT chk_materials_minimum CHECK (minimum_stock >= 0),
    CONSTRAINT chk_materials_price CHECK (unit_price >= 0)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ------------------------------------------------------------
--  formulations  (one row per version of a product's recipe;
--  at most one version of a product is ACTIVE at a time)
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS formulations (
    id               INT UNSIGNED NOT NULL AUTO_INCREMENT,
    manufacturer_id  INT UNSIGNED NOT NULL,
    product_id       INT UNSIGNED NOT NULL,
    formulation_name VARCHAR(150) NOT NULL,
    version_number   INT UNSIGNED NOT NULL,
    batch_quantity   DECIMAL(14, 3) NOT NULL,
    batch_unit       ENUM('kg', 'g', 'L', 'ml', 'pcs') NOT NULL,
    status           ENUM('ACTIVE', 'INACTIVE') NOT NULL DEFAULT 'ACTIVE',
    created_at       TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at       TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    UNIQUE KEY uq_formulations_version (product_id, version_number),
    UNIQUE KEY uq_formulations_owner (id, manufacturer_id),
    KEY idx_formulations_owner_status (manufacturer_id, status),
    CONSTRAINT fk_formulations_manufacturer FOREIGN KEY (manufacturer_id)
        REFERENCES users (id) ON DELETE CASCADE,
    CONSTRAINT fk_formulations_product FOREIGN KEY (product_id, manufacturer_id)
        REFERENCES products (id, manufacturer_id) ON DELETE RESTRICT,
    CONSTRAINT chk_formulations_batch CHECK (batch_quantity > 0)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ------------------------------------------------------------
--  formulation_items  (ingredients of one formulation version)
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS formulation_items (
    id               INT UNSIGNED NOT NULL AUTO_INCREMENT,
    formulation_id   INT UNSIGNED NOT NULL,
    manufacturer_id  INT UNSIGNED NOT NULL,
    raw_material_id  INT UNSIGNED NOT NULL,
    quantity         DECIMAL(14, 3) NOT NULL,
    unit             ENUM('kg', 'g', 'L', 'ml', 'pcs') NOT NULL,
    line_no          SMALLINT UNSIGNED NOT NULL,
    PRIMARY KEY (id),
    UNIQUE KEY uq_items_material (formulation_id, raw_material_id),
    KEY idx_items_material (raw_material_id),
    CONSTRAINT fk_items_formulation FOREIGN KEY (formulation_id, manufacturer_id)
        REFERENCES formulations (id, manufacturer_id) ON DELETE CASCADE,
    CONSTRAINT fk_items_material FOREIGN KEY (raw_material_id, manufacturer_id)
        REFERENCES raw_materials (id, manufacturer_id) ON DELETE RESTRICT,
    CONSTRAINT chk_items_quantity CHECK (quantity > 0)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
;

-- ============================================================
--  Phase 4: production, inventory and cost management
--  Raw material stock changes only through recorded movements
--  (inventory_transactions). Production deducts the confirmed
--  actual consumption once, when a batch is completed (or when a
--  failed batch is cancelled with its used materials written off).
-- ============================================================

-- ------------------------------------------------------------
--  production_batches  (batch_code is the unique batch ID)
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS production_batches (
    id                 INT UNSIGNED NOT NULL AUTO_INCREMENT,
    manufacturer_id    INT UNSIGNED NOT NULL,
    batch_number       INT UNSIGNED NOT NULL,
    batch_code         VARCHAR(40)  NOT NULL,
    product_id         INT UNSIGNED NOT NULL,
    formulation_id     INT UNSIGNED NOT NULL,
    planned_quantity   DECIMAL(14, 3) NOT NULL,
    actual_quantity    DECIMAL(14, 3) NULL,
    unit               ENUM('kg', 'g', 'L', 'ml', 'pcs') NOT NULL,
    status             ENUM('DRAFT', 'PLANNED', 'IN_PROGRESS', 'COMPLETED', 'CANCELLED')
                       NOT NULL DEFAULT 'DRAFT',
    progress_percent   TINYINT UNSIGNED NOT NULL DEFAULT 0,
    planned_start_date DATE NULL,
    started_at         DATETIME NULL,
    completed_at       DATETIME NULL,
    -- Last day the batch may be sold (set when it is completed; editable).
    expiry_date        DATE NULL,
    cancelled_at       DATETIME NULL,
    cancel_reason      VARCHAR(255) NULL,
    notes              VARCHAR(2000) NULL,
    created_by         INT UNSIGNED NULL,
    completed_by       INT UNSIGNED NULL,
    created_at         TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at         TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    UNIQUE KEY uq_batches_code (batch_code),
    UNIQUE KEY uq_batches_number (manufacturer_id, batch_number),
    UNIQUE KEY uq_batches_owner (id, manufacturer_id),
    KEY idx_batches_status (manufacturer_id, status),
    KEY idx_batches_completed (manufacturer_id, completed_at),
    KEY idx_batches_product (product_id),
    KEY idx_batches_formulation (formulation_id),
    CONSTRAINT fk_batches_manufacturer FOREIGN KEY (manufacturer_id)
        REFERENCES users (id) ON DELETE CASCADE,
    CONSTRAINT fk_batches_product FOREIGN KEY (product_id, manufacturer_id)
        REFERENCES products (id, manufacturer_id) ON DELETE RESTRICT,
    CONSTRAINT fk_batches_formulation FOREIGN KEY (formulation_id, manufacturer_id)
        REFERENCES formulations (id, manufacturer_id) ON DELETE RESTRICT,
    CONSTRAINT fk_batches_created_by FOREIGN KEY (created_by)
        REFERENCES users (id) ON DELETE SET NULL,
    CONSTRAINT fk_batches_completed_by FOREIGN KEY (completed_by)
        REFERENCES users (id) ON DELETE SET NULL,
    CONSTRAINT chk_batches_planned CHECK (planned_quantity > 0),
    CONSTRAINT chk_batches_actual CHECK (actual_quantity >= 0),
    CONSTRAINT chk_batches_progress CHECK (progress_percent <= 100)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ------------------------------------------------------------
--  production_consumption  (one row per ingredient of a batch:
--  the planned requirement, the confirmed actual consumption and
--  its cost at the purchase price of the moment it was deducted)
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS production_consumption (
    id                INT UNSIGNED NOT NULL AUTO_INCREMENT,
    batch_id          INT UNSIGNED NOT NULL,
    manufacturer_id   INT UNSIGNED NOT NULL,
    raw_material_id   INT UNSIGNED NOT NULL,
    line_no           SMALLINT UNSIGNED NOT NULL,
    formula_quantity  DECIMAL(14, 3) NOT NULL,
    formula_unit      ENUM('kg', 'g', 'L', 'ml', 'pcs') NOT NULL,
    planned_quantity  DECIMAL(14, 3) NOT NULL,
    unit              ENUM('kg', 'g', 'L', 'ml', 'pcs') NOT NULL,
    actual_quantity   DECIMAL(14, 3) NULL,
    unit_price        DECIMAL(12, 2) NULL,
    material_cost     DECIMAL(14, 2) NULL,
    recorded_by       INT UNSIGNED NULL,
    recorded_at       DATETIME NULL,
    deducted_at       DATETIME NULL,
    PRIMARY KEY (id),
    UNIQUE KEY uq_consumption_material (batch_id, raw_material_id),
    KEY idx_consumption_material (raw_material_id),
    CONSTRAINT fk_consumption_batch FOREIGN KEY (batch_id, manufacturer_id)
        REFERENCES production_batches (id, manufacturer_id) ON DELETE CASCADE,
    CONSTRAINT fk_consumption_material FOREIGN KEY (raw_material_id, manufacturer_id)
        REFERENCES raw_materials (id, manufacturer_id) ON DELETE RESTRICT,
    CONSTRAINT fk_consumption_recorded_by FOREIGN KEY (recorded_by)
        REFERENCES users (id) ON DELETE SET NULL,
    CONSTRAINT chk_consumption_planned CHECK (planned_quantity >= 0),
    CONSTRAINT chk_consumption_actual CHECK (actual_quantity >= 0),
    CONSTRAINT chk_consumption_cost CHECK (material_cost >= 0)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ------------------------------------------------------------
--  finished_goods_inventory  (one lot per batch and pack size,
--  counted in packs: produced = available + reserved + dispatched)
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS finished_goods_inventory (
    id                  INT UNSIGNED NOT NULL AUTO_INCREMENT,
    manufacturer_id     INT UNSIGNED NOT NULL,
    product_id          INT UNSIGNED NOT NULL,
    batch_id            INT UNSIGNED NOT NULL,
    pack_size           VARCHAR(30) NOT NULL,
    pack_quantity       DECIMAL(14, 3) NOT NULL,
    pack_unit           ENUM('kg', 'g', 'L', 'ml', 'pcs') NOT NULL,
    quantity_produced   INT UNSIGNED NOT NULL,
    quantity_available  INT UNSIGNED NOT NULL,
    quantity_reserved   INT UNSIGNED NOT NULL DEFAULT 0,
    quantity_dispatched INT UNSIGNED NOT NULL DEFAULT 0,
    manufactured_at     DATETIME NOT NULL,
    created_at          TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at          TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    UNIQUE KEY uq_goods_lot (batch_id, pack_size),
    UNIQUE KEY uq_goods_owner (id, manufacturer_id),
    KEY idx_goods_product (manufacturer_id, product_id),
    CONSTRAINT fk_goods_manufacturer FOREIGN KEY (manufacturer_id)
        REFERENCES users (id) ON DELETE CASCADE,
    CONSTRAINT fk_goods_product FOREIGN KEY (product_id, manufacturer_id)
        REFERENCES products (id, manufacturer_id) ON DELETE RESTRICT,
    CONSTRAINT fk_goods_batch FOREIGN KEY (batch_id, manufacturer_id)
        REFERENCES production_batches (id, manufacturer_id) ON DELETE RESTRICT,
    CONSTRAINT chk_goods_produced CHECK (quantity_produced > 0),
    CONSTRAINT chk_goods_pack CHECK (pack_quantity > 0),
    CONSTRAINT chk_goods_balance CHECK (
        quantity_available + quantity_reserved + quantity_dispatched = quantity_produced)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ------------------------------------------------------------
--  inventory_transactions  (stock movement history of raw
--  materials and finished goods: signed change, balance after,
--  who did it and when). A batch can deduct a material only once.
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS inventory_transactions (
    id                BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    manufacturer_id   INT UNSIGNED NOT NULL,
    item_type         ENUM('RAW_MATERIAL', 'FINISHED_GOOD') NOT NULL,
    raw_material_id   INT UNSIGNED NULL,
    finished_good_id  INT UNSIGNED NULL,
    movement_type     ENUM('OPENING', 'STOCK_EDIT', 'ADJUSTMENT_IN', 'ADJUSTMENT_OUT',
                           'PRODUCTION_CONSUMPTION', 'PRODUCTION_OUTPUT',
                           'RESERVATION', 'RESERVATION_RELEASE', 'DISPATCH',
                           'PURCHASE', 'RETURN') NOT NULL,
    quantity_change   DECIMAL(14, 3) NOT NULL,
    balance_after     DECIMAL(14, 3) NOT NULL,
    unit              VARCHAR(10) NOT NULL,
    batch_id          INT UNSIGNED NULL,
    reason            VARCHAR(255) NULL,
    performed_by      INT UNSIGNED NULL,
    created_at        DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
    PRIMARY KEY (id),
    UNIQUE KEY uq_movements_once (batch_id, raw_material_id, movement_type),
    KEY idx_movements_owner_time (manufacturer_id, created_at),
    KEY idx_movements_material (raw_material_id, created_at),
    KEY idx_movements_goods (finished_good_id),
    KEY idx_movements_type (manufacturer_id, movement_type),
    CONSTRAINT fk_movements_manufacturer FOREIGN KEY (manufacturer_id)
        REFERENCES users (id) ON DELETE CASCADE,
    CONSTRAINT fk_movements_material FOREIGN KEY (raw_material_id, manufacturer_id)
        REFERENCES raw_materials (id, manufacturer_id) ON DELETE CASCADE,
    CONSTRAINT fk_movements_goods FOREIGN KEY (finished_good_id, manufacturer_id)
        REFERENCES finished_goods_inventory (id, manufacturer_id) ON DELETE CASCADE,
    CONSTRAINT fk_movements_batch FOREIGN KEY (batch_id, manufacturer_id)
        REFERENCES production_batches (id, manufacturer_id) ON DELETE RESTRICT,
    CONSTRAINT fk_movements_user FOREIGN KEY (performed_by)
        REFERENCES users (id) ON DELETE SET NULL,
    CONSTRAINT chk_movements_balance CHECK (balance_after >= 0)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ------------------------------------------------------------
--  production_expenses  (labour, electricity and water charges
--  entered for a batch; machinery, packaging and other are
--  older types, kept for the records that use them)
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS production_expenses (
    id               INT UNSIGNED NOT NULL AUTO_INCREMENT,
    batch_id         INT UNSIGNED NOT NULL,
    manufacturer_id  INT UNSIGNED NOT NULL,
    category         ENUM('LABOUR', 'ELECTRICITY', 'MACHINERY', 'PACKAGING', 'OTHER', 'WATER') NOT NULL,
    description      VARCHAR(255) NULL,
    amount           DECIMAL(12, 2) NOT NULL,
    expense_date     DATE NULL,
    recorded_by      INT UNSIGNED NULL,
    created_at       TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at       TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    KEY idx_expenses_batch (batch_id, category),
    CONSTRAINT fk_expenses_batch FOREIGN KEY (batch_id, manufacturer_id)
        REFERENCES production_batches (id, manufacturer_id) ON DELETE CASCADE,
    CONSTRAINT fk_expenses_user FOREIGN KEY (recorded_by)
        REFERENCES users (id) ON DELETE SET NULL,
    CONSTRAINT chk_expenses_amount CHECK (amount >= 0)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ------------------------------------------------------------
--  production_costs  (cost record of each completed or
--  cancelled batch, kept as history)
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS production_costs (
    batch_id           INT UNSIGNED NOT NULL,
    manufacturer_id    INT UNSIGNED NOT NULL,
    raw_material_cost  DECIMAL(14, 2) NOT NULL,
    labour_cost        DECIMAL(14, 2) NOT NULL,
    electricity_cost   DECIMAL(14, 2) NOT NULL,
    machinery_cost     DECIMAL(14, 2) NOT NULL,
    packaging_cost     DECIMAL(14, 2) NOT NULL,
    other_cost         DECIMAL(14, 2) NOT NULL,
    water_cost         DECIMAL(14, 2) NOT NULL DEFAULT 0,
    bucket_cost        DECIMAL(14, 2) NOT NULL DEFAULT 0,
    total_cost         DECIMAL(14, 2) NOT NULL,
    quantity           DECIMAL(14, 3) NOT NULL,
    unit               ENUM('kg', 'g', 'L', 'ml', 'pcs') NOT NULL,
    cost_per_unit      DECIMAL(14, 4) NULL,
    calculated_at      TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (batch_id),
    KEY idx_costs_owner (manufacturer_id),
    CONSTRAINT fk_costs_batch FOREIGN KEY (batch_id, manufacturer_id)
        REFERENCES production_batches (id, manufacturer_id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ------------------------------------------------------------
--  production_events  (history of a batch: who did what, when)
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS production_events (
    id               INT UNSIGNED NOT NULL AUTO_INCREMENT,
    batch_id         INT UNSIGNED NOT NULL,
    manufacturer_id  INT UNSIGNED NOT NULL,
    event_type       ENUM('CREATED', 'UPDATED', 'PLANNED', 'STARTED', 'PROGRESS',
                          'CONSUMPTION_RECORDED', 'COMPLETED', 'CANCELLED',
                          'EXPENSE_ADDED', 'EXPENSE_REMOVED') NOT NULL,
    progress_percent TINYINT UNSIGNED NULL,
    note             VARCHAR(500) NULL,
    performed_by     INT UNSIGNED NULL,
    created_at       DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
    PRIMARY KEY (id),
    KEY idx_events_batch (batch_id, created_at),
    CONSTRAINT fk_events_batch FOREIGN KEY (batch_id, manufacturer_id)
        REFERENCES production_batches (id, manufacturer_id) ON DELETE CASCADE,
    CONSTRAINT fk_events_user FOREIGN KEY (performed_by)
        REFERENCES users (id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
;

-- ------------------------------------------------------------
--  Upgrade from Phase 3: materials that already hold stock get
--  an opening entry, so their movement history adds up to their
--  current stock. Runs only for materials without any history.
-- ------------------------------------------------------------
INSERT INTO inventory_transactions (manufacturer_id, item_type, raw_material_id, movement_type,
                                    quantity_change, balance_after, unit, reason, performed_by)
SELECT m.manufacturer_id, 'RAW_MATERIAL', m.id, 'OPENING', m.current_stock, m.current_stock,
       m.unit, 'Stock held before movement history began', m.manufacturer_id
FROM raw_materials m
WHERE m.current_stock > 0
  AND NOT EXISTS (SELECT 1 FROM inventory_transactions t WHERE t.raw_material_id = m.id)
;

-- ============================================================
--  Phase 5 - Quality Control and Digital Product Passports
--
--  A COMPLETED production batch is tested once. Its test takes a
--  copy of the parameters that apply (name, limits, mandatory
--  flag), so later changes to a parameter never alter a recorded
--  result. A submitted test is final: PASSED or FAILED. Only a
--  PASSED test can receive a passport, and each batch has at most
--  one passport (unique batch_id and quality_test_id).
-- ============================================================

-- ------------------------------------------------------------
--  quality_parameters  (the manufacturer's test parameters and
--  acceptable limits; product_id NULL = applies to all products,
--  a product-specific parameter with the same code overrides it)
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS quality_parameters (
    id               INT UNSIGNED NOT NULL AUTO_INCREMENT,
    manufacturer_id  INT UNSIGNED NOT NULL,
    product_id       INT UNSIGNED NULL,
    product_key      INT UNSIGNED AS (IFNULL(product_id, 0)) STORED,
    parameter_code   VARCHAR(40)  NOT NULL,
    parameter_name   VARCHAR(100) NOT NULL,
    unit             VARCHAR(20)  NULL,
    value_type       ENUM('NUMERIC', 'PASS_FAIL') NOT NULL DEFAULT 'NUMERIC',
    min_value        DECIMAL(14, 4) NULL,
    max_value        DECIMAL(14, 4) NULL,
    is_mandatory     TINYINT(1) NOT NULL DEFAULT 1,
    test_method      VARCHAR(150) NULL,
    status           ENUM('ACTIVE', 'INACTIVE') NOT NULL DEFAULT 'ACTIVE',
    created_at       TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at       TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    UNIQUE KEY uq_qparams_code (manufacturer_id, product_key, parameter_code),
    UNIQUE KEY uq_qparams_owner (id, manufacturer_id),
    KEY idx_qparams_status (manufacturer_id, status),
    KEY idx_qparams_product (product_id, manufacturer_id),
    CONSTRAINT fk_qparams_manufacturer FOREIGN KEY (manufacturer_id)
        REFERENCES users (id) ON DELETE CASCADE,
    CONSTRAINT fk_qparams_product FOREIGN KEY (product_id, manufacturer_id)
        REFERENCES products (id, manufacturer_id) ON DELETE RESTRICT,
    CONSTRAINT chk_qparams_range CHECK (min_value IS NULL OR max_value IS NULL OR min_value <= max_value),
    CONSTRAINT chk_qparams_type CHECK (value_type = 'NUMERIC' OR (min_value IS NULL AND max_value IS NULL)),
    CONSTRAINT chk_qparams_mandatory CHECK (is_mandatory IN (0, 1))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ------------------------------------------------------------
--  quality_tests  (one test per completed production batch;
--  PENDING = a completed batch without a test row yet)
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS quality_tests (
    id               INT UNSIGNED NOT NULL AUTO_INCREMENT,
    manufacturer_id  INT UNSIGNED NOT NULL,
    test_number      INT UNSIGNED NOT NULL,
    test_code        VARCHAR(40)  NOT NULL,
    batch_id         INT UNSIGNED NOT NULL,
    product_id       INT UNSIGNED NOT NULL,
    status           ENUM('IN_PROGRESS', 'PASSED', 'FAILED') NOT NULL DEFAULT 'IN_PROGRESS',
    test_date        DATE NOT NULL,
    tested_by_name   VARCHAR(120) NOT NULL,
    remarks          VARCHAR(2000) NULL,
    started_by       INT UNSIGNED NULL,
    submitted_by     INT UNSIGNED NULL,
    submitted_at     DATETIME NULL,
    created_at       TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at       TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    UNIQUE KEY uq_qtests_batch (batch_id),
    UNIQUE KEY uq_qtests_code (test_code),
    UNIQUE KEY uq_qtests_number (manufacturer_id, test_number),
    UNIQUE KEY uq_qtests_owner (id, manufacturer_id),
    KEY idx_qtests_status (manufacturer_id, status),
    KEY idx_qtests_date (manufacturer_id, test_date),
    CONSTRAINT fk_qtests_manufacturer FOREIGN KEY (manufacturer_id)
        REFERENCES users (id) ON DELETE CASCADE,
    CONSTRAINT fk_qtests_batch FOREIGN KEY (batch_id, manufacturer_id)
        REFERENCES production_batches (id, manufacturer_id) ON DELETE RESTRICT,
    CONSTRAINT fk_qtests_product FOREIGN KEY (product_id, manufacturer_id)
        REFERENCES products (id, manufacturer_id) ON DELETE RESTRICT,
    CONSTRAINT fk_qtests_started_by FOREIGN KEY (started_by)
        REFERENCES users (id) ON DELETE SET NULL,
    CONSTRAINT fk_qtests_submitted_by FOREIGN KEY (submitted_by)
        REFERENCES users (id) ON DELETE SET NULL,
    CONSTRAINT chk_qtests_final CHECK (status = 'IN_PROGRESS' OR submitted_at IS NOT NULL)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ------------------------------------------------------------
--  quality_test_results  (one row per parameter of a test, with
--  the parameter and its limits as they were when testing began)
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS quality_test_results (
    id               INT UNSIGNED NOT NULL AUTO_INCREMENT,
    test_id          INT UNSIGNED NOT NULL,
    manufacturer_id  INT UNSIGNED NOT NULL,
    parameter_id     INT UNSIGNED NOT NULL,
    line_no          SMALLINT UNSIGNED NOT NULL,
    parameter_code   VARCHAR(40)  NOT NULL,
    parameter_name   VARCHAR(100) NOT NULL,
    unit             VARCHAR(20)  NULL,
    value_type       ENUM('NUMERIC', 'PASS_FAIL') NOT NULL,
    min_value        DECIMAL(14, 4) NULL,
    max_value        DECIMAL(14, 4) NULL,
    is_mandatory     TINYINT(1) NOT NULL,
    test_method      VARCHAR(150) NULL,
    numeric_value    DECIMAL(14, 4) NULL,
    pass_fail_value  ENUM('PASS', 'FAIL') NULL,
    outcome          ENUM('PASS', 'FAIL') NULL,
    observation      VARCHAR(255) NULL,
    created_at       TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at       TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    UNIQUE KEY uq_qresults_parameter (test_id, parameter_id),
    KEY idx_qresults_parameter (parameter_id, manufacturer_id),
    CONSTRAINT fk_qresults_test FOREIGN KEY (test_id, manufacturer_id)
        REFERENCES quality_tests (id, manufacturer_id) ON DELETE CASCADE,
    CONSTRAINT fk_qresults_parameter FOREIGN KEY (parameter_id, manufacturer_id)
        REFERENCES quality_parameters (id, manufacturer_id) ON DELETE RESTRICT,
    CONSTRAINT chk_qresults_value CHECK (
        (value_type = 'NUMERIC' AND pass_fail_value IS NULL) OR
        (value_type = 'PASS_FAIL' AND numeric_value IS NULL))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ------------------------------------------------------------
--  digital_product_passports  (issued only for a PASSED test;
--  the product, batch and manufacturer details are copied in at
--  issue, so the passport keeps showing what was approved.
--  verify_token is the secret part of the public QR link)
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS digital_product_passports (
    id                    INT UNSIGNED NOT NULL AUTO_INCREMENT,
    manufacturer_id       INT UNSIGNED NOT NULL,
    passport_number       INT UNSIGNED NOT NULL,
    passport_code         VARCHAR(40)  NOT NULL,
    verify_token          CHAR(32)     NOT NULL,
    batch_id              INT UNSIGNED NOT NULL,
    quality_test_id       INT UNSIGNED NOT NULL,
    product_id            INT UNSIGNED NOT NULL,
    status                ENUM('ACTIVE', 'REVOKED') NOT NULL DEFAULT 'ACTIVE',
    manufacturer_name     VARCHAR(150) NOT NULL,
    manufacturer_address  VARCHAR(500) NOT NULL,
    product_name          VARCHAR(150) NOT NULL,
    product_code          VARCHAR(40)  NOT NULL,
    category              VARCHAR(80)  NOT NULL,
    paint_type            VARCHAR(80)  NOT NULL,
    description           VARCHAR(1000) NULL,
    packaging_sizes       VARCHAR(255) NOT NULL,
    batch_code            VARCHAR(40)  NOT NULL,
    formulation_version   INT UNSIGNED NOT NULL,
    quantity_produced     DECIMAL(14, 3) NOT NULL,
    quantity_unit         ENUM('kg', 'g', 'L', 'ml', 'pcs') NOT NULL,
    production_started_at DATETIME NULL,
    manufactured_at       DATETIME NOT NULL,
    manufacturing_date    DATE NOT NULL,
    expiry_date           DATE NULL,
    approved_at           DATETIME NOT NULL,
    issued_by             INT UNSIGNED NULL,
    issued_at             DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    revoked_at            DATETIME NULL,
    revoked_by            INT UNSIGNED NULL,
    revoke_reason         VARCHAR(255) NULL,
    verification_count    INT UNSIGNED NOT NULL DEFAULT 0,
    last_verified_at      DATETIME NULL,
    created_at            TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at            TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    UNIQUE KEY uq_passports_code (passport_code),
    UNIQUE KEY uq_passports_token (verify_token),
    UNIQUE KEY uq_passports_batch (batch_id),
    UNIQUE KEY uq_passports_test (quality_test_id),
    UNIQUE KEY uq_passports_number (manufacturer_id, passport_number),
    KEY idx_passports_status (manufacturer_id, status),
    KEY idx_passports_product (product_id, manufacturer_id),
    CONSTRAINT fk_passports_manufacturer FOREIGN KEY (manufacturer_id)
        REFERENCES users (id) ON DELETE CASCADE,
    CONSTRAINT fk_passports_batch FOREIGN KEY (batch_id, manufacturer_id)
        REFERENCES production_batches (id, manufacturer_id) ON DELETE RESTRICT,
    CONSTRAINT fk_passports_test FOREIGN KEY (quality_test_id, manufacturer_id)
        REFERENCES quality_tests (id, manufacturer_id) ON DELETE RESTRICT,
    CONSTRAINT fk_passports_product FOREIGN KEY (product_id, manufacturer_id)
        REFERENCES products (id, manufacturer_id) ON DELETE RESTRICT,
    CONSTRAINT fk_passports_issued_by FOREIGN KEY (issued_by)
        REFERENCES users (id) ON DELETE SET NULL,
    CONSTRAINT fk_passports_revoked_by FOREIGN KEY (revoked_by)
        REFERENCES users (id) ON DELETE SET NULL,
    CONSTRAINT chk_passports_expiry CHECK (expiry_date IS NULL OR expiry_date > manufacturing_date),
    CONSTRAINT chk_passports_revoked CHECK (status = 'ACTIVE' OR revoked_at IS NOT NULL)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ============================================================
--  Phase 6 - Order Management and Dispatch Management
--
--  Distributors order paint from manufacturers; dealers order it
--  from distributors. The supplier accepts an order, which
--  reserves the packs (free -> committed stock), and dispatches
--  it, which deducts them exactly once (committed -> dispatched).
--  Goods delivered to a distributor become its own stock, which
--  it sells on to dealers. Each manufacturer lot and each
--  distributor stock row keeps
--      received/produced = available + reserved + dispatched,
--  so free stock (available) never goes below zero.
-- ============================================================

-- ------------------------------------------------------------
--  distributor_stock  (a distributor's packs, one row per
--  manufacturer lot it received, so the batch stays traceable)
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS distributor_stock (
    id                  INT UNSIGNED NOT NULL AUTO_INCREMENT,
    distributor_id      INT UNSIGNED NOT NULL,
    finished_good_id    INT UNSIGNED NOT NULL,
    manufacturer_id     INT UNSIGNED NOT NULL,
    product_id          INT UNSIGNED NOT NULL,
    batch_id            INT UNSIGNED NOT NULL,
    pack_size           VARCHAR(30) NOT NULL,
    pack_quantity       DECIMAL(14, 3) NOT NULL,
    pack_unit           ENUM('kg', 'g', 'L', 'ml', 'pcs') NOT NULL,
    quantity_received   INT UNSIGNED NOT NULL,
    quantity_available  INT UNSIGNED NOT NULL,
    quantity_reserved   INT UNSIGNED NOT NULL DEFAULT 0,
    quantity_dispatched INT UNSIGNED NOT NULL DEFAULT 0,
    purchase_price      DECIMAL(12, 2) NOT NULL,
    selling_price       DECIMAL(12, 2) NOT NULL,
    first_received_at   DATETIME NOT NULL,
    created_at          TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at          TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    UNIQUE KEY uq_dstock_lot (distributor_id, finished_good_id),
    KEY idx_dstock_item (distributor_id, product_id, pack_size),
    CONSTRAINT fk_dstock_distributor FOREIGN KEY (distributor_id)
        REFERENCES users (id) ON DELETE CASCADE,
    CONSTRAINT fk_dstock_lot FOREIGN KEY (finished_good_id, manufacturer_id)
        REFERENCES finished_goods_inventory (id, manufacturer_id) ON DELETE RESTRICT,
    CONSTRAINT fk_dstock_product FOREIGN KEY (product_id, manufacturer_id)
        REFERENCES products (id, manufacturer_id) ON DELETE RESTRICT,
    -- 0 once every pack of the lot went back to the manufacturer.
    CONSTRAINT chk_dstock_received CHECK (quantity_received >= 0),
    CONSTRAINT chk_dstock_prices CHECK (purchase_price >= 0 AND selling_price >= 0),
    CONSTRAINT chk_dstock_balance CHECK (
        quantity_available + quantity_reserved + quantity_dispatched = quantity_received)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ------------------------------------------------------------
--  orders  (one purchase order between a buyer and a supplier;
--  order_number e.g. ORD-007-00012 = supplier 7, its 12th order)
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS orders (
    id                      INT UNSIGNED NOT NULL AUTO_INCREMENT,
    order_number            VARCHAR(30) NOT NULL,
    order_seq               INT UNSIGNED NOT NULL,
    order_type              ENUM('DISTRIBUTOR_PURCHASE', 'DEALER_PURCHASE') NOT NULL,
    buyer_id                INT UNSIGNED NOT NULL,
    supplier_id             INT UNSIGNED NOT NULL,
    status                  ENUM('PENDING', 'ACCEPTED', 'STOCK_RESERVED', 'PROCESSING',
                                 'READY_FOR_DISPATCH', 'DISPATCHED', 'IN_TRANSIT', 'DELIVERED',
                                 'REJECTED', 'CANCELLED') NOT NULL DEFAULT 'PENDING',
    delivery_address        VARCHAR(500) NOT NULL,
    requested_delivery_date DATE NULL,
    buyer_notes             VARCHAR(500) NULL,
    total_amount            DECIMAL(14, 2) NOT NULL,
    payment_status          ENUM('UNPAID', 'PAID', 'REFUND_REQUESTED', 'REFUNDED')
                            NOT NULL DEFAULT 'UNPAID',
    closed_reason           VARCHAR(255) NULL,
    -- A buyer's request to cancel a confirmed order; the supplier decides.
    cancel_request_status   ENUM('PENDING', 'APPROVED', 'REJECTED') NULL,
    cancel_request_reason   VARCHAR(500) NULL,
    cancel_request_response VARCHAR(500) NULL,
    cancel_requested_at     DATETIME NULL,
    cancel_decided_at       DATETIME NULL,
    accepted_at             DATETIME NULL,
    closed_at               DATETIME NULL,
    delivered_at            DATETIME NULL,
    created_by              INT UNSIGNED NULL,
    created_at              TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at              TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    UNIQUE KEY uq_orders_number (order_number),
    UNIQUE KEY uq_orders_seq (supplier_id, order_seq),
    KEY idx_orders_buyer (buyer_id, status, created_at),
    KEY idx_orders_supplier (supplier_id, status, created_at),
    KEY idx_orders_created (created_at),
    CONSTRAINT fk_orders_buyer FOREIGN KEY (buyer_id) REFERENCES users (id) ON DELETE CASCADE,
    CONSTRAINT fk_orders_supplier FOREIGN KEY (supplier_id) REFERENCES users (id) ON DELETE CASCADE,
    CONSTRAINT fk_orders_creator FOREIGN KEY (created_by) REFERENCES users (id) ON DELETE SET NULL,
    CONSTRAINT chk_orders_parties CHECK (buyer_id <> supplier_id),
    CONSTRAINT chk_orders_total CHECK (total_amount >= 0)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ------------------------------------------------------------
--  order_items  (product, pack size and number of packs, with
--  the price agreed when the order was placed)
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS order_items (
    id               INT UNSIGNED NOT NULL AUTO_INCREMENT,
    order_id         INT UNSIGNED NOT NULL,
    line_number      SMALLINT UNSIGNED NOT NULL,
    manufacturer_id  INT UNSIGNED NOT NULL,
    product_id       INT UNSIGNED NOT NULL,
    product_code     VARCHAR(40)  NOT NULL,
    product_name     VARCHAR(150) NOT NULL,
    pack_size        VARCHAR(30) NOT NULL,
    pack_quantity    DECIMAL(14, 3) NOT NULL,
    pack_unit        ENUM('kg', 'g', 'L', 'ml', 'pcs') NOT NULL,
    quantity         INT UNSIGNED NOT NULL,
    unit_price       DECIMAL(12, 2) NOT NULL,
    line_total       DECIMAL(14, 2) NOT NULL,
    -- Customer orders: what the dealer paid the manufacturer for the packs of this
    -- line (from the stock lots reserved), kept for the dealer's profit figures.
    purchase_cost    DECIMAL(14, 2) NULL,
    PRIMARY KEY (id),
    UNIQUE KEY uq_order_items_line (order_id, line_number),
    UNIQUE KEY uq_order_items_item (order_id, product_id, pack_size),
    CONSTRAINT fk_order_items_order FOREIGN KEY (order_id)
        REFERENCES orders (id) ON DELETE CASCADE,
    CONSTRAINT fk_order_items_product FOREIGN KEY (product_id, manufacturer_id)
        REFERENCES products (id, manufacturer_id) ON DELETE RESTRICT,
    CONSTRAINT chk_order_items_quantity CHECK (quantity > 0),
    CONSTRAINT chk_order_items_price CHECK (unit_price >= 0 AND line_total >= 0)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ------------------------------------------------------------
--  order_allocations  (the stock reserved for an order line:
--  from a manufacturer lot or a distributor stock row)
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS order_allocations (
    id                   INT UNSIGNED NOT NULL AUTO_INCREMENT,
    order_id             INT UNSIGNED NOT NULL,
    order_item_id        INT UNSIGNED NOT NULL,
    finished_good_id     INT UNSIGNED NULL,
    distributor_stock_id INT UNSIGNED NULL,
    quantity             INT UNSIGNED NOT NULL,
    status               ENUM('RESERVED', 'RELEASED', 'DISPATCHED') NOT NULL DEFAULT 'RESERVED',
    created_at           DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
    released_at          DATETIME NULL,
    dispatched_at        DATETIME NULL,
    PRIMARY KEY (id),
    UNIQUE KEY uq_alloc_lot (order_item_id, finished_good_id),
    UNIQUE KEY uq_alloc_dstock (order_item_id, distributor_stock_id),
    KEY idx_alloc_order (order_id, status),
    CONSTRAINT fk_alloc_order FOREIGN KEY (order_id) REFERENCES orders (id) ON DELETE CASCADE,
    CONSTRAINT fk_alloc_item FOREIGN KEY (order_item_id) REFERENCES order_items (id) ON DELETE CASCADE,
    CONSTRAINT fk_alloc_lot FOREIGN KEY (finished_good_id)
        REFERENCES finished_goods_inventory (id) ON DELETE RESTRICT,
    CONSTRAINT fk_alloc_dstock FOREIGN KEY (distributor_stock_id)
        REFERENCES distributor_stock (id) ON DELETE RESTRICT,
    CONSTRAINT chk_alloc_quantity CHECK (quantity > 0),
    CONSTRAINT chk_alloc_source CHECK (
        (finished_good_id IS NULL) <> (distributor_stock_id IS NULL))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ------------------------------------------------------------
--  order_status_history  (every status an order passed through)
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS order_status_history (
    id            INT UNSIGNED NOT NULL AUTO_INCREMENT,
    order_id      INT UNSIGNED NOT NULL,
    status        ENUM('PENDING', 'ACCEPTED', 'STOCK_RESERVED', 'PROCESSING',
                       'READY_FOR_DISPATCH', 'DISPATCHED', 'IN_TRANSIT', 'DELIVERED',
                       'REJECTED', 'CANCELLED') NOT NULL,
    note          VARCHAR(500) NULL,
    performed_by  INT UNSIGNED NULL,
    created_at    DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
    PRIMARY KEY (id),
    KEY idx_order_history (order_id, created_at),
    KEY idx_order_history_time (created_at),
    CONSTRAINT fk_order_history_order FOREIGN KEY (order_id)
        REFERENCES orders (id) ON DELETE CASCADE,
    CONSTRAINT fk_order_history_user FOREIGN KEY (performed_by)
        REFERENCES users (id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ------------------------------------------------------------
--  dispatches  (one shipment per order; dispatch_number e.g.
--  DSP-007-00003 = supplier 7, its 3rd dispatch)
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS dispatches (
    id                     INT UNSIGNED NOT NULL AUTO_INCREMENT,
    dispatch_number        VARCHAR(30) NOT NULL,
    dispatch_seq           INT UNSIGNED NOT NULL,
    order_id               INT UNSIGNED NOT NULL,
    supplier_id            INT UNSIGNED NOT NULL,
    status                 ENUM('PENDING', 'READY_FOR_DISPATCH', 'DISPATCHED', 'IN_TRANSIT',
                                'DELIVERED', 'CANCELLED') NOT NULL DEFAULT 'PENDING',
    transporter_name       VARCHAR(150) NULL,
    transporter_contact    VARCHAR(30) NULL,
    vehicle_number         VARCHAR(30) NULL,
    tracking_number        VARCHAR(60) NULL,
    dispatch_date          DATE NULL,
    expected_delivery_date DATE NULL,
    dispatched_at          DATETIME NULL,
    delivered_at           DATETIME NULL,
    notes                  VARCHAR(500) NULL,
    created_by             INT UNSIGNED NULL,
    created_at             TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at             TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    UNIQUE KEY uq_dispatch_number (dispatch_number),
    UNIQUE KEY uq_dispatch_seq (supplier_id, dispatch_seq),
    UNIQUE KEY uq_dispatch_order (order_id),
    KEY idx_dispatch_status (supplier_id, status),
    CONSTRAINT fk_dispatch_order FOREIGN KEY (order_id) REFERENCES orders (id) ON DELETE CASCADE,
    CONSTRAINT fk_dispatch_supplier FOREIGN KEY (supplier_id) REFERENCES users (id) ON DELETE CASCADE,
    CONSTRAINT fk_dispatch_creator FOREIGN KEY (created_by) REFERENCES users (id) ON DELETE SET NULL,
    CONSTRAINT chk_dispatch_dates CHECK (
        expected_delivery_date IS NULL OR dispatch_date IS NULL
        OR expected_delivery_date >= dispatch_date),
    CONSTRAINT chk_dispatch_sent CHECK (
        status NOT IN ('DISPATCHED', 'IN_TRANSIT', 'DELIVERED')
        OR (dispatch_date IS NOT NULL AND transporter_name IS NOT NULL))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ------------------------------------------------------------
--  dispatch_items  (products and number of packs shipped)
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS dispatch_items (
    id             INT UNSIGNED NOT NULL AUTO_INCREMENT,
    dispatch_id    INT UNSIGNED NOT NULL,
    order_item_id  INT UNSIGNED NOT NULL,
    quantity       INT UNSIGNED NOT NULL,
    PRIMARY KEY (id),
    UNIQUE KEY uq_dispatch_items (dispatch_id, order_item_id),
    CONSTRAINT fk_dispatch_items_dispatch FOREIGN KEY (dispatch_id)
        REFERENCES dispatches (id) ON DELETE CASCADE,
    CONSTRAINT fk_dispatch_items_item FOREIGN KEY (order_item_id)
        REFERENCES order_items (id) ON DELETE CASCADE,
    CONSTRAINT chk_dispatch_items_quantity CHECK (quantity > 0)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ------------------------------------------------------------
--  distributor_stock_movements  (history of a distributor's
--  stock; an order can move a stock row only once per type)
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS distributor_stock_movements (
    id               BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    distributor_id   INT UNSIGNED NOT NULL,
    stock_id         INT UNSIGNED NOT NULL,
    movement_type    ENUM('RECEIPT', 'RESERVATION', 'RESERVATION_RELEASE', 'DISPATCH',
                          'RETURN') NOT NULL,
    quantity_change  INT NOT NULL,
    balance_after    INT UNSIGNED NOT NULL,
    order_id         INT UNSIGNED NULL,
    -- Dealer -> manufacturer return the packs were held for (or released from).
    return_request_id INT UNSIGNED NULL,
    reason           VARCHAR(255) NULL,
    performed_by     INT UNSIGNED NULL,
    created_at       DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
    PRIMARY KEY (id),
    UNIQUE KEY uq_dmoves_once (order_id, stock_id, movement_type),
    KEY idx_dmoves_return (return_request_id),
    KEY idx_dmoves_owner_time (distributor_id, created_at),
    KEY idx_dmoves_stock (stock_id, created_at),
    CONSTRAINT fk_dmoves_distributor FOREIGN KEY (distributor_id)
        REFERENCES users (id) ON DELETE CASCADE,
    CONSTRAINT fk_dmoves_stock FOREIGN KEY (stock_id)
        REFERENCES distributor_stock (id) ON DELETE CASCADE,
    CONSTRAINT fk_dmoves_order FOREIGN KEY (order_id)
        REFERENCES orders (id) ON DELETE SET NULL,
    CONSTRAINT fk_dmoves_user FOREIGN KEY (performed_by)
        REFERENCES users (id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ------------------------------------------------------------
--  payments  (online payments through Razorpay test mode; one
--  row per payment attempt, always for one order. `flow` keeps
--  dealer -> manufacturer and customer -> dealer payments apart.
--  An order is marked paid only after the server has verified
--  the Razorpay signature.)
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS payments (
    id                   INT UNSIGNED NOT NULL AUTO_INCREMENT,
    transaction_id       VARCHAR(40) NOT NULL,
    order_id             INT UNSIGNED NOT NULL,
    flow                 ENUM('DEALER_TO_MANUFACTURER', 'CUSTOMER_TO_DEALER') NOT NULL,
    payer_id             INT UNSIGNED NOT NULL,
    payer_role           ENUM('DISTRIBUTOR', 'DEALER') NOT NULL,
    payee_id             INT UNSIGNED NOT NULL,
    subtotal             DECIMAL(14, 2) NOT NULL,
    tax_percent          DECIMAL(5, 2) NOT NULL DEFAULT 0,
    tax_amount           DECIMAL(14, 2) NOT NULL DEFAULT 0,
    amount               DECIMAL(14, 2) NOT NULL,
    currency             CHAR(3) NOT NULL DEFAULT 'INR',
    status               ENUM('PENDING', 'PAID', 'FAILED') NOT NULL DEFAULT 'PENDING',
    method               VARCHAR(30) NULL,
    gateway_order_id     VARCHAR(60) NULL,
    gateway_payment_id   VARCHAR(60) NULL,
    failure_reason       VARCHAR(255) NULL,
    refund_status        ENUM('REQUESTED', 'REFUNDED', 'REJECTED') NULL,
    refund_reason        VARCHAR(500) NULL,
    refund_response      VARCHAR(500) NULL,
    gateway_refund_id    VARCHAR(60) NULL,
    refund_requested_at  DATETIME NULL,
    refund_decided_at    DATETIME NULL,
    paid_at              DATETIME NULL,
    created_at           TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at           TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    UNIQUE KEY uq_payments_txn (transaction_id),
    UNIQUE KEY uq_payments_gateway_order (gateway_order_id),
    UNIQUE KEY uq_payments_gateway_payment (gateway_payment_id),
    KEY idx_payments_order (order_id, status),
    KEY idx_payments_payer (payer_id, flow, created_at),
    KEY idx_payments_payee (payee_id, flow, created_at),
    CONSTRAINT fk_payments_order FOREIGN KEY (order_id) REFERENCES orders (id) ON DELETE RESTRICT,
    CONSTRAINT fk_payments_payer FOREIGN KEY (payer_id) REFERENCES users (id) ON DELETE CASCADE,
    CONSTRAINT fk_payments_payee FOREIGN KEY (payee_id) REFERENCES users (id) ON DELETE CASCADE,
    CONSTRAINT chk_payments_amount CHECK (amount >= 0 AND subtotal >= 0 AND tax_amount >= 0)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ------------------------------------------------------------
--  return_requests  (a buyer asks the seller to take back packs
--  of a delivered order: RETURN = unwanted, DAMAGE = damaged.
--  PENDING -> APPROVED -> RECEIVED -> INSPECTED -> COMPLETED.
--  At inspection each pack is classified SELLABLE, QUARANTINED,
--  DAMAGED or EXPIRED; only SELLABLE packs go back to free stock.
--  Older requests were COMPLETED directly, without a classification.)
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS return_requests (
    id               INT UNSIGNED NOT NULL AUTO_INCREMENT,
    request_number   VARCHAR(30) NULL,
    -- One request can cover several products: each product is one row and the
    -- rows share group_number (the first row's number). NULL = its own request.
    group_number     VARCHAR(30) NULL,
    order_id         INT UNSIGNED NOT NULL,
    order_item_id    INT UNSIGNED NOT NULL,
    flow             ENUM('DEALER_TO_MANUFACTURER', 'CUSTOMER_TO_DEALER') NOT NULL,
    requester_id     INT UNSIGNED NOT NULL,
    supplier_id      INT UNSIGNED NOT NULL,
    request_type     ENUM('RETURN', 'DAMAGE') NOT NULL,
    quantity         INT UNSIGNED NOT NULL,
    reason           VARCHAR(500) NOT NULL,
    image_path       VARCHAR(255) NULL,
    status           ENUM('PENDING', 'APPROVED', 'RECEIVED', 'INSPECTED', 'REJECTED', 'COMPLETED',
                     'CANCELLED')
                     NOT NULL DEFAULT 'PENDING',
    response         VARCHAR(500) NULL,
    decided_at       DATETIME NULL,
    received_at      DATETIME NULL,
    inspected_at     DATETIME NULL,
    inspected_by     INT UNSIGNED NULL,
    opened_packs     INT UNSIGNED NULL,
    qty_sellable     INT UNSIGNED NULL,
    qty_quarantined  INT UNSIGNED NULL,
    qty_damaged      INT UNSIGNED NULL,
    qty_expired      INT UNSIGNED NULL,
    inspection_note  VARCHAR(500) NULL,
    -- Dealer -> manufacturer, at receipt: packs taken out of the dealer's free
    -- stock, and packs the dealer had held aside (customer returns not for sale).
    stock_taken      INT UNSIGNED NULL,
    held_taken       INT UNSIGNED NULL,
    completed_at     DATETIME NULL,
    created_at       TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at       TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    UNIQUE KEY uq_returns_number (request_number),
    KEY idx_returns_requester (requester_id, status, created_at),
    KEY idx_returns_supplier (supplier_id, status, created_at),
    KEY idx_returns_item (order_item_id, status),
    KEY idx_returns_group (group_number),
    CONSTRAINT fk_returns_order FOREIGN KEY (order_id) REFERENCES orders (id) ON DELETE RESTRICT,
    CONSTRAINT fk_returns_item FOREIGN KEY (order_item_id) REFERENCES order_items (id) ON DELETE RESTRICT,
    CONSTRAINT fk_returns_requester FOREIGN KEY (requester_id) REFERENCES users (id) ON DELETE CASCADE,
    CONSTRAINT fk_returns_supplier FOREIGN KEY (supplier_id) REFERENCES users (id) ON DELETE CASCADE,
    CONSTRAINT chk_returns_quantity CHECK (quantity > 0)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ------------------------------------------------------------
--  return_request_events  (history of each return request)
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS return_request_events (
    id            BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    request_id    INT UNSIGNED NOT NULL,
    status        ENUM('PENDING', 'APPROVED', 'RECEIVED', 'INSPECTED', 'REJECTED', 'COMPLETED',
                  'CANCELLED')
                  NOT NULL,
    note          VARCHAR(500) NULL,
    performed_by  INT UNSIGNED NULL,
    created_at    DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
    PRIMARY KEY (id),
    KEY idx_return_events (request_id, created_at),
    CONSTRAINT fk_return_events_request FOREIGN KEY (request_id)
        REFERENCES return_requests (id) ON DELETE CASCADE,
    CONSTRAINT fk_return_events_user FOREIGN KEY (performed_by)
        REFERENCES users (id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ------------------------------------------------------------
--  refunds  (the seller pays back the buyer for an inspected
--  return: one refund per return request, PENDING -> PAID or
--  FAILED; a FAILED refund can be paid again. Simulated: no
--  money moves. The original payment record is never changed.)
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS refunds (
    id                     INT UNSIGNED NOT NULL AUTO_INCREMENT,
    refund_number          VARCHAR(30) NULL,
    return_request_id      INT UNSIGNED NOT NULL,
    order_id               INT UNSIGNED NOT NULL,
    order_item_id          INT UNSIGNED NOT NULL,
    flow                   ENUM('DEALER_TO_MANUFACTURER', 'CUSTOMER_TO_DEALER') NOT NULL,
    payer_id               INT UNSIGNED NOT NULL,
    recipient_id           INT UNSIGNED NOT NULL,
    quantity               INT UNSIGNED NOT NULL,
    unit_price             DECIMAL(12, 2) NOT NULL,
    original_amount        DECIMAL(14, 2) NOT NULL,
    amount                 DECIMAL(14, 2) NOT NULL,
    method                 ENUM('CASH', 'UPI', 'BANK_TRANSFER') NULL,
    transaction_reference  VARCHAR(100) NULL,
    status                 ENUM('PENDING', 'PAID', 'FAILED') NOT NULL DEFAULT 'PENDING',
    failure_reason         VARCHAR(255) NULL,
    note                   VARCHAR(500) NULL,
    approved_by            INT UNSIGNED NULL,
    processed_by           INT UNSIGNED NULL,
    refund_date            DATETIME NULL,
    created_at             TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at             TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    UNIQUE KEY uq_refunds_number (refund_number),
    UNIQUE KEY uq_refunds_return (return_request_id),
    KEY idx_refunds_payer (payer_id, status, created_at),
    KEY idx_refunds_recipient (recipient_id, status, created_at),
    KEY idx_refunds_order (order_id, status),
    CONSTRAINT fk_refunds_return FOREIGN KEY (return_request_id)
        REFERENCES return_requests (id) ON DELETE RESTRICT,
    CONSTRAINT fk_refunds_order FOREIGN KEY (order_id) REFERENCES orders (id) ON DELETE RESTRICT,
    CONSTRAINT fk_refunds_item FOREIGN KEY (order_item_id) REFERENCES order_items (id) ON DELETE RESTRICT,
    CONSTRAINT fk_refunds_payer FOREIGN KEY (payer_id) REFERENCES users (id) ON DELETE CASCADE,
    CONSTRAINT fk_refunds_recipient FOREIGN KEY (recipient_id) REFERENCES users (id) ON DELETE CASCADE,
    CONSTRAINT fk_refunds_approved_by FOREIGN KEY (approved_by) REFERENCES users (id) ON DELETE SET NULL,
    CONSTRAINT fk_refunds_processed_by FOREIGN KEY (processed_by) REFERENCES users (id) ON DELETE SET NULL,
    CONSTRAINT chk_refunds_amounts CHECK (quantity > 0 AND amount > 0 AND amount <= original_amount)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ------------------------------------------------------------
--  refund_events  (history of each refund)
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS refund_events (
    id                     BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    refund_id              INT UNSIGNED NOT NULL,
    status                 ENUM('PENDING', 'PAID', 'FAILED') NOT NULL,
    amount                 DECIMAL(14, 2) NOT NULL,
    method                 ENUM('CASH', 'UPI', 'BANK_TRANSFER') NULL,
    transaction_reference  VARCHAR(100) NULL,
    note                   VARCHAR(500) NULL,
    performed_by           INT UNSIGNED NULL,
    created_at             DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
    PRIMARY KEY (id),
    KEY idx_refund_events (refund_id, created_at),
    CONSTRAINT fk_refund_events_refund FOREIGN KEY (refund_id) REFERENCES refunds (id) ON DELETE CASCADE,
    CONSTRAINT fk_refund_events_user FOREIGN KEY (performed_by) REFERENCES users (id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ------------------------------------------------------------
--  notifications  (the notification centre: one row per user and event)
--  dedupe_key stops a stock or expiry alert repeating while it still applies.
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS notifications (
    id          BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    user_id     INT UNSIGNED NOT NULL,
    kind        VARCHAR(30)  NOT NULL,
    title       VARCHAR(120) NOT NULL,
    message     VARCHAR(300) NULL,
    link        VARCHAR(255) NULL,
    dedupe_key  VARCHAR(80)  NULL,
    is_read     TINYINT(1)   NOT NULL DEFAULT 0,
    read_at     DATETIME     NULL,
    created_at  DATETIME(3)  NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
    PRIMARY KEY (id),
    UNIQUE KEY uq_notifications_dedupe (user_id, dedupe_key),
    KEY idx_notifications_user (user_id, is_read, created_at),
    CONSTRAINT fk_notifications_user FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ------------------------------------------------------------
--  product_reviews  (a customer's rating of a product they received; one per purchase)
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS product_reviews (
    id           INT UNSIGNED NOT NULL AUTO_INCREMENT,
    product_id   INT UNSIGNED NOT NULL,
    order_id     INT UNSIGNED NOT NULL,
    customer_id  INT UNSIGNED NOT NULL,
    rating       TINYINT UNSIGNED NOT NULL,
    review_text  VARCHAR(1000) NULL,
    created_at   TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at   TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    UNIQUE KEY uq_reviews_purchase (order_id, product_id),
    KEY idx_reviews_product (product_id, created_at),
    KEY idx_reviews_customer (customer_id),
    CONSTRAINT fk_reviews_product FOREIGN KEY (product_id) REFERENCES products (id) ON DELETE RESTRICT,
    CONSTRAINT fk_reviews_order FOREIGN KEY (order_id) REFERENCES orders (id) ON DELETE RESTRICT,
    CONSTRAINT fk_reviews_customer FOREIGN KEY (customer_id) REFERENCES users (id) ON DELETE CASCADE,
    CONSTRAINT chk_reviews_rating CHECK (rating BETWEEN 1 AND 5)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ------------------------------------------------------------
--  review_reports  (a user flags a review as inappropriate; once per user)
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS review_reports (
    id           INT UNSIGNED NOT NULL AUTO_INCREMENT,
    review_id    INT UNSIGNED NOT NULL,
    reporter_id  INT UNSIGNED NOT NULL,
    reason       VARCHAR(300) NOT NULL,
    created_at   TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    UNIQUE KEY uq_review_reports (review_id, reporter_id),
    CONSTRAINT fk_review_reports_review FOREIGN KEY (review_id) REFERENCES product_reviews (id) ON DELETE CASCADE,
    CONSTRAINT fk_review_reports_user FOREIGN KEY (reporter_id) REFERENCES users (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ------------------------------------------------------------
--  support_tickets  (Contact Support: one ticket per issue raised by a user)
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS support_tickets (
    id               INT UNSIGNED NOT NULL AUTO_INCREMENT,
    ticket_number    VARCHAR(20) NULL,
    user_id          INT UNSIGNED NOT NULL,
    category         ENUM('COMPLAINT', 'QUERY', 'TECHNICAL', 'ORDER', 'PAYMENT', 'OTHER') NOT NULL,
    subject          VARCHAR(150) NOT NULL,
    description      VARCHAR(2000) NOT NULL,
    attachment_path  VARCHAR(255) NULL,
    attachment_name  VARCHAR(150) NULL,
    status           ENUM('OPEN', 'IN_PROGRESS', 'RESOLVED', 'CLOSED') NOT NULL DEFAULT 'OPEN',
    created_at       TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at       TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    UNIQUE KEY uq_support_number (ticket_number),
    KEY idx_support_user (user_id, created_at),
    KEY idx_support_status (status, category, created_at),
    CONSTRAINT fk_support_user FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ------------------------------------------------------------
--  support_messages  (the conversation on a ticket, oldest first)
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS support_messages (
    id          BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    ticket_id   INT UNSIGNED NOT NULL,
    author_id   INT UNSIGNED NULL,
    from_admin  TINYINT(1) NOT NULL DEFAULT 0,
    message     VARCHAR(2000) NULL,
    new_status  ENUM('OPEN', 'IN_PROGRESS', 'RESOLVED', 'CLOSED') NULL,
    created_at  DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
    PRIMARY KEY (id),
    KEY idx_support_messages_ticket (ticket_id, created_at),
    CONSTRAINT fk_support_messages_ticket FOREIGN KEY (ticket_id) REFERENCES support_tickets (id) ON DELETE CASCADE,
    CONSTRAINT fk_support_messages_author FOREIGN KEY (author_id) REFERENCES users (id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ------------------------------------------------------------
--  packaging_runs  (Paint Packaging: one row per confirmed
--  packaging of a completed batch into empty buckets. The packs
--  go to finished_goods_inventory and the buckets are deducted
--  from their raw material stock in the same transaction.)
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS packaging_runs (
    id                 INT UNSIGNED NOT NULL AUTO_INCREMENT,
    manufacturer_id    INT UNSIGNED NOT NULL,
    run_number         INT UNSIGNED NOT NULL,
    packaging_code     VARCHAR(30)  NOT NULL,
    batch_id           INT UNSIGNED NOT NULL,
    product_id         INT UNSIGNED NOT NULL,
    total_buckets      INT UNSIGNED NOT NULL,
    total_litres       DECIMAL(14, 3) NOT NULL,
    unpacked_before    DECIMAL(14, 3) NOT NULL,
    unpacked_after     DECIMAL(14, 3) NOT NULL,
    note               VARCHAR(200) NULL,
    packed_by          INT UNSIGNED NULL,
    packed_at          DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    UNIQUE KEY uq_packaging_code (packaging_code),
    UNIQUE KEY uq_packaging_number (manufacturer_id, run_number),
    KEY idx_packaging_batch (batch_id),
    KEY idx_packaging_product (manufacturer_id, product_id, packed_at),
    CONSTRAINT fk_packaging_manufacturer FOREIGN KEY (manufacturer_id)
        REFERENCES users (id) ON DELETE CASCADE,
    CONSTRAINT fk_packaging_batch FOREIGN KEY (batch_id, manufacturer_id)
        REFERENCES production_batches (id, manufacturer_id) ON DELETE RESTRICT,
    CONSTRAINT fk_packaging_product FOREIGN KEY (product_id, manufacturer_id)
        REFERENCES products (id, manufacturer_id) ON DELETE RESTRICT,
    CONSTRAINT fk_packaging_user FOREIGN KEY (packed_by)
        REFERENCES users (id) ON DELETE SET NULL,
    CONSTRAINT chk_packaging_totals CHECK (total_buckets > 0 AND total_litres > 0),
    CONSTRAINT chk_packaging_unpacked CHECK (unpacked_after >= 0 AND unpacked_before >= unpacked_after)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ------------------------------------------------------------
--  packaging_run_items  (buckets used per size in one run)
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS packaging_run_items (
    id                INT UNSIGNED NOT NULL AUTO_INCREMENT,
    run_id            INT UNSIGNED NOT NULL,
    bucket_litres     TINYINT UNSIGNED NOT NULL,
    buckets           INT UNSIGNED NOT NULL,
    litres            DECIMAL(14, 3) NOT NULL,
    raw_material_id   INT UNSIGNED NULL,
    finished_good_id  INT UNSIGNED NULL,
    -- Purchase price of one empty bucket when it was used (profit reports use it,
    -- never today's price). PACKING: saved at packing; BACKFILL: older runs, set
    -- once from the price in use when this column was added.
    bucket_unit_cost  DECIMAL(12, 2) NULL,
    bucket_cost_source ENUM('PACKING', 'BACKFILL') NULL,
    PRIMARY KEY (id),
    UNIQUE KEY uq_packaging_items (run_id, bucket_litres),
    CONSTRAINT fk_packaging_items_run FOREIGN KEY (run_id)
        REFERENCES packaging_runs (id) ON DELETE CASCADE,
    CONSTRAINT fk_packaging_items_material FOREIGN KEY (raw_material_id)
        REFERENCES raw_materials (id) ON DELETE SET NULL,
    CONSTRAINT fk_packaging_items_lot FOREIGN KEY (finished_good_id)
        REFERENCES finished_goods_inventory (id) ON DELETE SET NULL,
    CONSTRAINT chk_packaging_items CHECK (buckets > 0 AND litres > 0
        AND bucket_litres IN (1, 2, 4, 10, 20))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ------------------------------------------------------------
--  receivables  (Dealer Payment Tracking: one invoice per order
--  a manufacturer delivered to a dealer, created automatically
--  on delivery. amount_received counts VERIFIED payments only.)
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS receivables (
    id               INT UNSIGNED NOT NULL AUTO_INCREMENT,
    invoice_number   VARCHAR(30)  NOT NULL,
    order_id         INT UNSIGNED NOT NULL,
    manufacturer_id  INT UNSIGNED NOT NULL,
    dealer_id        INT UNSIGNED NOT NULL,
    invoice_amount   DECIMAL(14, 2) NOT NULL,
    amount_received  DECIMAL(14, 2) NOT NULL DEFAULT 0,
    status           ENUM('PENDING', 'PARTIALLY_PAID', 'PAID') NOT NULL DEFAULT 'PENDING',
    delivered_at     DATETIME NOT NULL,
    last_payment_at  DATETIME NULL,
    created_at       TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at       TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    UNIQUE KEY uq_receivables_invoice (invoice_number),
    UNIQUE KEY uq_receivables_order (order_id),
    KEY idx_receivables_manufacturer (manufacturer_id, status, delivered_at),
    KEY idx_receivables_dealer (dealer_id, status),
    CONSTRAINT fk_receivables_order FOREIGN KEY (order_id) REFERENCES orders (id) ON DELETE CASCADE,
    CONSTRAINT fk_receivables_manufacturer FOREIGN KEY (manufacturer_id)
        REFERENCES users (id) ON DELETE CASCADE,
    CONSTRAINT fk_receivables_dealer FOREIGN KEY (dealer_id) REFERENCES users (id) ON DELETE CASCADE,
    CONSTRAINT chk_receivables_amounts CHECK (invoice_amount >= 0 AND amount_received >= 0
        AND amount_received <= invoice_amount)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ------------------------------------------------------------
--  receivable_payments  (payments a dealer reports against an
--  invoice. SUBMITTED ones are not counted until the manufacturer
--  or an Admin VERIFIES them. source CHECKOUT = the order was paid
--  in full through the demo checkout of the Payments module.)
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS receivable_payments (
    id                 INT UNSIGNED NOT NULL AUTO_INCREMENT,
    receipt_number     VARCHAR(40)  NOT NULL,
    receivable_id      INT UNSIGNED NOT NULL,
    amount             DECIMAL(14, 2) NOT NULL,
    payment_reference  VARCHAR(60)  NOT NULL,
    payment_date       DATE NOT NULL,
    note               VARCHAR(255) NULL,
    source             ENUM('DEALER', 'CHECKOUT') NOT NULL DEFAULT 'DEALER',
    status             ENUM('SUBMITTED', 'VERIFIED', 'REJECTED') NOT NULL DEFAULT 'SUBMITTED',
    reject_reason      VARCHAR(255) NULL,
    submitted_by       INT UNSIGNED NULL,
    submitted_at       DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    verified_by        INT UNSIGNED NULL,
    verified_at        DATETIME NULL,
    PRIMARY KEY (id),
    UNIQUE KEY uq_rpayments_receipt (receipt_number),
    KEY idx_rpayments_receivable (receivable_id, status),
    KEY idx_rpayments_status (status, submitted_at),
    CONSTRAINT fk_rpayments_receivable FOREIGN KEY (receivable_id)
        REFERENCES receivables (id) ON DELETE CASCADE,
    CONSTRAINT fk_rpayments_submitted_by FOREIGN KEY (submitted_by)
        REFERENCES users (id) ON DELETE SET NULL,
    CONSTRAINT fk_rpayments_verified_by FOREIGN KEY (verified_by)
        REFERENCES users (id) ON DELETE SET NULL,
    CONSTRAINT chk_rpayments_amount CHECK (amount > 0)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ------------------------------------------------------------
--  operating_expenses  (a manufacturer's monthly labour,
--  electricity and water charges, from a month on; with no row
--  the defaults apply: 20,000 / 10,000 / 5,000 a month)
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS operating_expenses (
    id                   INT UNSIGNED NOT NULL AUTO_INCREMENT,
    manufacturer_id      INT UNSIGNED NOT NULL,
    effective_month      DATE NOT NULL,
    labour_charges       DECIMAL(12, 2) NOT NULL,
    electricity_charges  DECIMAL(12, 2) NOT NULL,
    water_charges        DECIMAL(12, 2) NOT NULL,
    note                 VARCHAR(255) NULL,
    updated_by           INT UNSIGNED NULL,
    created_at           TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at           TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    UNIQUE KEY uq_opex_month (manufacturer_id, effective_month),
    CONSTRAINT fk_opex_manufacturer FOREIGN KEY (manufacturer_id)
        REFERENCES users (id) ON DELETE CASCADE,
    CONSTRAINT fk_opex_user FOREIGN KEY (updated_by)
        REFERENCES users (id) ON DELETE SET NULL,
    CONSTRAINT chk_opex_amounts CHECK (labour_charges >= 0 AND electricity_charges >= 0
                                       AND water_charges >= 0)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ------------------------------------------------------------
--  operating_expense_entries  (labour, electricity and water
--  expenses a manufacturer enters for a week or a month; an
--  edit keeps the old row as REPLACED, for the history)
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS operating_expense_entries (
    id               INT UNSIGNED NOT NULL AUTO_INCREMENT,
    manufacturer_id  INT UNSIGNED NOT NULL,
    category         ENUM('LABOUR', 'ELECTRICITY', 'WATER') NOT NULL,
    period_type      ENUM('WEEKLY', 'MONTHLY') NOT NULL,
    period_start     DATE NOT NULL,
    period_end       DATE NOT NULL,
    amount           DECIMAL(12, 2) NOT NULL,
    description      VARCHAR(255) NULL,
    status           ENUM('ACTIVE', 'REPLACED') NOT NULL DEFAULT 'ACTIVE',
    replaced_by      INT UNSIGNED NULL,
    recorded_by      INT UNSIGNED NULL,
    created_at       TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at       TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    KEY idx_opex_entries (manufacturer_id, category, status, period_start),
    CONSTRAINT fk_opex_entries_manufacturer FOREIGN KEY (manufacturer_id)
        REFERENCES users (id) ON DELETE CASCADE,
    CONSTRAINT fk_opex_entries_user FOREIGN KEY (recorded_by)
        REFERENCES users (id) ON DELETE SET NULL,
    CONSTRAINT chk_opex_entries_amount CHECK (amount >= 0),
    CONSTRAINT chk_opex_entries_period CHECK (period_end >= period_start)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ------------------------------------------------------------
--  stored_files  (uploaded photos and attachments, used when
--  FILE_STORAGE=database: a cloud host's disk can be wiped on
--  every restart, the database is kept)
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS stored_files (
    folder      VARCHAR(20)  NOT NULL,
    name        VARCHAR(64)  NOT NULL,
    content     MEDIUMBLOB   NOT NULL,
    created_at  TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (folder, name)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
