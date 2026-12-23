# COATWISE

**Smart Paint Manufacturing & Supply Chain Management**

Phase 1: authentication, registration and role-based access control for four
roles (Manufacturer, Dealer, Customer, Admin), backed by MySQL.

## Business chain: Manufacturer → Dealer → Customer

CoatWise shows three business roles: **Manufacturer**, **Dealer** and
**Customer** (plus **Admin**). The names were changed on screen only. Inside
the code, the database, the URLs and the REST API the earlier codes stay, so
no data was migrated:

| Shown as | Internal role code | URLs | Orders it places (`order_type`) |
| --- | --- | --- | --- |
| Manufacturer | `MANUFACTURER` | `/manufacturer/...` | – |
| Dealer | `DISTRIBUTOR` | `/distributor/...` | `DISTRIBUTOR_PURCHASE` (from a manufacturer) |
| Customer | `DEALER` | `/dealer/...` | `DEALER_PURCHASE` (from a dealer) |

The dealer's stock is kept in the `distributor_stock` table.

- **Dealer:** Available Stock, Orders (from manufacturers and from customers),
  Dispatches, **My Customers** (`/distributor/customers`: read-only list of the
  customers who ordered from this dealer, with number of orders, total purchase
  value without rejected or cancelled orders, and last order date; customer
  accounts stay managed by the Admin), QR Scanner, Reports.
- **Customer:** Browse Products (`/dealer/products`, one row per product with
  price, dealers and stock; each opens a product page at
  `/dealer/products/<id>` with paint type, description, pack sizes and an
  Order button per dealer), My Orders (`/dealer/order-history`, with
  **Reorder** and **Download invoice**), Track Orders (`/dealer/track-orders`:
  Pending → Confirmed → Dispatched → Delivered), Scan QR Code, Notifications
  (`/dealer/notifications`: order confirmed, dispatched, delivered), My
  Profile and Logout. The dashboard shows total, pending, on-the-way and
  delivered orders.
- **Reorder** (`/orders/<number>/reorder`) opens a new order with the same
  dealer, filled in with the earlier quantities (capped at the stock free now)
  that the customer can change. It always creates a new order; the earlier
  one is never changed. If nothing is in stock, the customer is told so.
- **Invoice** (`/orders/<number>/invoice.pdf`) is a PDF with invoice number
  and date, dealer and customer details, order ID, product name and code,
  quantity, unit price and total. CoatWise records no tax, so none is added.
  Only the customer who placed the order can download it; rejected and
  cancelled orders have no invoice.

Phase 2: a dashboard for each role, admin user management with search and
filters, and profile pages (edit profile, change password) for every user.
The manufacturing, ordering, inventory and Paint Passport modules are
placeholders until their own phases.

Simplification (Stage 2): each role's sidebar and dashboard list only its
modules. Manufacturer: Raw Materials, Formulations (with Paint Products),
Production, Inventory, QR Paint Passport (with Quality Approval),
Orders & Dispatch, Reports. Dealer: Available Stock, Orders, Dispatches,
My Customers, QR Scanner, Reports. Customer: Browse Products, My Orders,
Track Orders, Scan QR Code, Notifications. Admin: User Management, Reports & Analytics, Reset
Business Data. Dashboards show four key figures and the module buttons; the
Phase 2 placeholder pages were removed.

Simplification (Stages 3 and 4): raw material stock changes only through a
recorded purchase (quantity, supplier, optional price and invoice reference),
a stock adjustment with a reason, or production; the edit form no longer
touches stock. Inventory has three tabs: raw material stock (with a low-stock
alert), finished paint stock and stock movements. Each product shows one
current formulation; editing it still saves a new version internally so
batches already made keep their recipe, but versions are no longer shown. A
formulation's material calculation checks free stock the same way production
does and links to a pre-filled production batch when stock is sufficient.

Simplification (Stages 5 and 6): a production batch is created as Planned
from a product, its formulation and a quantity; "Check stock" shows each
material's free stock and any shortage with a "Record purchase" link, and
production cannot start while anything is short. Completing a batch deducts
the raw materials once and adds the filled packs to finished paint stock. The
batch page of a completed batch carries the QR Paint Passport: start quality
approval, then generate, download or print the batch's QR code; the QR opens a
public batch information page. Orders show seven simple statuses (Pending,
Accepted, Processing, Dispatched, Delivered, Rejected, Cancelled; the detailed
steps stored before are grouped into them). The supplier accepts (reserving
the packs), starts processing, dispatches with one short form (deducting the
reserved packs) and marks the order delivered; the buyer can cancel before
processing and confirm delivery. Order lists show Total, Pending, Accepted,
Dispatched and Delivered tiles with search and a status filter. Dashboards add
short lists of recent batches, orders and order activity. Costs are still
recorded for every batch but are no longer in the Production menu.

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

