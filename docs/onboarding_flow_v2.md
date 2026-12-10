# Onboarding flow v2: 5 onboarding steps, then the official project (2026-12-09)

Requested by Scott Graham. Branch suite-v2-project-flow. Rollback: set ONBOARDING_FLOW=v1 to get the previous section order and gate back.

## Customer steps (/intake/f/<token>)

| # | Step | Section id | What it does |
|---|------|-----------|--------------|
| 1 | Confirm your purchase | 0 (welcome) | The signed Qwilr agreement and executive summary as a project narrative: situation, goals, things to keep in mind, scope of work (line items with qty > 0, split into one-time and monthly), and payment terms. **Confirm purchase**, or **Something's not right**, which records the customer's note and queues a purchase-flag notification to the team. |
| 2 | Identity & group information | 10 | Contact, legal name, entity, EIN, Type 2 NPI, primary address. Checked with external data: NPPES (NPI Registry) lookup, ZIP to city/state/county, address check (USPS when configured, Census geocoder otherwise). |
| 3 | Choose your payers | 7 (credentialing deals only) | Shows "X of N selected", where N is the payer count in the agreement (recap payer_count). Unchecked boxes are disabled at N; the server also trims additions past N (existing selections are never removed by the trim) and tells the customer to contact their Account Executive to add more. Unchecking a payer now saves (payers.selected is a replace path in suite/answer_merge.py; every other answer stays merge-only). |
| 4 | First payment | 16 | Unchanged: one-time-fee rules, the early-pay discount, Stripe invoice when STRIPE_SECRET_KEY is set, "Invoice will be sent" / **Skip payment for now** otherwise. |
| 5 | Your project is created | 17 | When the gate is met (purchase confirmed, identity basics, payers if credentialing, payment paid/skipped/nothing due): the project is created in the Projects DB, the team is notified, Genesis (demo) and QuickBooks records are queued, and the customer sees the project number, services, AE, the project CC address and the project task list. If something is missing, the page lists it with links. |

Everything after step 5 is a **project task** (same forms, same answers, unchanged field ids): BAA (15, first project task when BAA is required; it was never part of the payment gate), Practice details (11), Owners & contacts (12), Locations (13), Tax ID & documents (14), Consulting (21), the Credentialing Kickoff detail forms, and the RCM Onboarding forms (31 to 34, plus 6 for RCM-only deals).

## Official project (cred_app/projects.py)

Created once per intake (idempotent) by milestone.maybe_confirm, before the Genesis outbox enqueue. Intakes confirmed before v2 are **not** backfilled.

Tables (suite DB): suite_projects (project_code P-00001, products, status, AE, PM / Credential Manager / RCM Manager, consulting / credentialing / RCM Lead with assigned-at, dates, first payment, notes, soft delete), suite_project_audit, suite_project_notifications, quickbooks_sync, suite_project_messages. intake_deals gains ae_name, ae_email (set at provisioning or via /api/sync/project-team from the HubSpot deal owner).

Status moves New to "Leads assigned" automatically when every sold product has a Lead.

### Notifications and Lead assignment by email reply

new_project (and purchase_flag) rows are **queued** in suite_project_notifications with recipients, subject, body, Reply-To and
Message-ID. The suite has no mail sender. scripts/project_mail_deliver.py (box) writes .eml files (log) or sends through SMTP with --send.

**Delivery restriction (on by default, Scott 2026-12-09: "Don't send emails yet to anyone but me").** PROJECT_MAIL_ALLOWLIST
(grid Settings key project_mail_allowlist; default scottg@continuant.com; * = no restriction). The notification feed returns one
message per recipient (roles merged, e.g. Scott as Project Manager and Consulting Manager), each with a role-specific header
(ACTION NEEDED for a product manager, FYI for the AE). A recipient not on the allowlist is never addressed: their copy goes to the
allowlist as "[Review copy] ..." with "Would have gone to: Name <email> (Role)" at the top. The box script enforces the allowlist
a second time. Render has no SMTP configured, so the suite only queues; scripts/project_mail_deliver.py runs on the box (log by
default, --send over SMTP). To lift the restriction later: set project_mail_allowlist to * (or the full list).

