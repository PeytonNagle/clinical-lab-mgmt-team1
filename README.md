# Clinical Laboratory Management System (CLMS)

SFWE 403 semester project, Group 1. Django + PostgreSQL + Bootstrap.

## Features

- **Staff accounts and login**: seven roles, forced password change on first login, lockout after five wrong passwords with an email to the lab managers, and an activity log of who did what.
- **Patients and orders**: create, search, edit and remove patients; place test orders (BMP, CBC, lipid panel) with the patient's insurance; full order and result history per patient.
- **Samples**: collectors collect the sample and print a barcode label once; only the lab manager can reprint. Collecting is blocked when a test's supplies are out of stock or expired, and takes the supplies from stock.
- **Results**: technicians upload machine result files. Values outside the normal range are flagged high or low, and values past a critical limit are flagged critical.
- **Validation**: the technician validates the results, then the pathologist. Each step records who and when. Only validated results are released.
- **Inventory**: supply items and lots with expiry dates, low-stock and expiry alerts, reorders, and an emailed alert summary for the lab managers.
- **Billing**: the cashier checks out an order (cash, debit or credit) and prints a receipt.
- **Reports**: financial, inventory and operational reports for a date range.

## Run locally

```sh
python3 -m venv .venv
source .venv/bin/activate          # Windows (Git Bash): source .venv/Scripts/activate
pip install -r requirements.txt
# Once per machine: your own secret key (never share or commit it) and debug mode
python -c "import secrets; print(f'\nSECRET_KEY={secrets.token_urlsafe(50)}\nDEBUG=True')" >> .env
python manage.py migrate
python manage.py seed      # fake users, patients, orders, results and stock; safe to re-run
python manage.py runserver # http://127.0.0.1:8000/
```

Without `DATABASE_URL` in `.env` the app uses a local SQLite file, which is fine for testing. To use PostgreSQL, set `DATABASE_URL` as in `.env.example`.

Run the tests with `python manage.py test`.

### Test logins

Created by `seed`. **Fake and for local testing only. Never run `seed` on a shared or deployed server.**
Every account uses the password `TestPass123!`.

