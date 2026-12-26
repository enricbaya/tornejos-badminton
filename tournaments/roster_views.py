"""Enter in a tournament the players of an Excel file (the list prepared by the sports council).

Upload → review → confirm. Nothing is saved until the last step, and known players are reused.
"""
from collections import defaultdict

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.translation import gettext as _

from players.forms import school_options
from players.groups import group_order, match_group, split_group
from players.identity import DOUBT, SAME, PlayerIndex, name_key
from players.models import DivisionCategory, Player, Team
from players.roster import Person, RosterError, read_people, save_person
from players.views import player_places_left

from .models import Division, Tournament

SESSION_KEY = 'roster'


@login_required
def roster_upload(request, pk):
    tournament = get_object_or_404(Tournament, pk=pk, owner=request.user)
    request.session.pop(SESSION_KEY, None)  # names of minors: not kept longer than needed
    if request.method == 'POST':
        uploaded = request.FILES.get('excel_file')
        try:
            if not uploaded:
                raise RosterError(_("No file selected."))
            people, errors = read_people(uploaded)
            if not people:
                raise RosterError(' '.join([_("There are no players in the file.")] + errors[:5]))
        except RosterError as e:
            messages.error(request, str(e))
        else:
            request.session[SESSION_KEY] = {'tournament': tournament.pk, 'errors': errors,
                                            'people': [p.as_dict() for p in people]}
            return redirect('roster_review', pk=pk)
    return render(request, 'tournaments/roster_upload.html', {'tournament': tournament})


def _singles(tournament):
    return list(tournament.divisions.filter(discipline='single').order_by('schedule_priority', 'name'))


def _entered(tournament):
    """{player pk: [singles categories they are in]}"""
    result = defaultdict(list)
    for d in _singles(tournament):
        for player_pk in d.teams.values_list('player1_id', flat=True):
            result[player_pk].append(d)
    return result


def _best_division(divisions, group, gender):
    """The category of the tournament that corresponds to an age group and gender, or None."""
    base = name_key(split_group(group)[0])
    options = []
    for d in divisions:
        d_base, d_gender = split_group(d.name)
        if base and name_key(d_base) == base and d_gender in ('', gender):
            options.append((bool(d_gender), d))
    return max(options, key=lambda x: x[0])[1] if options else None


def _analyse(tournament, people):
    """(rows, groups): who each person is and which category each age group and gender goes to."""
    owner = tournament.owner
    valid = list(DivisionCategory.objects.filter(owner=owner).values_list('name', flat=True))
    schools = {s.lower(): s for s in school_options(owner)}
    index, entered, divisions = PlayerIndex(owner), _entered(tournament), _singles(tournament)
    rows, groups, seen = [], {}, set()
    for i, data in enumerate(people):
        person = Person(**data)
        written = person.division
        person.division = match_group(written, person.gender, valid) or written
        person.school = schools.setdefault(person.school.lower(), person.school) if person.school else ''
        result, candidates = index.match(person)
        identity = (name_key(person.name), person.gender, person.birth_year)
        row = {'n': i, 'person': person, 'result': result, 'candidates': candidates,
               'player': candidates[0] if result == SAME else None, 'repeated': identity in seen}
        seen.add(identity)
        if row['player']:
            row['entered'] = entered.get(row['player'].pk, [])
        rows.append(row)
        if row['repeated']:
            continue
        key = (person.division, person.gender)
        if key not in groups:
            groups[key] = {
                'name': person.division, 'gender': person.gender, 'rows': [],
                'unknown': bool(person.division) and person.division not in valid,
                'base': split_group(person.division)[0], 'division': _best_division(divisions, *key)}
        row['group'] = key
        groups[key]['rows'].append(row)
    order = group_order(owner)
    groups = sorted(groups.values(), key=lambda g: (order(g['base']), g['gender']))
    for i, g in enumerate(groups):
        g['n'] = i
    return rows, groups