**Customers already mid-flow under v1.** flow_v2_since is stamped once, at the first start of the v2 code. An intake that was
confirmed before then and has no v2 project keeps the v1 steps (flow v1, no Project created step) on the same link and is not
given a project automatically. Everyone else (not yet confirmed) moves to v2 on their existing link; saved answers and current_step
are unchanged because section ids are unchanged. ONBOARDING_FLOW=v1 switches everything back.

Recipients (defaults Scott named; each is a setting / env var):

| Role | Default | Owns (assigns the Lead for) |
|---|---|---|
| Account Executive | the HubSpot deal owner (PROJECT_NOTIFY_AE only if unknown) | - |
| Project Manager | Scott Graham, scottg@continuant.com | - |
| Consulting Manager | Scott Graham, scottg@continuant.com | Consulting |
| Credentialing Manager | Lindsay Pauly, lindsay@drcred.com | Credentialing |
| RCM Manager | Brigette Caldwell, brigette@drcred.com | RCM |

Any other unknown recipient falls back to PROJECT_NOTIFY_DEFAULT (scottg@continuant.com).

The email subject starts with [P-000NN]. The body lists each product with its owner and says: reply to this email, put the
Lead's name or email on the FIRST LINE ONLY (e.g. "Casey Smith" or "casey@drcred.com"); a manager owning several products
on the project may write "Credentialing: Casey Smith". Reply-To is the project's +proj-<id> address and Message-ID is
<suite-proj-<id>-new-project@<inbox domain>>, so a reply is matched to the project by the tag or by In-Reply-To / References.

When the message-ingest endpoint (POST /cred/api/sync/project-messages, also used by scripts/ingest_project_email.py) files a
message that (a) is a reply (In-Reply-To/References our Message-ID, or "Re:" + the project tag in the subject) and (b) comes
from the configured owner email of a product on that project, it sets that product's Lead from the first typed line
(quoted text is ignored). The name/email is matched exactly against known staff (the project_staff setting, which the box
can push from customers.db resources with POST /cred/api/sync/project-staff, plus the configured managers): a match is
stored with its canonical name and email and marked verified; anything else is stored as given and flagged **unverified**.
Replies from anyone else, or naming a product the sender does not own, change nothing. Every assignment records who assigned
it (reply:<email> or staff:<name>), when, how (email_reply or grid) and verified/unverified, shown on the project record,
in the grid's "Lead assigned by" column and in the change log. Managers can also set or change a Lead directly in the grid.

Note: the sender check trusts the From header of mail that reached the project inbox; if that inbox accepts outside mail,
add an SPF/DKIM check at ingest before relying on it.

### QuickBooks (automatic, no approval step)

cred_app/qb.py. At project creation (and again on every Stripe payment / gate re-check, and when the project is set to
Complete) the suite plans the QuickBooks records from the signed Qwilr agreement and queues them in **qb_sync**, one row per
(project, item_key):

| item_key | QBO object | When it is ready |
|---|---|---|
| customer | Customer | now. Matched, not duplicated: the payload has match {DisplayName, PrimaryEmailAddr}; the sync job queries QBO first. A customer already synced for another project with the same name + email is reused by the suite automatically. |
| invoice:1..n | Invoice, one per one-time installment of the Qwilr payment terms (e.g. 50% now / 50% in 90 days, 30% deposit / 70% in 60 days) | installment 1 now; later ones on their due date (status waiting until not_before) |
| recurring | RecurringTransaction (monthly Invoice template) for maintenance / RCM lines | when the project is marked Complete (CHS policy; the Qwilr start rule is noted on the schedule) |
| payment:<seq> / payment:full | Payment with LinkedTxn to the matching invoice | when the Stripe payment is recorded and that invoice is synced |

