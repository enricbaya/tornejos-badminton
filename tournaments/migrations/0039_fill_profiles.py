from django.db import migrations
from django.db.models import Q


def forwards(apps, schema_editor):
    """Until now the tournaments used the school and age group of the player: note them down."""
    Player = apps.get_model('players', 'Player')
    Tournament = apps.get_model('tournaments', 'Tournament')
    Attendance = apps.get_model('tournaments', 'Attendance')
    for tournament in Tournament.objects.all():
        rows = {a.player_id: a for a in Attendance.objects.filter(tournament=tournament)}
        players = Player.objects.filter(
            Q(team_player1__divisions__tournament=tournament) | Q(team_player2__divisions__tournament=tournament)
            | Q(attendances__tournament=tournament)).distinct()
        for p in players:
            row = rows.get(p.pk) or Attendance(tournament=tournament, player=p)
            row.school, row.age_group = p.school, p.division
            row.save()


def backwards(apps, schema_editor):
    """Rows without any mark did not exist before."""
    apps.get_model('tournaments', 'Attendance').objects.filter(arrived=False, withdrawn=False).delete()


class Migration(migrations.Migration):

    dependencies = [
        ('players', '0021_player_birth_year_not_same_as'),
        ('tournaments', '0038_attendance_profile'),
    ]

    operations = [migrations.RunPython(forwards, backwards)]