@login_required
def roster_review(request, pk):
    tournament = get_object_or_404(Tournament, pk=pk, owner=request.user)
    stored = request.session.get(SESSION_KEY)
    if not stored or stored['tournament'] != tournament.pk:
        messages.warning(request, _("Upload the Excel file again."))
        return redirect('roster_upload', pk=pk)
    rows, groups = _analyse(tournament, stored['people'])
    new_count = sum(1 for r in rows if not r['player'] and not r['repeated'] and r['result'] != DOUBT)
    doubts = [r for r in rows if r['result'] == DOUBT and not r['repeated']]
    if request.method == 'POST':
        try:
            with transaction.atomic():
                text = _apply(request, tournament, rows, groups)
        except RosterError as e:
            messages.error(request, str(e))
        else:
            request.session.pop(SESSION_KEY, None)
            messages.success(request, text)
            return redirect('tournament_detail', pk=pk)
    divisions = _singles(tournament)
    in_file = {r['player'].pk for r in rows if r['player']}
    entered = _entered(tournament)
    missing = Player.objects.filter(pk__in=set(entered) - in_file).order_by('name') if entered else []
    return render(request, 'tournaments/roster_review.html', {
        'tournament': tournament, 'groups': groups, 'doubts': doubts, 'errors': stored['errors'],
        'known_count': sum(1 for r in rows if r['player'] and not r['repeated']),
        'new_count': new_count, 'repeated': [r for r in rows if r['repeated']],
        'divisions': divisions, 'missing': missing,
    })


def _choose_division(request, tournament, group):
    """The category chosen for a group in the form (created when it is a new one), or None."""
    choice = request.POST.get(f"group_{group['n']}", '')
    if choice in ('new', 'both') and group['name']:
        name = group['base'] if choice == 'both' else group['name']
        found = tournament.divisions.filter(discipline='single', name=name).first()
        # Boys and girls together still get their own medals.
        return found or Division.objects.create(
            tournament=tournament, name=name, discipline='single', tournament_type='group',
            gold_count=1, silver_count=1, bronze_count=1, medals_by_age_group=choice == 'both')
    if choice.isdigit():
        return get_object_or_404(Division, pk=choice, tournament=tournament, discipline='single')
    return None


def _apply(request, tournament, rows, groups):
    owner = request.user
    left = player_places_left(owner)
    created = reused = kept = 0
    entered = _entered(tournament)
    for group in groups:
        if group['unknown']:
            DivisionCategory.objects.get_or_create(owner=owner, name=group['name'])
        division = _choose_division(request, tournament, group)
        for row in group['rows']:
            player = row['player']
            if row['result'] == DOUBT:
                who = request.POST.get(f"who_{row['n']}", '')
                if who.isdigit():
                    player = get_object_or_404(Player, pk=who, owner=owner)
                elif who != 'new':
                    raise RosterError(_("Say who %(name)s is before saving.") % {'name': row['person'].name})
            if player is None:
                created += 1
                if left is not None and created > left:
                    raise RosterError(_("Your club has reached its player limit: nothing has been saved."))
            else:
                reused += 1
            player = save_person(owner, row['person'], player, tournament)
            if division is None:
                continue
            others = [d for d in entered.get(player.pk, []) if d.pk != division.pk]
            if any(d.matches.exists() for d in others):
                kept += 1  # already drawn in another category: moving them would break its matches
                continue
            team = (Team.objects.filter(player1=player, player2__isnull=True).order_by('pk').first()
                    or Team.objects.create(player1=player, name=player.name))
            for d in others:
                d.teams.remove(team)
            division.teams.add(team)
            entered[player.pk] = [division]
    text = _("%(n)s players entered: %(new)s new and %(old)s that were already in the list.") % {
        'n': created + reused, 'new': created, 'old': reused}
    if kept:
        text += ' ' + _("%(n)s stay in the category they were in, because its matches are already drawn.") % {'n': kept}
    return text
