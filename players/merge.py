"""Join two records of the same player without losing any result."""
from django.db import transaction
from django.db.models import Q
from django.utils.translation import gettext as _

from .models import Team


class MergeError(Exception):
    """The two records cannot be the same player."""


def _same_team(team, players):
    """Another team with exactly these players, or None."""
    p1, p2 = players
    qs = Team.objects.exclude(pk=team.pk)
    if p2 is None:
        return qs.filter(player1=p1, player2__isnull=True).order_by('pk').first()
    return (qs.filter(Q(player1=p1, player2=p2) | Q(player1=p2, player2=p1), pair_type=team.pair_type)
            .order_by('pk').first())


def _join_teams(old, new):
    """Everything ``old`` has played, now under ``new``."""
    from tournaments.models import DivisionSeed, Match, MedalOverride
    for division in list(old.divisions.all()):
        def matches(team):
            return division.matches.filter(Q(team1=team) | Q(team2=team))
        if matches(old).exists() and matches(new).exists():
            raise MergeError(_("Both have played in the category \"%(name)s\": they are two different players.")
                             % {'name': division.name})
        division.teams.add(new)
        division.teams.remove(old)
    Match.objects.filter(team1=old).update(team1=new)
    Match.objects.filter(team2=old).update(team2=new)
    Match.objects.filter(winner=old).update(winner=new)
    for seed in DivisionSeed.objects.filter(team=old):
        if DivisionSeed.objects.filter(division=seed.division, team=new).exists():
            seed.delete()
        else:
            seed.team = new
            seed.save(update_fields=['team'])
    MedalOverride.objects.filter(team=old).update(team=new)
    old.delete()


@transaction.atomic
def merge_players(keep, drop):
    """Move the teams, results, medals and check-ins of ``drop`` to ``keep`` and delete ``drop``."""
    from matches.models import Match as OldMatch
    from tournaments.models import Attendance, Registration
    if keep.pk == drop.pk or keep.owner_id != drop.owner_id:
        raise MergeError(_("Choose two different players."))

    # What each one was in every tournament goes first: joining the teams would fill it in again.
    mine = {a.tournament_id: a for a in Attendance.objects.filter(player=keep)}
    for a in Attendance.objects.filter(player=drop):
        own = mine.get(a.tournament_id)
        if own is None:
            a.player = keep
            a.save(update_fields=['player'])
            continue
        own.arrived = own.arrived or a.arrived
        own.withdrawn = own.withdrawn or a.withdrawn
        own.school = own.school or a.school
        own.age_group = own.age_group or a.age_group
        own.save()
        a.delete()

    for team in list(Team.objects.filter(Q(player1=drop) | Q(player2=drop)).select_related('player1', 'player2')):
        players = tuple(keep if p == drop else p for p in (team.player1, team.player2))
        if players[0] == players[1]:
            raise MergeError(_("They are partners in a doubles pair: they are two different players."))
        existing = _same_team(team, players)
        if existing:
            _join_teams(team, existing)
        else:
            team.player1, team.player2 = players
            team.name = (team.name or '').replace(drop.name, keep.name)[:100]
            team.save()

    Registration.objects.filter(player=drop).update(player=keep)
    OldMatch.objects.filter(player1=drop).update(player1=keep)
    OldMatch.objects.filter(player2=drop).update(player2=keep)
    for other in drop.not_same_as.exclude(pk=keep.pk):
        keep.not_same_as.add(other)
    for field in ('display_name', 'birth_year', 'age', 'division', 'school'):
        if not getattr(keep, field):
            setattr(keep, field, getattr(drop, field))
    drop.delete()
    keep.save()
    return keep
