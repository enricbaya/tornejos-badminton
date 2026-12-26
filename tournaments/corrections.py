"""Correcting a result that had already been entered.

The first time a result is saved the bracket only moves forward. When a saved result is
corrected, somebody else may have qualified, so the matches that depend on it are checked:

* still to be played: the right player takes the place;
* being played or finished: nothing is saved until the judge table confirms it, and then
  those matches go back to pending, without result, to be played again;
* players put in the bracket by hand ("Change") are never replaced: they are reported.
"""
import math

from django.contrib import messages
from django.db import transaction
from django.utils.translation import gettext as _

from .final_phase import (
    ABSENT, THIRD_PLACE_LABEL, TOKEN_RE, _resolve, _token_map, fill_final_phase, original_labels,
)
from .models import Match
from .scheduler import _bracket_placeholder_label, tree_label


class NeedsConfirmation(Exception):
    """The correction would delete results: ``matches`` describes them (nothing was saved)."""

    def __init__(self, matches):
        super().__init__()
        self.matches = matches


class Report:
    """What a correction changed after the corrected match."""

    def __init__(self):
        self.updated = []   # numbers of pending matches with a new player
        self.replay = []    # descriptions of matches that must be played again
        self.manual = []    # numbers of matches with a player put by hand
        self.unknown = False  # the final phase could not be checked


def _number(match):
    return match.match_number or match.pk


def _describe(match):
    from .podium import podium_info
    info = podium_info(match)
    return {
        'pk': match.pk, 'number': _number(match), 'stage': info['label'] if info else '',
        'team1': match.team1.name if match.team1 else '', 'team2': match.team2.name if match.team2 else '',
        'score': match.score or '', 'in_progress': match.status == 'in_progress',
    }


def _loser(match):
    if not (match.winner_id and match.team1_id and match.team2_id):
        return None
    return match.team2 if match.winner_id == match.team1_id else match.team1


def _bracket(match):
    """The knockout matches of the same final phase (without the third-place match)."""
    qs = Match.objects.filter(division=match.division, final_section=match.final_section,
                              bracket_slot__isnull=False, is_third_place=False)
    return qs.filter(phase='playoff') if match.division.tournament_type == 'playoff' else qs


def _targets(match):
    """(match of the winner, third-place match of the loser), None for the ones that do not exist."""
    kind = match.division.tournament_type
    if (kind not in ('tree', 'playoff') or (kind == 'playoff' and match.phase != 'playoff')
            or match.bracket_slot is None or match.is_third_place):
        return None, None
    bracket = _bracket(match)
    nxt = bracket.filter(match_round=match.match_round + 1, bracket_slot=math.ceil(match.bracket_slot / 2)).first()
    third = None
    if nxt is not None and not bracket.filter(match_round=match.match_round + 2).exists():
        third = Match.objects.filter(division=match.division, final_section=match.final_section,
                                     is_third_place=True).first()
    return nxt, third


def _pending_label(match):
    """Label of a match with an unknown player."""
    if match.division.tournament_type == 'tree':
        numbers = {(r, s): n for r, s, n in _bracket(match).values_list('match_round', 'bracket_slot', 'match_number')}
        return tree_label(match, numbers)
    if match.bracket_label:
        return match.bracket_label
    if match.is_third_place:
        return THIRD_PLACE_LABEL
    left = max(_bracket(match).values_list('match_round', flat=True)) - match.match_round
    return _bracket_placeholder_label(1, left + 1, 2 ** left, match.bracket_slot)


def _change(match, sides, report):
    """Put other players (or nobody) in a match; a match already played goes back to pending."""
    fields = {'bracket_label', *sides}
    if match.status != 'pending':
        report.replay.append(_describe(match))
        if match.status == 'completed':
            _propagate(match, match.winner, _loser(match), None, None, report)
        match.status, match.winner, match.score, match.walkover = 'pending', None, None, False
        match.started_at = match.called_at = None
        match.entered_by_court = ''
        fields |= {'status', 'winner', 'score', 'walkover', 'started_at', 'called_at', 'entered_by_court'}
    elif any(sides.values()):
        report.updated.append(_number(match))
    for side, team in sides.items():
        setattr(match, side, team)
    match.bracket_label = None if match.team1_id and match.team2_id else _pending_label(match)
    match.save(update_fields=fields)


def _propagate(match, old_winner, old_loser, winner, loser, report):
    """Replace the players that ``match`` had sent to the following matches."""
    side = 'team1' if (match.bracket_slot or 0) % 2 else 'team2'
    for target, old, new in zip(_targets(match), (old_winner, old_loser), (winner, loser)):
        if target is None or old == new:
            continue
        current = getattr(target, side)
        if current == new:
            continue
        if current is None or current == old:
            _change(target, {side: new}, report)
        else:
            report.manual.append(_number(target))


def _known(team):
    return team not in (None, ABSENT)


