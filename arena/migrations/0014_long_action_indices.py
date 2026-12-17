from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("arena", "0013_profile")]

    operations = [
        migrations.RemoveConstraint(model_name="ainote", name="unique_arena_note_per_action"),
        migrations.AlterField(model_name="ainote", name="index", field=models.PositiveIntegerField()),
        migrations.AlterField(model_name="modelrun", name="index", field=models.PositiveIntegerField(blank=True, null=True)),
        migrations.AddConstraint(model_name="ainote", constraint=models.UniqueConstraint(
            fields=("game", "index"), name="unique_arena_note_per_action")),
    ]