Amounts: qty > 0 lines only, at the signed price (line_total, or qty x unit_price less discount_percent / discount_amount).
Each installment splits every setup line by the same share (last line absorbs rounding, so lines add up to the
installment exactly). Paying in full with the quick-pay discount gives one invoice with every setup line in full plus a
DiscountLineDetail line, and one payment:full. RCM "% of collections or $X minimum" lines are templated at the minimum
and flagged variable_amount. The schedule math is the same billing.build_schedule the Stripe flow uses.

Idempotent: a row is created once; while unsynced its payload stays current; a synced row is never rewritten (if the
agreement changes afterwards the row gets a review note); an installment that drops out of the plan is cancelled unless
already synced. Deleting a project cancels its unsynced rows. Parent ids are filled into payloads when read
(CustomerRef.value, LinkedTxn.TxnId), and an item is ready only when its parent is synced.

Sync job API (bearer CRED_SYNC_TOKEN), or the CLI scripts/qb_queue.py (list / show / synced / failed):
- GET /cred/api/sync/qb/pending[?include_blocked=1&include_test=1]: test projects (is_test) are excluded unless include_test=1: ready items in order customer, invoice, recurring, payment
- GET /cred/api/sync/qb/items/{id}: one item with its resolved payload
- POST /cred/api/sync/qb/items/{id}/synced {qbo_id, doc_number?, matched_existing?}: repeat with the same id is OK; a different id is 409
- POST /cred/api/sync/qb/items/{id}/failed {error}: stays listed for retry (attempts counted)

Payload shapes (dollars):
- customer: {match: {DisplayName, PrimaryEmailAddr, rule}, Customer: {DisplayName, CompanyName, GivenName, FamilyName, PrimaryEmailAddr: {Address}, PrimaryPhone: {FreeFormNumber}, BillAddr: {...}, Notes}}
- invoice: {match: {DocNumber, rule}, Invoice: {DocNumber "<project code>-<seq>", TxnDate, DueDate, CustomerRef: {value}, Line: [SalesItemLineDetail {ItemRef: {name: QUICKBOOKS_SETUP_ITEM}, Qty, UnitPrice} | DiscountLineDetail], BillEmail, CustomerMemo, PrivateNote}, total_cents, expected_TotalAmt}
- recurring: {RecurringTransaction: {Invoice: {RecurringInfo: {Name, RecurType: Automated, Active, ScheduleInfo: {IntervalType: Monthly, NumInterval: 1, StartDate}}, CustomerRef, Line [ItemRef QUICKBOOKS_RECURRING_ITEM], ...}}, monthly_cents, starts, variable_amount}
- payment: {Payment: {TotalAmt, TxnDate, PaymentRefNum (Stripe id), CustomerRef, PaymentMethodRef: {name: Stripe}, DepositToAccountRef: {name: QUICKBOOKS_DEPOSIT_ACCOUNT}, Line: [{Amount, LinkedTxn: [{TxnId, TxnType: Invoice}]}], PrivateNote}, amount_cents}

No TIN, SSN or bank numbers are in any payload.

### Genesis (demo only)

genesis.py now refuses to push unless GENESIS_API_BASE is https and its host is in GENESIS_ALLOWED_HOSTS (default genesis-demo.chs.continuant.com). Production Genesis stays read-only.

## Projects grid (staff only): /cred/admin/projects

Admin password session. Spreadsheet-style: click a cell, type or Enter / F2 / double-click to edit, Enter / Tab / arrows to move, Esc to cancel. Status and date cells have pickers. Sort by any column, search all columns, filter by status / product / "Leads needed", show test rows, add row, delete (confirm; soft delete), CSV export (formula-injection safe). Each save PATCHes only the cell that changed with if_updated_at (409 on a conflicting edit); unknown or read-only fields are rejected; nothing is ever blanked by omission. Every change is written to suite_project_audit as staff:<name> (the "Your name" box; admin auth is one shared password). The side panel shows Leads, Genesis, QuickBooks, notifications, the project email repository and the change log. **Settings** edits the recipients and the project inbox.

APIs: GET/POST /cred/api/admin/projects, GET/PATCH/DELETE (?confirm=DELETE) /cred/api/admin/projects/{id}, GET /cred/api/admin/projects.csv, GET/PUT /cred/api/admin/project-settings, GET /cred/api/admin/quickbooks-queue.

