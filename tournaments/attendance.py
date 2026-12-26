"""Who has arrived at a tournament and who has withdrawn from it.

It belongs to each tournament: a player who withdrew from one starts the next one clean.
"""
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


def annotate(tournament, players):
    """Add ``has_arrived`` and ``withdrawn`` (in this tournament) to every player. Returns the list."""
    arrived, withdrawn = states(tournament)
    for p in players:
        p.has_arrived = p.pk in arrived
        p.withdrawn = p.pk in withdrawn
    return players


def update(tournament, player, **values):
    """Store ``arrived`` and/or ``withdrawn`` of a player in the tournament."""
    return Attendance.objects.update_or_create(tournament=tournament, player=player, defaults=values)[0]


def check_in(tournament, players):
    for p in players:
        update(tournament, p, arrived=True)


def match_players(match):
    return [p for t in (match.team1, match.team2) if t for p in t.players]
