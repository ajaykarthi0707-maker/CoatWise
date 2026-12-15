-- ============================================================
--  CoatWise database schema (Phases 1-5)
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
    status           ENUM('ACTIVE', 'INACTIVE') NOT NULL DEFAULT 'ACTIVE',
    created_at       TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at       TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    UNIQUE KEY uq_materials_code (manufacturer_id, material_code),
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
                           'RESERVATION', 'RESERVATION_RELEASE', 'DISPATCH') NOT NULL,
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
--  production_expenses  (labour, electricity, machinery,
--  packaging and other costs entered for a batch)
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS production_expenses (
    id               INT UNSIGNED NOT NULL AUTO_INCREMENT,
    batch_id         INT UNSIGNED NOT NULL,
    manufacturer_id  INT UNSIGNED NOT NULL,
    category         ENUM('LABOUR', 'ELECTRICITY', 'MACHINERY', 'PACKAGING', 'OTHER') NOT NULL,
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
