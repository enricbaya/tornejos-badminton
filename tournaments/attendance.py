"""Who enters each tournament: whether they have arrived or withdrawn, and their school and age group then.

It belongs to each tournament: a player who withdrew from one starts the next one clean, and
changing school or age group next year does not change the tournaments already played.
"""
from django.db.models import Q
from django.utils import timezone

from .models import Attendance


def states(tournament):
    """(ids of the players who have arrived, ids of the players who have withdrawn)."""
    arrived, withdrawn = set(), set()
    for pk, a, w in Attendance.objects.filter(tournament=tournament).values_list('player_id', 'arrived', 'withdrawn'):
        if a:
            arrived.add(pk)
        if w:
            withdrawn.add(pk)
    return arrived, withdrawn


def apply_profiles(tournament, players):
    """Show every player with the school and age group they had in this tournament (never saved)."""
    players = [p for p in players if p]
    rows = {pk: (school, group) for pk, school, group in
            Attendance.objects.filter(tournament=tournament).values_list('player_id', 'school', 'age_group')}
    for p in players:
        school, group = rows.get(p.pk, (None, None))
        if school is not None:
            p.school = school
        if group is not None:
            p.division = group
    return players


def annotate(tournament, players):
    """Add ``has_arrived`` and ``withdrawn`` (in this tournament) to every player, and their school and
    age group then. Returns the list."""
    arrived, withdrawn = states(tournament)
    for p in players:
        p.has_arrived = p.pk in arrived
        p.withdrawn = p.pk in withdrawn
    apply_profiles(tournament, players)
    return players


def update(tournament, player, **values):
    """Store ``arrived`` and/or ``withdrawn`` of a player in the tournament."""
    return Attendance.objects.update_or_create(
        tournament=tournament, player=player, defaults=values,
        create_defaults={'school': player.school, 'age_group': player.division, **values})[0]


def check_in(tournament, players):
    for p in players:
        update(tournament, p, arrived=True)


def match_players(match):
    return [p for t in (match.team1, match.team2) if t for p in t.players]


# ---------------------------------------------------------------------------
# School and age group of every tournament
# ---------------------------------------------------------------------------

def record_profiles(tournament, players, overwrite=False, school=None, age_group=None):
    """Note down the school and age group of the players in the tournament (once, unless ``overwrite``)."""
    players = {p.pk: p for p in players if p}
    existing = {a.player_id: a for a in Attendance.objects.filter(tournament=tournament, player__in=players)}
    new = []
    for pk, p in players.items():
        a = existing.get(pk)
        if a is not None and not overwrite and a.school is not None and a.age_group is not None:
            continue
        row = a or Attendance(tournament=tournament, player=p)
        if overwrite or row.school is None:
            row.school = p.school if school is None else school
        if overwrite or row.age_group is None:
            row.age_group = p.division if age_group is None else age_group
        if a is None:
            new.append(row)
        else:
            row.save(update_fields=['school', 'age_group'])
    Attendance.objects.bulk_create(new, ignore_conflicts=True)


def _not_over():
    today = timezone.localdate()
    return Q(tournament__date__gte=today) | Q(tournament__days__date__gte=today)


def sync_player(player, everywhere=False):
    """The player has been edited: today's and future tournaments follow. Those already played stay as
    they were, unless it was a correction (``everywhere``)."""
    rows = Attendance.objects.filter(player=player)
    if not everywhere:
        rows = Attendance.objects.filter(pk__in=rows.filter(_not_over()).values('pk'))
    rows.update(school=player.school, age_group=player.division)


def played_before_today(player):
    """Whether the player has entered any tournament that is already over."""
    return Attendance.objects.filter(player=player).exclude(
        pk__in=Attendance.objects.filter(player=player).filter(_not_over()).values('pk')).exists()


def played_after(player, tournament):
    """Whether the player has entered a tournament later than this one."""
    return Attendance.objects.filter(player=player, tournament__date__gt=tournament.date,
                                     tournament__is_demo=False).exists()