| Username       | Role               | Try this                                                        |
| -------------- | ------------------ | --------------------------------------------------------------- |
| `manager1`     | Lab manager (can also open `/admin/`) | Inventory, alerts, reorders, reports, staff accounts, locked accounts |
| `collector1`   | Specimen collector | Collect samples and print labels                                 |
| `tech1`        | Technician         | Upload results, then **Validate results**                       |
| `pathologist1` | Pathologist        | **Validate results** after the technician                       |
| `cashier1`     | Cashier            | Check out an order and print the receipt                        |
| `patient1`     | Patient (sign in on the **Patient** tab) | Their own validated results. Linked to the patient on the seeded Validated order |
| `provider1`    | Healthcare provider (**Healthcare provider** tab) | Validated results for orders with their license ID (the seeded Validated order's physician) |

- To add users in `/admin/`, first make `manager1` a superuser (one time; survives re-seeding):
  `python manage.py shell -c "from core.models import User; User.objects.filter(username='manager1').update(is_superuser=True)"`
- Seeded users skip the first-login password change. To test it, add a new user in `/admin/`.
- To give any patient a login, open the patient as `manager1` and click **Create portal login**. It shows a temporary password once.
- A provider sees orders whose physician license ID matches the **License ID** on their account. Set it in `/admin/` when you add a provider.

### Set up a new lab

Only lab managers can create accounts, so whoever installs the system creates the first one:
`python manage.py create_lab_manager <username> [--email EMAIL]`. It prints a temporary password, which the manager must change on first login.

### Account lockout

Five wrong passwords in a row lock that username (django-axes). A correct password before the fifth resets the count.
The lock never expires on its own. A lab manager unlocks it on **Locked accounts** (`/accounts/locked/`, in the navbar). The username is locked, not the computer, so others can still sign in from the same machine.

If the only lab manager is locked out, unlock them from the server:

```sh
python manage.py axes_reset_username <username>
```

When an account locks, every active lab manager with an email address gets one email, and the lockout goes in the activity log.

### Email

With no email settings, emails print in the `runserver` terminal. No account is needed.

To see them in an inbox, each person makes their own free [Mailtrap](https://mailtrap.io) sandbox (don't share credentials). It never delivers to real addresses.

1. In Mailtrap, open your sandbox's SMTP credentials and copy the username and password.
2. Add them to `.env` (see `.env.example`):

   ```sh
   EMAIL_HOST=sandbox.smtp.mailtrap.io
   EMAIL_PORT=2525
   EMAIL_HOST_USER=<username>
   EMAIL_HOST_PASSWORD=<password>
   ```

3. Check it: `python manage.py sendtestemail manager1@example.com` should land in your sandbox. Seeded users get `<username>@example.com`, so `manager1` receives the lab manager emails.
4. Restart `runserver`. Lockout and inventory alert emails now show up in your sandbox.

`CERTIFICATE_VERIFY_FAILED`? Python from python.org needs its certificates installed once: `open "/Applications/Python 3.13/Install Certificates.command"`.

Sending real email later only means pointing these settings at a real mail server. If sending fails, sign-in still works and the failure goes in the activity log.

## Folders

| Folder         | What goes in                                                                        | When                           |
| -------------- | ----------------------------------------------------------------------------------- | ------------------------------ |
| `core/`        | User model with roles, login and passwords, activity log, `role_required`           | MVP 1                          |
| `lab/`         | Patients, physicians, test orders, samples, barcodes, results, `importer.py`        | MVP 1                          |
| `inventory/`   | Supply items, stock lots with expiry, what each test uses, `stock.py`               | MVP 2                          |
| `billing/`     | Purchases, payment types, receipts                                                  | MVP 2                          |
| `reports/`     | Date-range reports: financial, inventory, operational                               | MVP 2                          |
| `templates/`   | HTML pages: `base.html` + one subfolder per app                                     | Every story                    |
| `config/`      | `settings.py` and `urls.py` (small edits only)                                      | When adding an app or URL      |
| `sample_data/` | Fake machine result `.txt` files                                                    | MVP 1                          |
| `static/`      | Custom CSS or images (only if needed)                                               | Anytime                        |

## Inside each app

| File        | Purpose                     |
| ----------- | --------------------------- |
| `models.py` | Database tables             |
| `views.py`  | Page logic                  |
| `urls.py`   | Page addresses (create it)  |
| `forms.py`  | Forms (create it)           |
| `admin.py`  | Admin panel setup           |
| `tests.py`  | Tests                       |

## Pages

Every page requires login except the login page.

| URL                | Page                                                                 |
| ------------------ | -------------------------------------------------------------------- |
| `/`                | Sends you to your role's home page (logged out: to login)            |
| `/home/<role>/`    | Placeholder home page per staff role, e.g. `/home/technician/`       |
| `/accounts/login/` | Login, with Staff / Patient / Healthcare provider tabs. Each tab signs in only its own role |
| `/portal/`         | Patient and provider home: only their own validated results, with flags (patient, healthcare provider) |
| `/patients/<id>/portal-login/` | Create a patient's portal login (lab manager, POST from the patient page) |
| `/accounts/logout/` | Logout (POST only, via the navbar button)                           |
| `/accounts/password/set/` | First login: replace the temporary password (forced until done) |
| `/accounts/password/change/` | Change password, from the navbar                             |
| `/patients/`       | Patient list with search; any staff role. Also linked in the navbar  |
| `/patients/new/`   | Create a patient account (any staff role)                            |
| `/patients/<id>/edit/` | Update a patient account (any staff role)                        |
| `/patients/<id>/remove/` | Remove (deactivate) a patient: lab manager, specimen collector, or cashier |
| `/orders/`         | Order list, newest first, 25 per page; any staff role. Also linked in the navbar |
| `/orders/new/`     | Place a test order, with insurance filled in from the patient (any staff role) |
| `/orders/<id>/`    | Order detail: patient, physician, insurance, tests, results and who validated them. **Validate results** button for the technician or pathologist whose turn it is |
| `/orders/<id>/validate/` | Validate the order's results (POST only, technician then pathologist) |
| `/orders/<id>/checkout/` | Take payment for an order: amount and cash, debit or credit (cashier). **Check out** button on the order page |
| `/receipts/<id>/`  | Printable receipt with lab info and a signature line (cashier, lab manager) |
| `/lab/collect/` | Collect samples (collector, lab manager). Also in the navbar |
| `/samples/<id>/label/` | Tube label with barcode (collector prints once; lab manager reprints) |
| `/lab/collect/samples/<id>/supplies/` | Run test supply check (collector runs, lab manager views) |
| `/staff/register/` | Create a staff account (lab manager only)                            |
| `/accounts/locked/` | Locked accounts, with an Unlock button for each (lab manager only). Also linked in the navbar |
| `/results/upload/` | Upload a machine result `.txt` file (technician). Format and Test IDs: top of `lab/importer.py` |
| `/results/validate/` | Orders waiting for your validation, critical ones first (technician, pathologist). Also linked in the navbar |
| `/inventory/`      | Supply list with stock left and next expiry (lab manager). Also linked in the navbar |
| `/inventory/new/`  | Add a supply item (lab manager)                                      |
| `/inventory/<id>/` | One item's lots, soonest expiry first, and which tests use it. Edit, remove and receive from here |
| `/inventory/<id>/receive/` | Receive a delivery: lot number, quantity and expiry (lab manager) |
| `/inventory/lots/<id>/edit/` | Correct a lot after a stock count (lab manager)            |
| `/inventory/<id>/reorder/` | Reorder a low item (lab manager). **Reorder** button in the alert panel |
| `/inventory/reorders/` | Open and received reorders; receive a reorder as a new lot (lab manager) |
| `/inventory/alerts/email/` | Email the alert summary to every lab manager now (POST only). **Email alert summary** button on the inventory page |
| `/lab-info/`      | Lab name, address, phone, hours and the low-stock percent (lab manager). Also linked in the navbar |
| `/reports/`       | Reports your role can open (lab manager, technician). Also linked in the navbar |
| `/reports/financial/` | Purchases in a date range with totals by payment type (lab manager) |
| `/reports/inventory/` | Stock levels today, plus units received, used, adjusted and removed in a date range (lab manager) |
| `/reports/operational/` | Turnaround from order to result, and tests run per analyzer and per technician, in a date range (technician, lab manager) |
| `/admin/`          | Django admin. Opens for users with `is_staff`; editing needs a superuser |

## Barcodes and labels

- A collector can print a sample's label once. Later visits show "already printed".
- Only the lab manager can reprint, and must give a reason.
- Prints and reprints (with reason) are in the activity log.

## Results and validation

- A result file is only accepted for an order whose sample has been collected. Once every test on an order has a result, the order is **Completed**.
- The technician opens **Validate results**, reviews the order and validates it: **Technician validated**. Then the pathologist validates it: **Validated**. Each step saves who and when, and goes in the activity log.
- Only **Validated** results are released to the patient and the ordering physician.
- Values outside the normal range are flagged **Low** or **High** (yellow). Values past a critical limit, such as potassium over 6.5 mmol/L, are flagged **Critical low** or **Critical high** (red), logged on upload, and listed first in the validation queue. The limits are on each panel's `ANALYTES` in `lab/models.py`.
- `seed` puts four orders at different steps: two **Completed** (one with a critical potassium), one **Technician validated** and one **Validated**. Orders 1 to 10 have no results, so the files in `sample_data/` still upload.

## Inventory and supply checks

- `seed` adds fake lots. The hematology reagent pack has no stock, so collecting a CBC sample is blocked. One BMP cartridge lot is expired.
- Collecting a sample takes its tests' supplies from stock, soonest-expiring first. Uploading results doesn't change stock.
- An item is low when its usable stock is under the low-stock percent (20% by default, set on **Lab info**). Lots expiring within 30 days are listed too. Both show in the alert panel on the inventory page.
- To email the alert summary to every lab manager, click **Email alert summary** on the inventory page, or run `python manage.py email_inventory_alerts` (for example once a day from cron or Windows Task Scheduler). Nothing is sent when there are no alerts.
- A superuser sets test supplies in `/admin/` under **Test supplies**.

## Rules

- Branch name: `SXFT-xx-short-name`. Never push to `main`.
- Changed a model? Run `python manage.py makemigrations` and commit the migration.

## UI conventions

- Feature not built yet? Show it greyed out with a hint: `{% include "partials/not_implemented.html" with label="Export" %}`.
