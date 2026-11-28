import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("production", "0005_run_snapshot_identity")]

    operations = [
        migrations.AlterField(model_name="productionrun", name="bom_version", field=models.PositiveIntegerField(editable=False)),
        migrations.AlterField(model_name="productionrun", name="finished_item", field=models.ForeignKey(
            editable=False, on_delete=django.db.models.deletion.PROTECT, related_name="production_runs", to="masters.item",
        )),
    ]