Phase 7: Reports & Analytics, at **Reports & Analytics** in every role's
sidebar (`/reports`). Each role gets its own analytics dashboard with summary
cards, charts (bar, line, area, pie, doughnut; trends switch between daily,
weekly, monthly and yearly) and tables with search, sorting, pagination and
totals. A date filter (today, last 7 or 30 days, this or the previous month,
this year, all time, or a custom range) applies to every card, chart and
table; stock levels are always the current stock. Reports can be exported as
PDF and Excel. Manufacturers see production, raw material, quality, order,
inventory and dispatch analytics; distributors purchases, sales, stock,
orders and deliveries; dealers purchases, orders, stock received and purchase
trends (available and sold stock need the dealer inventory module, which is
not built yet, so they are not estimated); the Admin sees the whole business,
read-only. Everything is calculated from the existing MySQL records: no new
tables, and nothing is entered by hand.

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
| Dealer | `demo.distributor@example.com` |
| Customer | `demo.dealer@example.com` |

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
| Dealer dashboard | `/dashboard/distributor` |
| Customer dashboard | `/dashboard/dealer` |
| Admin dashboard | `/dashboard/admin` |
| Admin user management (search: `?q=`, `?role=`, `?status=`) | `/admin/users` |
| My profile / edit / change password | `/profile`, `/profile/edit`, `/profile/password` |
| Raw materials / record purchase / adjust stock | `/manufacturer/raw-materials`, `/manufacturer/inventory/raw-materials/<id>/purchase`, `/manufacturer/inventory/raw-materials/<id>/adjust` |
| Inventory tabs (raw material stock, finished paint, movements) | `/manufacturer/inventory/raw-materials`, `/manufacturer/inventory/finished-goods`, `/manufacturer/inventory/movements` |
| Formulations and paint products | `/manufacturer/formulations`, `/manufacturer/products` |
| Quality control (dashboard, batches, history, parameters) | `/manufacturer/quality-control` |
| Digital Product Passports (manufacturer) | `/manufacturer/passports` |
| Passport look-up and QR scanning | `/distributor/paint-passport`, `/dealer/paint-passport` |
| Public passport verification (QR code target) | `/verify/<token>` |
| Admin quality and passport monitoring | `/admin/quality` |
| Orders received from dealers / dispatches (manufacturer) | `/manufacturer/orders`, `/manufacturer/dispatches` |
| Orders, new order, stock, deliveries, my customers (dealer) | `/distributor/orders`, `/distributor/orders/new`, `/distributor/inventory`, `/distributor/deliveries`, `/distributor/customers` |
| Browse products, product details, place order, my orders, track orders, notifications (customer) | `/dealer/products`, `/dealer/products/<id>`, `/dealer/place-order`, `/dealer/order-history`, `/dealer/track-orders`, `/dealer/notifications` |
| Order page: tracking, reservation, dispatch (buyer, supplier, Admin) | `/orders/<order number>` |
| Admin order and dispatch monitoring | `/admin/orders` |
| Admin business data reset | `/admin/reset-data` |
| Reports & Analytics (every role; `?period=`, `&from=&to=`) | `/reports` |
| Report exports | `/reports/export.pdf`, `/reports/export.xlsx` |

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

### Payments (DEMO / SIMULATED)

Payments are **simulated for demonstration**. No payment gateway (Razorpay, Stripe or any
other) is connected, no API keys or merchant account are needed, no real money moves and
no card, UPI or bank details are ever asked for. Every payment is labelled
**DEMO / SIMULATED** on screen, in the history and on the receipt.

One shared payment page serves both buyers, but each payment is stored separately by
order, payer and flow:

- **Dealer → Manufacturer**: a dealer pays for an order placed with a manufacturer.
- **Customer → Dealer**: a customer pays for an order placed with a dealer.