def _requalify_league(matches, labels, before, after, report):
    """Final round-robin: only the players who no longer qualify are replaced (the order is irrelevant)."""
    tokens = sorted({t for m in matches for t in labels[m.pk].split(' vs ')},
                    key=lambda t: [int(n) for n in t.replace('Nr.', '').replace('Top.', '').replace('gr.', '').split()])
    tokens = [t for t in tokens if _known(before(t)) and _known(after(t))]
    old, new = [before(t) for t in tokens], [after(t) for t in tokens]
    swap = dict(zip([t for t in old if t not in new], [t for t in new if t not in old]))
    placed = {t for m in matches for t in (m.team1, m.team2)}
    for m in matches:
        sides = {s: swap[getattr(m, s)] for s in ('team1', 'team2') if getattr(m, s) in swap}
        if sides:
            _change(m, sides, report)
    if any(t not in placed for t in swap):
        report.manual.append(_number(matches[0]))


def _requalify_match(m, label, before, after, report):
    """First round of a knockout (or a 3rd v 4th match) whose players come from the groups."""
    tokens = [label[:-6].strip()] if label.endswith(' (fri)') else [x.strip() for x in label.split(' vs ')]
    if not all(TOKEN_RE.match(t) for t in tokens):
        return  # a later round
    old, new = [before(t) for t in tokens], [after(t) for t in tokens]
    if old == new:
        return
    if m.score == 'Bye':
        old_team, new_team = next(filter(_known, old), None), next(filter(_known, new), None)
        if old_team == new_team or m.team1 == new_team:
            return
        if m.team1 != old_team:
            report.manual.append(_number(m))
            return
        m.team1 = m.winner = new_team
        m.save(update_fields=['team1', 'winner'])
        _propagate(m, old_team, None, new_team, None, report)
        return
    current = [m.team1, m.team2]
    if _known(old[0]) and _known(old[1]) and current == old[::-1]:
        old, new = old[::-1], new[::-1]
    sides = {}
    for side, cur, o, n in zip(('team1', 'team2'), current, old, new):
        if o == n or cur == n or not _known(n):
            continue
        if cur is None or cur == o:
            sides[side] = n
        else:
            report.manual.append(_number(m))
    result = {sides.get('team1', m.team1), sides.get('team2', m.team2)}
    if sides and not (m.status != 'pending' and result == set(current)):
        _change(m, sides, report)


def _requalify(division, before, after, report):
    """After correcting a group match: the players of the final phase that come from the groups."""
    if before == after:
        return
    labels, unknown = original_labels(division)
    report.unknown = bool(unknown)
    matches = list(division.matches.filter(pk__in=labels).select_related('team1', 'team2', 'winner')
                   .order_by('match_round', 'bracket_slot', 'pk'))
    for code in sorted({m.final_section for m in matches}):
        old, new = (lambda t: _resolve(before, code, t)), (lambda t: _resolve(after, code, t))
        own = [m for m in matches if m.final_section == code]
        league = [m for m in own if m.bracket_slot is None]
        if league:
            _requalify_league(league, labels, old, new, report)
            continue
        first = min(m.match_round for m in own)
        for m in own:
            if m.match_round == first:
                _requalify_match(m, labels[m.pk], old, new, report)


def correct_result(match, store, confirmed=()):
    """Save a corrected result with ``store()`` and bring the following matches up to date.

    Everything is undone and ``NeedsConfirmation`` raised when matches already played would
    lose their result, unless all of them are in ``confirmed`` (their ids).
    """
    report = Report()
    with transaction.atomic():
        division = match.division
        list(division.matches.select_for_update().values_list('pk', flat=True))
        stored = Match.objects.select_related('team1', 'team2', 'winner').get(pk=match.pk)
        old_winner, old_loser = stored.winner, _loser(stored)
        from_group = division.tournament_type == 'playoff' and stored.phase == 'group'
        before = _token_map(division) if from_group else None
        store()
        match.refresh_from_db()
        if from_group:
            _requalify(division, before, _token_map(division), report)
            fill_final_phase(division)
        else:
            _propagate(match, old_winner, old_loser, match.winner, _loser(match), report)
        if {m['pk'] for m in report.replay} - set(confirmed):
            raise NeedsConfirmation(report.replay)
    return report


def confirmed_matches(request):
    """Ids of the matches the judge table accepted to play again (see _correction_warning.html)."""
    return {int(x) for x in request.POST.get('confirm_replay', '').split(',') if x.isdigit()}


def _numbers(items):
    return ', '.join(f'#{n}' for n in sorted(set(items)))


def tell(request, report):
    """Messages for the judge table after a correction."""
    if report.replay:
        messages.warning(request, _("These matches have to be played again: %(matches)s.")
                         % {'matches': _numbers(m['number'] for m in report.replay)})
    changed = set(report.updated) - {m['number'] for m in report.replay}
    if changed:
        messages.warning(request, _("Other players go through now. Matches updated: %(matches)s.")
                         % {'matches': _numbers(changed)})
    if report.manual:
        messages.warning(request, _("Check these matches: they have a player that was put by hand and has not been "
                                    "changed: %(matches)s.") % {'matches': _numbers(report.manual)})
    if report.unknown:
        messages.warning(request, _("The final phase could not be checked: make sure that its players are the right ones."))