## Project email repository

Each project's CC address is <local>+proj-<id>@<domain> from PROJECT_EMAIL_INBOX (shown to the customer on step 5 and on the grid). POST /cred/api/sync/project-messages (bearer CRED_SYNC_TOKEN) files messages by their +proj-<id> tag, idempotent per Message-ID; it stores headers and a short snippet only. scripts/ingest_project_email.py parses exported .eml or JSON files (dry run by default). Nothing connects to a mailbox.

## Box sync

GET /cred/api/sync/projects is the feed for /workspace/customer-sat/project_sync.py (apply_project_feed: project code and Leads into deal_projects and the projects owner fields).

## Config keys

| Setting (grid Settings) | Env var | Default |
|---|---|---|
| project_notify_default | PROJECT_NOTIFY_DEFAULT | scottg@continuant.com |
| project_notify_ae | PROJECT_NOTIFY_AE | (default; the deal owner is used when known) |
| project_notify_pm / _name | PROJECT_NOTIFY_PM / _NAME | scottg@continuant.com / Scott Graham |
| project_notify_consulting_manager / _name | PROJECT_NOTIFY_CONSULTING_MANAGER / _NAME | scottg@continuant.com / Scott Graham |
| project_notify_cred_manager / _name | PROJECT_NOTIFY_CRED_MANAGER / _NAME | lindsay@drcred.com / Lindsay Pauly |
| project_notify_rcm_manager / _name | PROJECT_NOTIFY_RCM_MANAGER / _NAME | brigette@drcred.com / Brigette Caldwell |
| project_email_inbox | PROJECT_EMAIL_INBOX | scott.graham@drcred.com (CC / Reply-To scott.graham+proj-<id>@drcred.com) |
| project_staff | PROJECT_STAFF | empty (one "Name <email>" per line; or pushed by the box) |
| | ONBOARDING_FLOW | v2 |
| | GENESIS_API_BASE / GENESIS_API_TOKEN | unset (push off) |
| | GENESIS_ALLOWED_HOSTS | genesis-demo.chs.continuant.com |
| | QUICKBOOKS_SETUP_ITEM / QUICKBOOKS_RECURRING_ITEM / QUICKBOOKS_DEPOSIT_ACCOUNT | item / account names in the payloads (defaults: Setup / implementation fee, Monthly services, Stripe clearing) |
| | QUICKBOOKS_ENV, _REALM_ID, _CLIENT_ID, _CLIENT_SECRET, _REFRESH_TOKEN | reserved for a future live push |

A grid setting overrides the env var, which overrides the default.

**Moving the inbox to projects@drcred.com** is one change: set project_email_inbox to projects@drcred.com in the grid's
Settings (or PROJECT_EMAIL_INBOX on Render). New CC / Reply-To addresses become projects+proj-<id>@drcred.com. Messages to the
old scott.graham+proj-<id>@drcred.com addresses still file correctly, because matching uses only the +proj-<id> tag and the
Message-ID, not the inbox name. Make sure the new mailbox supports plus-addressing.

## Bulk load / reset of the Projects grid (sync token)

`POST /cred/api/sync/projects/load` (bearer CRED_SYNC_TOKEN, not reachable from the browser). Body: `{"projects": [{...grid fields, hubspot_deal_id required}], "replace_all": false, "dry_run": true, "confirm": ""}`.

- Default is a **dry run** (validates every row, returns counts).
- `replace_all` with `dry_run: false` and `confirm: "DELETE ALL PROJECTS"` first **hard-deletes** every project and its dependents (audit, project emails, notifications, QuickBooks queue items) in one transaction; numbering restarts at P-00001. Intakes, submissions, customers, BAA and Genesis push rows are not touched.
- Rows are created exactly like "+ Add row" (no intake, `source = deal_load`): **no notification is queued, no QuickBooks item, no Genesis push**. A row whose `hubspot_deal_id` already exists is skipped.
- When the customer of a loaded deal later reaches step 5, `create_official` **adopts** the loaded row (sets its intake, audit "adopted") instead of creating a duplicate, then queues the normal notification / QuickBooks items.

