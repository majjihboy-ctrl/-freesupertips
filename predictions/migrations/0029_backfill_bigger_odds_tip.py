from django.db import migrations
from django.utils import timezone


def backfill(apps, schema_editor):
    """Give tips for matches not yet kicked off their risk-level tips once,
    including ones already locked for today, and show tips hidden only for
    arriving late. Main tips are not rewritten."""
    from predictions import bigger_odds, pick_engine
    Prediction = apps.get_model("predictions", "Prediction")
    (Prediction._default_manager.db_manager(schema_editor.connection.alias)
     .filter(withheld_reason="late", match__kickoff__gt=timezone.now())
     .update(withheld=False, withheld_reason=""))
    qs = list(Prediction._default_manager.db_manager(schema_editor.connection.alias)
              .filter(source="bzzoiro", match__kickoff__gt=timezone.now(), alt_label="", big_label="")
              .select_related("match__home_team", "match__away_team"))
    if not qs:
        return
    stats = pick_engine.stats_from_cells()
    changed = [p for p in qs if bigger_odds.apply(p, stats)]
    Prediction._default_manager.db_manager(schema_editor.connection.alias).bulk_update(
        changed, bigger_odds.FIELDS, batch_size=200)


class Migration(migrations.Migration):
    dependencies = [("predictions", "0028_bigger_odds_tip")]
    operations = [migrations.RunPython(backfill, migrations.RunPython.noop)]
