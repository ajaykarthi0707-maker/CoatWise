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

Phase 5: Quality Control and Digital Product Passports. Manufacturers define
their own quality parameters (numeric with minimum/maximum limits, or pass /
fail; for all products or one product) and test each completed production
batch once. Each value is checked against its limits as it is saved;
submitting marks the batch PASSED (every mandatory parameter within limits)
or FAILED, and the result is then final. Only a PASSED batch can receive a
Digital Product Passport, one per batch, with a unique QR code. Scanning it
opens the public page `/verify/<token>` (no sign-in) that shows whether the
passport is valid, expired or revoked, with the product, batch, manufacturer
and quality results. Distributors and dealers look passports up by ID or scan
them in the app; Admin monitors testing and passports read-only.

Phase 6: Order Management and Dispatch Management. Distributors order paint
from manufacturers and dealers order it from distributors, choosing from the
supplier's free stock. The supplier accepts an order, which reserves every line
from free stock in one transaction (oldest stock first; a batch that failed
quality control is never sold), or rejects it. Free stock = stock on hand −
committed (reserved) stock. Rejecting, or the buyer cancelling before
processing starts, releases the reservation. The supplier creates the dispatch
(unique reference, transporter, vehicle, tracking number, dispatch and expected
delivery dates) and moves it forward: Pending → Ready for dispatch →
Dispatched → In transit → Delivered. Dispatching deducts the reserved packs
exactly once. Packs delivered to a distributor become its own stock, traceable
to the production batch and its passport, which it sells on to dealers at a
price it sets. Every order keeps its status history and shows a tracking
timeline (Order created → Accepted → Stock reserved → Processing → Ready for
dispatch → Dispatched → In transit → Delivered). Admin monitors all orders and
dispatches read-only.

> **Upgrading from an earlier phase:** run `flask --app app init-db` once. It
> adds the new tables (Phase 2: `activity_log`; Phase 3: `products`,
> `raw_materials`, `formulations`, `formulation_items`; Phase 4:
> `production_batches`, `production_consumption`, `production_events`,
> `inventory_transactions`, `finished_goods_inventory`, `production_expenses`,
> `production_costs`; Phase 5: `quality_parameters`, `quality_tests`,
> `quality_test_results`, `digital_product_passports`; Phase 6: `orders`,
> `order_items`, `order_allocations`, `order_status_history`, `dispatches`,
> `dispatch_items`, `distributor_stock`, `distributor_stock_movements`), gives existing raw material stock an opening entry in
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

The site works only while this server is running: if its window is closed,
every page shows *"This site can't be reached"*. You can also start it by
double-clicking `start_coatwise.bat`, which restarts the server if it stops
(output in `logs\server.log`); keep its window open while you use the site.

### 6. Demo data (optional)

To explore the application with sample paints, run:

```powershell
flask --app app seed-demo
```

This adds three separate, already-approved demo accounts (password
`Demo@2026`) and a complete sample business for them. Your own accounts and
records are not changed.

| Role | Email |
| --- | --- |
| Manufacturer | `demo.manufacturer@example.com` |
| Distributor | `demo.distributor@example.com` |
| Dealer | `demo.dealer@example.com` |

The demo manufacturer has 6 paints, 13 raw materials (two of them low on
stock), formulations, 11 production batches spread over several months
(completed, in progress, planned, draft and cancelled), production costs,
quality tests (passed, failed, in progress and pending) and 4 Digital Product
Passports, one of them revoked. The demo distributor has ordered from it and
holds stock, and the demo dealer has ordered from the distributor: 12 orders
in every state (pending, stock reserved, processing, in transit, delivered,
rejected, cancelled) with dispatches. Running `seed-demo` again on demo data
created before Phase 6 adds just the orders. Remove everything again with:

```powershell
flask --app app remove-demo
```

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
| Quality control (dashboard, batches, history, parameters) | `/manufacturer/quality-control` |
| Digital Product Passports (manufacturer) | `/manufacturer/passports` |
| Passport look-up and QR scanning | `/distributor/paint-passport`, `/dealer/paint-passport` |
| Public passport verification (QR code target) | `/verify/<token>` |
| Admin quality and passport monitoring | `/admin/quality` |
| Orders received from distributors / dispatches (manufacturer) | `/manufacturer/orders`, `/manufacturer/dispatches` |
| Orders, new order, stock, deliveries (distributor) | `/distributor/orders`, `/distributor/orders/new`, `/distributor/inventory`, `/distributor/deliveries` |
| Available products, place order, order history (dealer) | `/dealer/products`, `/dealer/place-order`, `/dealer/order-history` |
| Order page: tracking, reservation, dispatch (buyer, supplier, Admin) | `/orders/<order number>` |
| Admin order and dispatch monitoring | `/admin/orders` |
| Admin business data reset | `/admin/reset-data` |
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

### Resetting the business data (Admin)

**Administration → Reset Business Data** (`/admin/reset-data`) deletes every
business record (products, raw materials, formulations, production, inventory,
costs, quality tests, passports, orders, dispatches, distributor stock) so
CoatWise can start with fresh data. It deletes data only: no table, column,
key or relationship is changed, and the application, settings and `.env` are
not touched. Admin accounts, roles, sign-in records and the account activity
history are always kept; manufacturer, distributor and dealer accounts are
kept unless the Admin ticks the box to delete them too.

1. The Admin answers *"Would you like to take a backup of your existing
   business data before resetting?"*: **YES** writes a complete backup of every
   table to the `backups` folder (or `BACKUP_DIR`), reads it back to verify
   it and offers it for download; if it fails, the reset stops. **NO**
   continues with a warning that the data cannot be recovered. **CANCEL**
   changes nothing.
