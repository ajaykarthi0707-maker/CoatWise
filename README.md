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
quantity. No stock is deducted until production arrives in Phase 4.

> **Upgrading from Phase 1 or 2:** run `flask --app app init-db` once. It adds
> the new tables (`activity_log`; `products`, `raw_materials`, `formulations`,
> `formulation_items`) and leaves existing data untouched.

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
