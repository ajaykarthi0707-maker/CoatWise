-- ============================================================
--  CoatWise database schema (Phases 1-3)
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
