# COATWISE

**Smart Paint Manufacturing & Supply Chain Management**

Phase 1: authentication, registration and role-based access control for four
roles (Manufacturer, Distributor, Dealer, Admin), backed by MySQL.

Phase 2: a dashboard for each role, admin user management with search and
filters, and profile pages (edit profile, change password) for every user.
The manufacturing, ordering, inventory and Paint Passport modules are
placeholders until their own phases.

Phase 3: Product, Formulation and Raw Material Management for manufacturers,
with database-driven dashboard figures, a JSON REST API under `/api`, and a
read-only Manufacturing Overview for the Admin. Formulations are versioned
(editing saves a new version), units are checked for compatibility (mass,
volume, pieces), and ingredient requirements scale to any production
quantity.

Phase 4: Production, Inventory and Cost Management. Production batches follow
a product's active formulation (Draft → Planned → In progress → Completed, or
Cancelled). Starting a batch checks free raw material stock; completing it
deducts the confirmed actual consumption once, in one transaction, and adds
the packs produced to finished goods inventory. Every stock change is kept in
a movement history. Batch costs combine raw material cost (actual quantity ×
purchase price) with labour, electricity, machinery, packaging and other
expenses, and give a cost per unit and per pack. The manufacturer dashboard
shows production, stock and cost figures and charts, all from MySQL.

> **Upgrading from an earlier phase:** run `flask --app app init-db` once. It
> adds the new tables (Phase 2: `activity_log`; Phase 3: `products`,
> `raw_materials`, `formulations`, `formulation_items`; Phase 4:
> `production_batches`, `production_consumption`, `production_events`,
> `inventory_transactions`, `finished_goods_inventory`, `production_expenses`,
> `production_costs`), gives existing raw material stock an opening entry in
> the movement history, and leaves existing data untouched.

## Requirements

- Python 3.10 or newer
- MySQL Server 8.x (or MariaDB 10.6+), running locally
- Visual Studio Code with the **Python** extension

## Setup in VS Code

Open the `CoatWise` folder in VS Code (**File > Open Folder**), then open a
terminal (**Terminal > New Terminal**) and run the steps below.

### 1. Create a virtual environment and install packages

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

When VS Code asks, choose `.venv` as the interpreter
(or **Ctrl+Shift+P > Python: Select Interpreter**).

### 2. Configure the application

```powershell
Copy-Item .env.example .env
python -c "import secrets; print(secrets.token_hex(32))"
```

Open `.env`, paste the generated value as `SECRET_KEY`, and set `DB_USER` /
`DB_PASSWORD` to your MySQL login.

### 3. Create the database

Either let the application do it:

```powershell
flask --app app init-db
```

or run the SQL yourself:

```powershell
mysql -u root -p -e "source database/schema.sql"
```

Both create the `coatwise_db` database with the `users`, `login_attempts` and
`activity_log` tables. The commands are safe to run again.

### 4. Create the first Admin account

```powershell
flask --app app create-admin
```

You are asked for the name, email, phone and password (typed twice, hidden).
This command is the only way to create an Admin; the registration page never
offers that role and the server rejects it if posted.

### 5. Run

```powershell
flask --app app run --debug
```

Open <http://127.0.0.1:5000>.

## Using the application

| Page | Address |
| --- | --- |
| Login | `/login` |
| Registration | `/register` |
| Forgot password | `/forgot-password` |
| Manufacturer dashboard | `/dashboard/manufacturer` |
| Distributor dashboard | `/dashboard/distributor` |
| Dealer dashboard | `/dashboard/dealer` |
| Admin dashboard | `/dashboard/admin` |
| Admin user management (search: `?q=`, `?role=`, `?status=`) | `/admin/users` |
| My profile / edit / change password | `/profile`, `/profile/edit`, `/profile/password` |
| Manufacturer placeholder modules | `/manufacturer/<module>` |
| Distributor placeholder modules | `/distributor/<module>` |
| Dealer placeholder modules | `/dealer/<module>` |

1. A business registers and is saved with status `PENDING`.
2. The Admin logs in, opens **User Management**, and approves or rejects it.
3. Once `APPROVED`, the user logs in with email, password and role, and lands
   on the dashboard for that role.

Account statuses:

| Status | Meaning | Can log in |
| --- | --- | --- |
| `PENDING` | Registered, waiting for the Admin | No |
| `APPROVED` | Approved and active | Yes |
| `REJECTED` | Registration refused (can be approved later) | No |
| `INACTIVE` | Deactivated by the Admin (can be activated again) | No |

### Password reset e-mail

Set the `MAIL_*` values in `.env` to send reset links by SMTP. While
`MAIL_SERVER` is empty, the link is printed in the terminal running Flask, so
the flow can be used in development. Links expire after 30 minutes and work
once. Set `APP_BASE_URL` in production so links always use your real address.

## Running the tests

The tests cover the 18 Phase 1 scenarios (`tests/test_phase1.py`) and the
Phase 2 dashboards, user management, profiles and access rules
(`tests/test_phase2.py`). They run against a real MySQL server,
in a separate `coatwise_test_db` database that is created automatically and
emptied before each test. Your `coatwise_db` data is not touched.

```powershell
python -m pytest -v
```

## Security summary

- Passwords stored only as Werkzeug hashes.
- Every SQL statement is parameterized.
- CSRF token on every form (Flask-WTF); logout is POST only.
- Each restricted route is protected on the server with `@role_required`;
  a wrong role gets **403**, an anonymous visitor is sent to the login page.
