from django.db import migrations
from django.db.models import Q
from django.utils import timezone


def forwards(apps, schema_editor):
    """Arrived / withdrawn were stored in the player: they belong to the last tournament played."""
    Player = apps.get_model('players', 'Player')
    Tournament = apps.get_model('tournaments', 'Tournament')
    Attendance = apps.get_model('tournaments', 'Attendance')
    today = timezone.localdate()
    for player in Player.objects.filter(Q(has_arrived=True) | Q(withdrawn=True)):
        last = (Tournament.objects
                .filter(Q(divisions__teams__player1=player) | Q(divisions__teams__player2=player), date__lte=today)
                .order_by('-date', '-pk').first())
        if last is not None:
            Attendance.objects.create(tournament=last, player=player, arrived=player.has_arrived,
                                      withdrawn=player.withdrawn)


def backwards(apps, schema_editor):
    Player = apps.get_model('players', 'Player')
    Attendance = apps.get_model('tournaments', 'Attendance')
    for a in Attendance.objects.order_by('tournament__date', 'tournament__pk'):
        Player.objects.filter(pk=a.player_id).update(has_arrived=a.arrived, withdrawn=a.withdrawn)


class Migration(migrations.Migration):

    dependencies = [
        ('players', '0019_player_display_name'),
        ('tournaments', '0036_attendance'),
    ]

    operations = [migrations.RunPython(forwards, backwards)]
