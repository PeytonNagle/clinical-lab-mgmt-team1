"""
Load FAKE seed data for LOCAL TESTING ONLY.

Every name, address, phone number, email and insurance number below is made up.
Never run this against a production database.

Usage: python manage.py seed
Safe to run more than once: existing rows are updated, not duplicated, and orders and stock
lots are added only while there are none.
"""

from datetime import date, timedelta

from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from core.models import User
from inventory.models import StockLot, SupplyItem
from lab.models import PANEL_MODELS, Patient, Sample, TestOrder, TestType

# Shared password for every seeded staff account (stored hashed via set_password).
SEED_PASSWORD = "TestPass123!"

# One account per staff role. Patient and healthcare_provider roles are not seeded.
STAFF_USERS = [
    {"username": "manager1", "role": User.Role.LAB_MANAGER, "first_name": "Maria", "last_name": "Lopez", "is_staff": True},
    {"username": "collector1", "role": User.Role.SPECIMEN_COLLECTOR, "first_name": "Daniel", "last_name": "Kim", "is_staff": False},
    {"username": "tech1", "role": User.Role.TECHNICIAN, "first_name": "Aisha", "last_name": "Patel", "is_staff": False},
    {"username": "pathologist1", "role": User.Role.PATHOLOGIST, "first_name": "Robert", "last_name": "Chen", "is_staff": False},
    {"username": "cashier1", "role": User.Role.CASHIER, "first_name": "Emily", "last_name": "Johnson", "is_staff": False},
]

# Fake patients. Matched on (first_name, last_name, date_of_birth) when re-seeding.
PATIENTS = [
    {"first_name": "James", "last_name": "Anderson", "date_of_birth": date(1985, 3, 14), "gender": Patient.Gender.MALE,
     "address": "1204 E Speedway Blvd, Tucson, AZ 85719", "phone": "520-555-0101", "email": "james.anderson@example.com",
     "insurance_provider": "Blue Cross Blue Shield", "insurance_policy_number": "BCBS-100234", "is_active": True},
    {"first_name": "Sofia", "last_name": "Martinez", "date_of_birth": date(1992, 7, 2), "gender": Patient.Gender.FEMALE,
     "address": "88 N Campbell Ave, Tucson, AZ 85705", "phone": "520-555-0102", "email": "sofia.martinez@example.com",
     "insurance_provider": "Aetna", "insurance_policy_number": "AET-558812", "is_active": True},
    {"first_name": "Michael", "last_name": "Brown", "date_of_birth": date(1970, 11, 23), "gender": Patient.Gender.MALE,
     "address": "450 W Grant Rd, Tucson, AZ 85705", "phone": "520-555-0103", "email": "",
     "insurance_provider": "UnitedHealthcare", "insurance_policy_number": "UHC-772019", "is_active": True},
    {"first_name": "Olivia", "last_name": "Nguyen", "date_of_birth": date(2001, 1, 30), "gender": Patient.Gender.FEMALE,
     "address": "3301 E Broadway Blvd, Tucson, AZ 85716", "phone": "520-555-0104", "email": "olivia.nguyen@example.com",
     "insurance_provider": "Cigna", "insurance_policy_number": "CIG-330945", "is_active": True},
    {"first_name": "Alex", "last_name": "Rivera", "date_of_birth": date(1998, 5, 9), "gender": Patient.Gender.OTHER,
     "address": "742 S 4th Ave, Tucson, AZ 85701", "phone": "520-555-0105", "email": "alex.rivera@example.com",
     "insurance_provider": "Humana", "insurance_policy_number": "HUM-610284", "is_active": True},
    {"first_name": "Linda", "last_name": "Thompson", "date_of_birth": date(1958, 9, 17), "gender": Patient.Gender.FEMALE,
     "address": "15 E Congress St, Tucson, AZ 85701", "phone": "520-555-0106", "email": "",
     "insurance_provider": "Medicare", "insurance_policy_number": "MCR-1EG4TE5MK72", "is_active": True},
    {"first_name": "David", "last_name": "Wilson", "date_of_birth": date(1979, 12, 5), "gender": Patient.Gender.MALE,
     "address": "2900 N Oracle Rd, Tucson, AZ 85705", "phone": "520-555-0107", "email": "david.wilson@example.com",
     "insurance_provider": "Blue Cross Blue Shield", "insurance_policy_number": "BCBS-100877", "is_active": False},
    {"first_name": "Grace", "last_name": "Okafor", "date_of_birth": date(1988, 4, 21), "gender": Patient.Gender.FEMALE,
     "address": "610 E 6th St, Tucson, AZ 85705", "phone": "520-555-0108", "email": "grace.okafor@example.com",
     "insurance_provider": "AHCCCS", "insurance_policy_number": "AHC-A12345678", "is_active": True},
    {"first_name": "Taylor", "last_name": "Reed", "date_of_birth": date(2005, 8, 12), "gender": Patient.Gender.UNKNOWN,
     "address": "1717 E Fort Lowell Rd, Tucson, AZ 85719", "phone": "520-555-0109", "email": "taylor.reed@example.com",
     "insurance_provider": "Aetna", "insurance_policy_number": "AET-559031", "is_active": True},
    {"first_name": "Carlos", "last_name": "Garcia", "date_of_birth": date(1965, 2, 28), "gender": Patient.Gender.MALE,
     "address": "5100 E Grant Rd, Tucson, AZ 85712", "phone": "520-555-0110", "email": "carlos.garcia@example.com",
     "insurance_provider": "UnitedHealthcare", "insurance_policy_number": "UHC-773560", "is_active": True},
]

