import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models

SEEDED_ITEMS = {
    "Serum separator tube (gold top)": ("consumable", 200),
    "EDTA tube (lavender top)": ("consumable", 200),
    "BMP reagent cartridge": ("reagent", 100),
    "Lipid panel reagent cartridge": ("reagent", 100),
    "Hematology reagent pack": ("reagent", 100),
    "Pipette tips": ("consumable", 1000),
}


def set_seeded_kinds(apps, schema_editor):
    SupplyItem = apps.get_model("inventory", "SupplyItem")
    for name, (kind, full) in SEEDED_ITEMS.items():
        SupplyItem.objects.filter(name=name, is_active=True).update(kind=kind, full_stock_quantity=full)


class Migration(migrations.Migration):

    dependencies = [
        ("inventory", "0002_seed_test_supplies"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name="supplyitem",
            name="kind",
            field=models.CharField(
                choices=[("reagent", "Reagent"), ("test_kit", "Test kit"), ("consumable", "Consumable")],
                default="consumable",
                max_length=20,
            ),
        ),
        migrations.AddField(
            model_name="supplyitem",
            name="full_stock_quantity",
            field=models.PositiveIntegerField(blank=True, null=True),
        ),
        migrations.CreateModel(
            name="Reorder",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("quantity", models.PositiveIntegerField()),
                ("placed_at", models.DateTimeField(auto_now_add=True)),
                (
                    "item",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, related_name="reorders", to="inventory.supplyitem"
                    ),
                ),
                (
                    "lot",
                    models.OneToOneField(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="reorder",
                        to="inventory.stocklot",
                    ),
                ),
                (
                    "placed_by",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="placed_reorders",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
            options={
                "ordering": ["-placed_at", "-pk"],
                "constraints": [
                    models.CheckConstraint(condition=models.Q(("quantity__gte", 1)), name="reorder_quantity_at_least_1")
                ],
            },
        ),
        migrations.RunPython(set_seeded_kinds, migrations.RunPython.noop),
    ]