- The role chosen at login is checked against the role stored in MySQL.
- The user is reloaded from MySQL on every request, so deactivating an account
  or changing its password ends its sessions immediately.
- Five failed logins for an email within 15 minutes lock further attempts.
- Session cookies are `HttpOnly` and `SameSite=Lax`, expire after 30 minutes
  idle, and a new session is issued at login. Set `SESSION_COOKIE_SECURE=true`
  once the site runs on HTTPS.
- Forgot-password answers identically whether or not the email exists.
- Profile forms update only the signed-in user's own name and phone; email,
  company details, role and account status are never read from them.
- Changing a password needs the current password and signs out other devices.

## Project structure

```
CoatWise/
├── app.py                  application factory, CLI commands, error pages
├── config.py               settings read from .env
├── requirements.txt
├── database/
│   ├── db.py               MySQL connection and query helpers
│   └── schema.sql          database creation commands
├── modules/
│   ├── authentication.py   login, logout, forgot/reset password
│   ├── registration.py     registration and validation
│   ├── user_management.py  admin user management, search, statistics
│   ├── role_management.py  roles, @role_required, dashboards
│   ├── production.py       production batches (Phase 4)
│   ├── inventory.py        raw material / finished goods stock, movements (Phase 4)
│   ├── costs.py            production expenses, batch costs, reports (Phase 4)
│   ├── production_api.py   Phase 4 REST API
│   ├── workspace.py        dashboard content, sidebar, placeholder modules
│   ├── profile.py          view/edit profile, change password
│   └── activity.py         activity log ("recent activity")
├── templates/              login, register, password pages, dashboards, admin, profile
├── static/                 css, js, images
└── tests/                  functional tests
```

## Phase 3 REST API

Sign in through the website first; the API uses the same session. Requests
that change data must send the CSRF token from `GET /api/csrf-token` in an
`X-CSRFToken` header. Responses are `{"success": true, "data": ...}` or
`{"success": false, "error": {"message": ..., "fields": {...}}}`.

| Method | Path | Purpose |
| --- | --- | --- |
| GET, POST | `/api/products` | List (`q`, `category`, `status`) / create |
| GET, PUT, DELETE | `/api/products/<id>` | View / update / delete (only if unused) |
| GET, POST | `/api/raw-materials` | List (`q`, `category`, `status`, `stock=low`) / create |
| GET, PUT, DELETE | `/api/raw-materials/<id>` | View / update / delete (only if unused) |
| GET, POST | `/api/formulations` | List (`q`, `product_id`, `status`) / create |
| GET, PUT | `/api/formulations/<id>` | View with ingredients / save changes as a new version |
| PATCH | `/api/formulations/<id>/status` | `{"status": "ACTIVE"}` or `"INACTIVE"` |
| GET | `/api/formulations/<id>/versions` | Version history of the product's formulation |
| GET | `/api/formulations/<id>/requirements?quantity=200&unit=L` | Scaled ingredient quantities |
| GET | `/api/dashboard/stats`, `/api/dashboard/low-stock` | Dashboard figures |

Manufacturers see and change only their own records. Admin can read any
manufacturer's records (list endpoints need `?manufacturer_id=`) but cannot
change them. Distributors and dealers receive 403.

## Phase 4 REST API

Same session, CSRF header, response shape and access rules as Phase 3.

| Method | Path | Purpose |
| --- | --- | --- |
| GET, POST | `/api/production/batches` | List (`q`, `status`, `product_id`) / create (`status`: `DRAFT` or `PLANNED`) |
| GET, PUT | `/api/production/batches/<id>` | Details (requirements, history, finished goods, cost) / edit a draft or planned batch |
| GET | `/api/production/requirements?formulation_id=&quantity=&unit=` | Required raw materials and stock availability |
| GET | `/api/production/batches/<id>/requirements` | The same for a batch |
| POST | `/api/production/batches/<id>/status` | `{"status": "PLANNED" \| "IN_PROGRESS" \| "CANCELLED", "reason": ..., "write_off": false}` |
| PATCH | `/api/production/batches/<id>/progress` | `{"progress": 60, "note": "..."}` |
| PUT | `/api/production/batches/<id>/consumption` | Record actual consumption (not deducted yet) |
| POST | `/api/production/batches/<id>/complete` | `{"packaging": [{"pack_size": "20 L", "packs": 10}], "consumption": [...]}` |
| GET | `/api/production/history` | Completed and cancelled batches |
| GET | `/api/inventory/raw-materials`, `/api/inventory/low-stock` | Stock, consumed, committed and free quantities |
| GET | `/api/inventory/finished-goods` | Per product and pack size (`view=lots` for every batch lot) |
| GET | `/api/inventory/movements` | Movement history (`item_type`, `type`, `material_id`, `batch_id`, `page`) |
| POST | `/api/inventory/adjustments` | `{"raw_material_id": 1, "direction": "IN" \| "OUT", "quantity": 5, "reason": "..."}` |
| GET | `/api/inventory/batches/<id>` | Batch-wise inventory: lots and movements of one batch |
| GET | `/api/costs/batches`, `/api/costs/batches/<id>` | Batch-wise costs / one batch's cost sheet |
| POST | `/api/costs/batches/<id>/expenses` | `{"category": "LABOUR", "amount": 1000, "description": "", "expense_date": "2026-12-01"}` |
| DELETE | `/api/costs/expenses/<id>` | Remove an expense (the batch cost is recalculated) |
| GET | `/api/costs/reports?from=&to=` | Totals, cost components, per month and per product |
| GET | `/api/dashboard/charts` | Chart data for the manufacturer dashboard |