# Fake ordering physicians: (name, license ID, phone).
PHYSICIANS = [
    ("Dr. Ana Patel", "AZ-12345", "520-555-0201"),
    ("Dr. Marcus Webb", "AZ-23456", ""),
    ("Dr. Priya Shah", "AZ-34567", "520-555-0203"),
]

# Enough to fill more than one page of the order list (25 per page).
ORDER_COUNT = 30


def seed_orders():
    """Spread orders over the active patients and the last 30 days. Skipped once any order exists."""
    if TestOrder.objects.exists():
        return 0
    patients = list(Patient.objects.filter(is_active=True))
    staff = list(User.objects.filter(username__in=[u["username"] for u in STAFF_USERS]))
    test_types = list(TestType.objects.all())
    now = timezone.now()
    for i in range(ORDER_COUNT):
        name, license_id, phone = PHYSICIANS[i % len(PHYSICIANS)]
        patient = patients[i % len(patients)]
        order = TestOrder.objects.create(
            patient=patient,
            source=TestOrder.Source.PHONE_IN if i % 3 == 0 else TestOrder.Source.WALK_IN,
            physician_name=name,
            physician_license_id=license_id,
            physician_phone=phone,
            insurance_provider=patient.insurance_provider,
            insurance_policy_number=patient.insurance_policy_number,
            entered_by=staff[i % len(staff)],
        )
        # One to three tests per order; created_at is set on create, so move it back afterwards.
        order.tests.set(test_types[: i % len(test_types) + 1])
        TestOrder.objects.filter(pk=order.pk).update(created_at=now - timedelta(hours=23 * (ORDER_COUNT - i)))
    return ORDER_COUNT


# Orders (by position, oldest first) that get a collected sample and results, and the step each one is at.
# Orders 1 to 10 are left alone because the files in sample_data/ use them.
RESULT_ORDERS = [
    (10, TestOrder.Status.COMPLETED),
    (15, TestOrder.Status.COMPLETED),
    (20, TestOrder.Status.TECH_VALIDATED),
    (25, TestOrder.Status.VALIDATED),
]

# Normal values for each panel. The first result order gets a critical potassium instead.
NORMAL_VALUES = {
    "BMP": {"glucose": "92", "sodium": "140", "potassium": "4.1"},
    "CBC": {"wbc": "7.2", "hemoglobin": "14.1", "platelets": "250"},
    "LIPID": {"total_cholesterol": "185", "hdl": "55", "ldl": "110", "triglycerides": "130"},
}
CRITICAL_POTASSIUM = "7.1"


def seed_results():
    """Give a few orders a sample and results at each validation step (SXFT-119). Skips orders that have a sample."""
    orders = list(TestOrder.objects.order_by("created_at", "pk"))
    collector = User.objects.get(username="collector1")
    tech = User.objects.get(username="tech1")
    pathologist = User.objects.get(username="pathologist1")
    created = 0
    for position, status in RESULT_ORDERS:
        if position >= len(orders):
            continue
        order = orders[position]
        if Sample.objects.filter(order=order).exists():
            continue
        measured = order.created_at + timedelta(hours=2)
        Sample.objects.create(
            order=order, sample_type=Sample.SampleType.BLOOD,
            collected_by=collector, collected_at=order.created_at + timedelta(hours=1),
        )
        for test in order.tests.all():
            values = dict(NORMAL_VALUES[test.code])
            if test.code == "BMP" and created == 0:
                values["potassium"] = CRITICAL_POTASSIUM
            PANEL_MODELS[test.code].objects.create(order=order, performed_by=tech, measured_at=measured, **values)
        fields = {"status": status}
        if status in (TestOrder.Status.TECH_VALIDATED, TestOrder.Status.VALIDATED):
            fields.update(tech_validated_by=tech, tech_validated_at=measured + timedelta(hours=1))
        if status == TestOrder.Status.VALIDATED:
            fields.update(validated_by=pathologist, validated_at=measured + timedelta(hours=2))
        TestOrder.objects.filter(pk=order.pk).update(**fields)
        created += 1
    return created


