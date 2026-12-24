from django.db import migrations
from django.utils import timezone


def release(apps, schema_editor):
    """Price checks are now off: publish the held tips of matches that have not
    kicked off. Started matches stay as they were, so the record is not
    changed after the result is known."""
    Prediction = apps.get_model("predictions", "Prediction")
    ids = list(Prediction._base_manager.filter(withheld=True, match__kickoff__gt=timezone.now())
               .values_list("pk", flat=True))
    Prediction._base_manager.filter(pk__in=ids).update(withheld=False, withheld_reason="")


class Migration(migrations.Migration):
    dependencies = [("predictions", "0026_prediction_locked_at")]
    operations = [migrations.RunPython(release, migrations.RunPython.noop)]
