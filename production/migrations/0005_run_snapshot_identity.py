import django.db.models.deletion
from django.db import migrations, models
from django.db.models.functions import Cast, Coalesce


def backfill_snapshot(apps, schema_editor):
    alias = schema_editor.connection.alias
    runs = apps.get_model("production", "ProductionRun").objects.using(alias)
    boms = apps.get_model("masters", "BOM").objects.using(alias).filter(pk=models.OuterRef("bom_id"))
    outputs = apps.get_model("inventory", "StockMovement").objects.using(alias).filter(
        source_reference=models.OuterRef("reference"), movement_type="PRODUCTION_OUTPUT",
    ).order_by("pk")
    drafts = apps.get_model("core", "AuditEvent").objects.using(alias).filter(
        entity="productionrun", action="draft_created", object_id=models.OuterRef("pk"), details__bom_version__isnull=False,
    ).order_by("pk").annotate(snapshot_version=Cast("details__bom_version", models.PositiveIntegerField()))
    runs.update(
        finished_item_id=Coalesce(models.Subquery(outputs.values("item_id")[:1]), models.Subquery(boms.values("product__item_id")[:1])),
        bom_version=Coalesce(models.Subquery(drafts.values("snapshot_version")[:1]), models.Subquery(boms.values("version")[:1])),
    )


class Migration(migrations.Migration):
    dependencies = [
        ("production", "0004_productionrun_created_at"), ("core", "0001_initial"), ("inventory", "0005_purchase_receipt_reversal"),
    ]

    operations = [
        migrations.AddField(model_name="productionrun", name="bom_version", field=models.PositiveIntegerField(editable=False, null=True)),
        migrations.AddField(model_name="productionrun", name="finished_item", field=models.ForeignKey(
            editable=False, null=True, on_delete=django.db.models.deletion.PROTECT, related_name="production_runs", to="masters.item",
        )),
        migrations.RunPython(backfill_snapshot, migrations.RunPython.noop),
    ]