2. A final warning asks for **CONFIRM RESET** or **CANCEL**.
3. Everything is deleted in one transaction (all or nothing), children first,
   and the numbering of the emptied tables starts again at 1.

Restore a backup (it replaces the current data of every table):

```powershell
flask --app app restore-backup backups\coatwise-backup-YYYYMMDD-HHMMSS.sql
```

The `backups` folder is excluded from Git.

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

### Browser tests (Playwright)

`tests/e2e/` drives real Chrome and Edge through the passport scanning
(camera and QR image upload, valid, revoked and invalid codes, Distributor and
Dealer) and a tour of the demo data. They run against `coatwise_test_db`,
which they fill with the demo data, and are skipped unless switched on:

```powershell
pip install -r requirements-e2e.txt
$env:COATWISE_E2E = "1"
python -m pytest tests/e2e -v
Remove-Item Env:COATWISE_E2E
```

They use the Chrome and Edge already installed on the computer; a browser
that is not installed is skipped. The camera is simulated with a video of a
QR code, so no webcam is needed.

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
│   ├── quality.py          quality parameters and tests (Phase 5)
│   ├── passports.py        Digital Product Passports, QR codes, verification (Phase 5)
│   ├── quality_overview.py Admin quality monitoring (Phase 5)
│   ├── quality_api.py      Phase 5 REST API
│   ├── orders.py           Phase 6 orders, reservation and dispatch (services)
│   ├── distributor_stock.py Phase 6 distributor stock and its movements
│   ├── order_views.py      Phase 6 pages for every role
│   ├── orders_api.py       Phase 6 REST API
│   ├── data_reset.py       Admin business data reset, backup and restore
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

## Phase 5 REST API

Same session, CSRF header and response shape as Phase 3. Quality parameters
and tests: manufacturers (own records) and Admin (read-only). Passports: every
signed-in role reads; only the issuing manufacturer creates or revokes.

| Method | Path | Purpose |
| --- | --- | --- |
| GET, POST | `/api/quality/parameters` | List (`q`, `status`, `product_id`, `product_id=all` for general ones) / create |
| GET, PUT, DELETE | `/api/quality/parameters/<id>` | Details / change (omitted fields are kept) / delete an unused parameter |
| GET | `/api/quality/batches` | Completed batches with their quality status (`status=PENDING\|IN_PROGRESS\|PASSED\|FAILED`) |
| POST | `/api/quality/batches/<batch_id>/tests` | Start the batch's test: `{"tested_by_name": "...", "test_date": "2026-12-15"}` (both optional) |
| GET | `/api/quality/tests`, `/api/quality/tests/<id>` | Test history (`q`, `status`, `from`, `to`, `product_id`) / one test with results |
| PUT | `/api/quality/tests/<id>/results` | `{"results": [{"parameter_id": 1, "value": 102, "observation": ""}], "remarks": "..."}` |
| POST | `/api/quality/tests/<id>/submit` | Same body (optional); fixes PASSED or FAILED |
| POST | `/api/quality/tests/<id>/refresh` | Reload the current parameters into a test in progress |
| GET | `/api/quality/stats` | Tested, passed, failed, pending, pass rate, passports |
| GET, POST | `/api/passports` | List (distributors and dealers: active only) / issue `{"batch_id": 1, "expiry_date": null}` |
| GET | `/api/passports/<code>` | One passport with its quality results |
| GET | `/api/passports/lookup?code=` | Find by passport ID or scanned verification link |
| POST | `/api/passports/<code>/revoke` | `{"reason": "..."}` |

## Phase 6 REST API

Same session, CSRF header and response shape as Phase 3. Buyers (distributors,
dealers) place, cancel and confirm delivery of their own orders; suppliers
(manufacturers for distributor orders, distributors for dealer orders) accept,
reject and dispatch the orders they received; Admin reads everything. An order
of which the user is not the buyer or supplier answers 404.

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/api/orders/suppliers` | Approved suppliers for the signed-in buyer, with items in stock |
| GET | `/api/orders/catalogue?supplier_id=` | Items a supplier offers now: free packs and price per pack (dealers may omit `supplier_id`) |
| GET, POST | `/api/orders` | List (`direction=incoming\|outgoing`, `status=PENDING\|ACTIVE\|DELIVERED\|REJECTED\|CANCELLED`, `q`) / place `{"supplier_id", "items": [{"product_id", "pack_size", "quantity"}], "requested_delivery_date", "delivery_address", "notes"}` |
| GET | `/api/orders/<number>`, `/api/orders/<number>/history` | Order with items, reservations, dispatch, history and tracking |
| POST | `/api/orders/<number>/accept` | Accept and reserve stock (all lines or none) |
| POST | `/api/orders/<number>/reject` | `{"reason"}`; releases any reservation |
| POST | `/api/orders/<number>/cancel` | Buyer, while pending or stock reserved; releases the reservation |
| POST | `/api/orders/<number>/process` | Mark as processing |
| POST, PUT | `/api/orders/<number>/dispatch` | Create the dispatch / update transport details and move its `status` forward (deducts stock at `DISPATCHED`) |
| POST | `/api/orders/<number>/confirm-delivery` | Buyer confirms the goods arrived |
| GET | `/api/orders/stats`, `/api/dispatches` | Order counts; dispatch list |
| GET | `/api/distributor/stock`, `/api/distributor/stock/movements` | Distributor's stock (on hand, committed, free) and its history |
| PUT | `/api/distributor/stock/price` | `{"product_id", "pack_size", "selling_price"}` price dealers pay |