def seed_portal_users():
    """One patient login and one provider login for the portal (SXFT-126), tied to a validated order.

    patient1 is linked to the patient of the seeded Validated order, and provider1 gets that order's
    physician license, so both see a result straight away. Safe to re-run: existing links are kept.
    """
    order = TestOrder.objects.filter(status=TestOrder.Status.VALIDATED).order_by("pk").first()
    if order is None:
        return 0
    created = 0

    patient = Patient.objects.filter(user__username="patient1").first() or order.patient
    patient_user, new = User.objects.update_or_create(
        username="patient1",
        defaults={"role": User.Role.PATIENT, "first_name": patient.first_name, "last_name": patient.last_name,
                  "email": "patient1@example.com", "must_change_password": False},
    )
    created += new
    if patient.user_id != patient_user.pk:
        patient.user = patient_user
        patient.save(update_fields=["user"])

    provider = User.objects.filter(username="provider1").first()
    license_id = provider.license_id if provider and provider.license_id else order.physician_license_id
    name = next((n for n, lic, _ in PHYSICIANS if lic == license_id), order.physician_name)
    first_name, _, last_name = name.removeprefix("Dr. ").partition(" ")
    provider_user, new = User.objects.update_or_create(
        username="provider1",
        defaults={"role": User.Role.HEALTHCARE_PROVIDER, "first_name": first_name, "last_name": last_name,
                  "email": "provider1@example.com", "license_id": license_id, "must_change_password": False},
    )
    created += new

    for user in (patient_user, provider_user):
        user.set_password(SEED_PASSWORD)
        user.save(update_fields=["password"])
    return created


# Fake deliveries: (supply item name, lot number, quantity, days until expiry).
# One lot is already expired and one item is out of stock, so the inventory pages show both cases.
STOCK_LOTS = [
    ("Serum separator tube (gold top)", "SST-24117", 40, 120),
    ("Serum separator tube (gold top)", "SST-23980", 6, 10),
    ("EDTA tube (lavender top)", "EDTA-55102", 30, 200),
    ("BMP reagent cartridge", "BMP-R-0931", 25, 90),
    ("BMP reagent cartridge", "BMP-R-0874", 10, -5),
    ("Lipid panel reagent cartridge", "LIP-R-1120", 15, 60),
    ("Pipette tips", "TIP-77810", 500, 365),
]


def seed_stock():
    """Add the fake lots to the supply items from the inventory migration. Skipped once any lot exists."""
    if StockLot.objects.exists():
        return 0
    manager = User.objects.get(username="manager1")
    today = timezone.localdate()
    created = 0
    for name, lot_number, quantity, days in STOCK_LOTS:
        item = SupplyItem.objects.filter(name=name, is_active=True).first()
        if item is None:
            continue
        StockLot.objects.create(
            item=item, lot_number=lot_number, quantity=quantity,
            expiry_date=today + timedelta(days=days), received_by=manager,
        )
        created += 1
    return created


class Command(BaseCommand):
    help = "Load FAKE seed data (staff users, portal logins, patients, orders and stock) for local testing only."

    @transaction.atomic
    def handle(self, *args, **options):
        users_created = 0
        for data in STAFF_USERS:
            username = data["username"]
            user, created = User.objects.update_or_create(
                username=username,
                defaults={
                    "role": data["role"],
                    "first_name": data["first_name"],
                    "last_name": data["last_name"],
                    "email": f"{username}@example.com",
                    "is_staff": data["is_staff"],
                    "must_change_password": False,
                },
            )
            # Always (re)set the known password so the team can log in after re-seeding.
            user.set_password(SEED_PASSWORD)
            user.save(update_fields=["password"])
            users_created += created

        patients_created = 0
        for data in PATIENTS:
            lookup = {key: data[key] for key in ("first_name", "last_name", "date_of_birth")}
            defaults = {key: value for key, value in data.items() if key not in lookup}
            _, created = Patient.objects.update_or_create(**lookup, defaults=defaults)
            patients_created += created

        orders_created = seed_orders()
        results_created = seed_results()
        portal_users_created = seed_portal_users()
        lots_created = seed_stock()

        self.stdout.write(self.style.SUCCESS(
            f"Seed complete: {len(STAFF_USERS)} users, {len(PATIENTS)} patients "
            f"({users_created} users, {patients_created} patients, {orders_created} orders, "
            f"{results_created} orders with results, {portal_users_created} portal logins and "
            f"{lots_created} stock lots newly created)"
        ))
