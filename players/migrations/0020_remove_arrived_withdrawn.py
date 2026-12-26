from django.db import migrations


class Migration(migrations.Migration):
    """Moved to tournaments.Attendance: one mark per tournament."""

    dependencies = [
        ('players', '0019_player_display_name'),
        ('tournaments', '0037_move_attendance'),
    ]

    operations = [
        migrations.RemoveField(model_name='player', name='has_arrived'),
        migrations.RemoveField(model_name='player', name='withdrawn'),
    ]