## Grid columns: # Providers, # Payers, TCV $, Project $, First Pmt, MRR Est. $ (user t471u)

Columns on `suite_projects` (added by an idempotent ALTER TABLE at start-up): `provider_count`, `payer_count` (integers), `tcv_cents`, `project_cents`, `first_pmt_cents`, `mrr_est_cents` (integer cents). NULL = blank; 0 is a value.

Grid order: Project, Practice, Products, **# Providers, # Payers, TCV $**, Status, ... ETA, **Project $, First Pmt, MRR Est. $**, First payment, Emails, ...
Money is shown as $ with commas; inline editing accepts `12`, `$12,500`, `12500.50`; blank clears the cell. Every edit is logged with the SSO actor.
Also in the admin API (list/detail), `GET /api/sync/projects`, `POST /api/sync/projects/load`, CSV export, search and column sort.
New sync-token endpoint: `PATCH /api/sync/projects/{id}` body `{"fields": {...}}` — merge-only, same validation and change log as the grid (actor `sync:project-update`).

Follow-up (user t472u): the "# Providers" column is labelled **Qwilr # Providers** and is filled from the signed Qwilr provider count. "# Payers" is the Qwilr payer count, using the top of a band ("up to 15 payers" = 15). First Pmt treats the RCM Implementation fee as part of the one-time project fees.

## Project tier (user t483u, 2026-12-10)

Every HubSpot Closed/Won deal gets a grid project (no small-deal filter; Tebra-SPIF-only and closed-lost deals are still ignored) and every project carries one **Tier**, a read-only column right after **TCV $**:

| Tier | Rule (first match wins) |
|---|---|
| **Platinum** | TCV $10,000 or more, any product mix (Platinum wins even when RCM was sold) |
| **Gold** | TCV $5,000 to $9,999, **or** any deal where RCM was sold (RCM = 'rcm' in the project's products) |
| **Silver** | TCV under $5,000 and no RCM |

TCV for the grid is the signed Qwilr value (one-time + 12 x monthly) when a signed Qwilr exists, otherwise the HubSpot deal TCV. An unknown TCV with no RCM leaves the tier blank until a TCV is saved.
Implementation: `suite_projects.project_tier` (idempotent ALTER at start-up), derived by `projects.tier_of(tcv_cents, products)` on add, load and every PATCH (grid or sync token) when TCV or products change; it is audited like any edit and cannot be set directly (400). `ensure_schema()` also runs `retier_all()`, which tags rows that predate the column. Exposed in the admin list/detail, `GET /api/sync/projects`, the CSV export, the grid column (sortable, search) and a **Tier** filter (All / Platinum / Gold / Silver / No tier yet). Tests: `tests/test_project_tier.py`.


### Commission tier and default view (user t484u, 2026-12-10)
A fourth tier, **Commission**, is for deals that need no resources assigned: Tebra SPIF / SPIFF only. They are logged (no longer ignored) with `products = "commission"`, take precedence over every TCV tier, get **no Leads, no managers, no tasks or template work** and show status / Leads column **"No action required"** (status `No action required`, set automatically). A SPIF bundled with other services is not commission: `commission` is dropped when real products are present and the deal is tiered normally by TCV / RCM. If a commission project later gets a real product, it is re-tiered, the status returns to New and the default manager is filled.
The grid opens with the **Tier filter = "Platinum + Gold (default)"** because those projects get proactive project management (untiered rows stay visible so a new row never vanishes). Switch the filter to All tiers, Platinum, Gold, Silver, Commission or No tier yet to see the rest; the count shows "x of y projects".

### N/A for the count columns (Scott, 2026-12-10)
Consulting-only projects with no provider or payer count show **N/A** in "Qwilr # Providers" and "# Payers". The count columns are INTEGER but store the text `N/A`; `_clean_number` accepts `N/A` / `NA` (case-insensitive) for `provider_count` / `payer_count`, the grid displays it as N/A, and the CSV export writes N/A. Blank still means "not filled yet".