An order can be paid once the supplier has confirmed it ("Proceed to Payment" on the order
page, or "Pay" in the customer's order list). The page shows the products, the subtotal,
GST (`PAYMENT_TAX_PERCENT`, default 18 %) and the amount to pay. **Pay now** opens the demo
checkout with three choices, each decided on the server:

| Choice | Payment record | Order payment status |
| --- | --- | --- |
| Simulate successful payment | Paid, with a `DEMO-PAY-...` reference | Paid |
| Simulate failed payment | Failed | Payment failed (still unpaid, can be paid again) |
| Cancel payment | Stays Pending | Unpaid |

Payments never change stock: stock is reserved and deducted only by the order workflow.

**Payments** in the sidebar lists your payments and their transaction IDs, with a PDF
receipt for each paid one. The payer can request a refund; the supplier approves it (a
simulated refund) or rejects it with a reason.

### Dealer Payment Tracking & Receivables

**Manufacturer → Orders & Dispatch → Dealer Receivables** (`/receivables`, also open to
the Admin for every manufacturer). When an order is **delivered** to a dealer, a payment
record is created automatically, once per order: invoice number (`INV-…`, as on the
invoice), dealer, order ID, delivery date and invoice amount (the order total), status
**Pending**. Orders delivered before this feature get their record the first time the
page is opened.

The page shows the total amount to receive, the total received, the pending amount, the
number of pending and paid invoices, the payments waiting for verification and a table of
every invoice (invoice amount, amount received, balance, payment date, status, View
Details). **Download PDF report** exports it.

The dealer (**Payments → Invoices to pay**, `/invoices`, plus a panel on the dealer
dashboard) chooses an invoice and submits a payment: amount, payment reference and date.
A submitted payment is **not** counted as received until the manufacturer (or an Admin)
**verifies** it; it can also be **rejected** with a reason. Status follows the verified
payments: Pending → Partially Paid → Paid (the order's payment status then becomes Paid).
A payment can never exceed the outstanding balance (payments still waiting for
verification are taken into account). Every payment keeps its receipt number, reference,
dates and status; a verified one has a **PDF payment confirmation receipt**.

An order already paid in full with the demo checkout counts as paid automatically; once
instalments have been reported for an invoice, the full checkout is closed for that order
so it cannot be paid twice. Everything is simulated: no payment gateway, no real money.

### Paint Packaging & bucket requirements

**Manufacturer → Packaging** (`/manufacturer/packaging`). Paint from completed batches is
packed into **1, 2, 4, 10 and 20 litre buckets**.

- When completing a batch you can fill packs as before, **or** enter only the
  *quantity produced, to pack later*. That paint is then waiting for packaging.
- The **bucket requirement calculator** takes the number of buckets of each size and
  shows the capacity per size, total buckets, total packaging capacity, paint packed and
  remaining unpacked paint, live as you type (100 L = 10×1 + 10×2 + 5×4 + 3×10 + 1×20 L,
  29 buckets). It refuses more than the unpacked quantity of the batch.
- **Empty buckets** are kept as raw materials (category *Packaging*, created automatically,
  codes `BKT-01L` … `BKT-20L`). Add stock with the usual Purchase / Adjust pages. The
  dashboard warns when a size is low or out. Stock is checked before packing and deducted
  only when packaging is **confirmed**, in one transaction, never below zero.
- Confirming adds the packs to **finished paint stock** (one lot per batch and size) and
  records the packaging (ID `PKG-…`) with the buckets used per size.
- The dashboard shows paint produced, packaged and still unpacked, buckets used, bucket
  stock and recent activity. **History & Reports** filters by product and batch, shows
  bucket usage by size and downloads a **PDF report**.
- Only batches made in litres (or ml) can be packed in buckets.

### Cancellation requests

A buyer can cancel an order instantly while it is still Pending. Once the supplier has
confirmed it, the buyer sends a **cancellation request** with a reason; the supplier
approves it (the order is cancelled and its reserved stock released; a paid order gets a
refund request) or rejects it with a reason. Dispatched and delivered orders cannot be
cancelled.

### Returns and damaged goods

**Returns** in the sidebar: customers raise a return or damage request against a delivered
order from their dealer, and dealers against a delivered order from a manufacturer. Pick the
product and quantity, give a reason and optionally attach a photo (JPEG, PNG or WebP). The
seller approves or rejects it with a response, then marks it **Completed** once the goods
are received and checked. Stock changes only at that point: returned packs go back into
stock, damaged packs are written off. Every step is kept in the request's history.

### Batch expiry

When a batch is completed, its manufacturing date is the completion date and its
expiry date is **manufacturing date + the product's shelf life**. Each product can have its
own shelf life (Shelf Life field on the product form, 1–120 months). A product without one
uses a sample default by category, paint type or name: Primer and Distemper 12 months,
Interior/Exterior Emulsion and Enamel 24 months, anything else `BATCH_SHELF_LIFE_MONTHS`
(default 24). The manufacturer can change a batch's expiry date on the batch page.

The QR Paint Passport shows its batch's expiry date. When issuing a passport the
manufacturer can enter a different date, but leaving it empty uses the batch's date.
(Passports issued before this used to show "Not applicable" when no date was typed; the
`flask --app app init-db` upgrade fills those in once from their batch.) Finished stock and the dealer's stock
show each batch as Normal, Expiring soon (within `EXPIRY_WARNING_DAYS`, default 30) or
Expired, with tabs to list each group. Expired batches cannot be ordered or dispatched.

### Search, filters and report PDFs

Product lists for manufacturers, dealers and customers can be searched by name or code and
filtered by category, stock (in stock, low, out) and price range; "Clear filters" resets
them. On **Reports**, each section has its own **Download PDF** button, as well as the full
PDF and Excel export.

### Notification Centre

The bell in the top bar shows how many notifications are unread and the latest five;
**View all notifications** opens the full list (filter All, Unread or Read, mark one or all
as read). Clicking a notification marks it read and opens the order, payment, return,
inventory page or ticket it is about. Each user sees only their own notifications, and they
are kept as history.

Notifications are created automatically for: a new order received, order confirmed,
dispatched and delivered, payment successful, received or failed, refund updates, return and
damage requests, cancellation requests, low stock (raw materials for manufacturers, free
packs for dealers), batches expiring soon or expired, new product reviews and support
replies. A stock or expiry alert is sent once while the problem lasts, and again if it
returns after being fixed. Customers find the list under **Notifications** in the sidebar.

### Product ratings and reviews

A customer can rate a product (1 to 5 stars) and write a review once the order containing it
has been **delivered** to them: **Rate this product** on the order page. There is one review
per purchase; submitting again edits it. Product pages show the average rating and the
number of reviews (for example *4.5/5, 25 reviews*) to customers, dealers (Available Stock)
and manufacturers (Paint Products). Anyone except the author can **report** a review as
inappropriate; the administrators are notified.

### Contact Support

**Contact Support** (sidebar, Account) lets manufacturers, dealers and customers raise a
ticket: category, subject, description and an optional attachment (JPEG, PNG or PDF,
900 KB at most). Each ticket gets an ID such as `TKT-00001`. The user follows the status
(Open, In Progress, Resolved, Closed) and the conversation, and can add messages; replying
to a resolved ticket reopens it, and a closed ticket takes no more messages.

The administrator's **Support Tickets** page lists every ticket, with filters for status and
category and a search by ticket ID. On a ticket the administrator replies and/or changes the
status; the user is notified of both.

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

The reset uses no database table: the link is signed with `SECRET_KEY` and
carries a fingerprint of the current password hash, so it stops working as
soon as the password changes (single use) or after `RESET_TOKEN_MAX_AGE`
seconds. Keep `SECRET_KEY` stable: changing it cancels open reset links and
signs everyone out.

Requests are limited (per app worker, in memory): at most
`RESET_REQUESTS_PER_EMAIL` reset e-mails (default 3) per address and
`RESET_REQUESTS_PER_IP` requests (default 10) per visitor IP within
`RESET_REQUEST_WINDOW_MINUTES` (default 15). Past the per-address limit the
visitor still sees the usual message but no e-mail is sent, so the limit
reveals nothing about which addresses have accounts.

On a cloud host the reset link is **never** written to the logs. If SMTP is
missing there, only "the e-mail for user id N was not sent" is logged. At
startup the app logs a warning (and still starts) when `APP_BASE_URL` or a
setting of the chosen e-mail provider is missing.

#### E-mail provider

`MAIL_PROVIDER` chooses how reset e-mails are sent:

- `smtp` (the default): any SMTP server, e.g. Gmail with an app password for
  local development (`MAIL_SERVER=smtp.gmail.com`, port 587, TLS).
- `brevo`: Brevo's transactional e-mail API over HTTPS (port 443). Use it on
  Render's free plan, which blocks outbound SMTP ports (25, 465, 587).

Either way the e-mail, link, 30-minute expiry, single use and request limits
are the same. Errors are logged with the HTTP status and Brevo's error code
only; the API key, reset links and recipient addresses are never logged.

#### E-mail on Render (Brevo)

1. In Brevo: verify a sender (Senders, Domains & Dedicated IPs > Senders),
   then create an API key (SMTP & API > API Keys). Menu names may change in
   Brevo's dashboard; the API key starts with `xkeysib-`.
2. Add these in the Render dashboard (Environment). They are declared in
   `render.yaml` with `sync: false`, so no value is ever stored in Git:

| Variable | Value |
| --- | --- |
| `MAIL_PROVIDER` | `brevo` |
| `BREVO_API_KEY` | the Brevo API key (`xkeysib-...`) |
| `MAIL_DEFAULT_SENDER` | the verified sender, e.g. `CoatWise <no-reply@your-domain>` |
| `MAIL_SENDER_NAME` | optional: the name shown as the sender; empty or missing means `CoatWise` |
| `APP_BASE_URL` | `https://<your-service>.onrender.com` (no trailing slash) |

The `MAIL_SERVER`, `MAIL_PORT`, `MAIL_USE_TLS`, `MAIL_USE_SSL`,
`MAIL_USERNAME` and `MAIL_PASSWORD` keys are only used with
`MAIL_PROVIDER=smtp` (for example on a paid Render plan) and can stay unset
with Brevo. At startup on Render the app warns (and still starts) when a
setting the chosen provider needs is missing.

Changing these never touches the database settings (`DB_*`).

## Cloud deployment (TiDB Cloud + a Linux host such as Render)

The same code runs locally on MySQL and in the cloud on TiDB Cloud; only the
settings differ. On the host, set these as **environment variables** (never
commit real values; `.env` files are ignored by Git):

| Variable | Value |
| --- | --- |
| `DB_HOST`, `DB_PORT`, `DB_NAME` | TiDB Cloud endpoint, `4000`, database name |
| `DB_USER`, `DB_PASSWORD` | a limited application user (SELECT, INSERT, UPDATE, DELETE), not root |
| `DB_SSL` | `true` (TLS with the certifi CA bundle; certificate and host name verified) |
| `DB_TIME_ZONE`, `TZ` | `+05:30`, `Asia/Kolkata` (TiDB Cloud runs in UTC) |
| `SECRET_KEY` | a long random value |
| `SESSION_COOKIE_SECURE` | `true` |
| `PROXY_FIX_HOPS` | `1` (one proxy in front of the app) |
| `FILE_STORAGE` | `database` (the host's disk can be wiped on restart) |
| `RESET_REQUIRE_BACKUP_DOWNLOAD` | `true` |
| `APP_BASE_URL` | the public https address |
| `MAIL_PROVIDER`, `BREVO_API_KEY`, `MAIL_*` | password-reset e-mails (see [E-mail on Render (Brevo)](#e-mail-on-render-brevo)) |

Build command: `pip install -r requirements.txt`. Start command:

```
gunicorn "app:create_app()" --bind 0.0.0.0:$PORT --workers 2 --timeout 120
```

On a cloud host (recognised by Render's own `RENDER` variable, or by any of
`PROXY_FIX_HOPS`, `DB_SSL` or `FILE_STORAGE=database`), the app refuses to start
unless `DB_HOST`, `DB_USER`, `DB_PASSWORD` and `DB_NAME` are set, so it never
falls back to a local database. The error names the missing settings only.
**Never run `flask init-db` against an existing cloud database.** To run the app
locally against TiDB, put the settings in `.env.tidb` and use
`start_coatwise_tidb.bat`.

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
- Forgot-password answers identically whether or not the email exists, is
  rate limited per address and per IP, and never logs reset links on a cloud host.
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
│   ├── file_store.py       uploaded photos and attachments (disk or database)
│   ├── reports.py          Phase 7 analytics, calculated from MySQL
│   ├── report_views.py     Phase 7 pages, exports and API
│   ├── report_export.py    Phase 7 PDF and Excel files (standard library only)
│   ├── workspace.py        dashboard key figures and the sidebar of each role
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

## Phase 7 Reports API

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/api/reports?period=today\|7d\|30d\|this_month\|prev_month\|this_year\|all\|custom&from=YYYY-MM-DD&to=YYYY-MM-DD` | The signed-in user's report: sections with summary figures (`raw` values), chart data and table rows. Every role gets only its own records; the Admin gets everything. An invalid range answers 400. |
