import logging
import json
from datetime import datetime, timedelta

from django.db import transaction
from django.db.models import F, Max, Q
from django.shortcuts import render, get_object_or_404, redirect
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import HttpResponse, JsonResponse
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST
from .models import Tournament, Division, Match, DivisionSeed, TournamentDay
from .forms import MatchResultForm, DivisionForm, TournamentForm, TournamentDayFormSet, get_participants_form, WalkoverForm
from .standings import compute_standings, compute_group_standings
from players.models import Team
from .scheduler import generate_schedule, advance_bracket, fill_playoff_bracket_from_group, get_bracket_data, regenerate_playoff_with_groups, tree_label
from .schedule_planner import generate_time_schedule
from .format_suggestion import suggest_formats
from .player_status import (
    get_busy_info, apply_status_to_matches, set_player_rest,
    check_match_startable, player_status as _player_status, team_status as _team_status,
)
from .attendance import check_in, match_players, states
from .signals import invalidate_public_cache
from .corrections import NeedsConfirmation, confirmed_matches, correct_result, tell


# ---------------------------------------------------------------------------
# Seed helpers
# ---------------------------------------------------------------------------

def _build_seed_lookup(tournament):
    """Return {(division_pk, team_pk): seed_number} for every seed in the tournament."""
    return {
        (s.division_id, s.team_id): s.seed_number
        for s in DivisionSeed.objects.filter(division__tournament=tournament)
    }


def _apply_seed_labels(matches, seed_lookup):
    """Annotate match objects with .t1_seed / .t2_seed display strings, e.g. ' (1)'."""
    for match in matches:
        s1 = seed_lookup.get((match.division_id, match.team1_id))
        s2 = seed_lookup.get((match.division_id, match.team2_id))
        match.t1_seed = f' ({s1})' if s1 else ''
        match.t2_seed = f' ({s2})' if s2 else ''


def _seeds_dict_for_division(division, seed_lookup):
    """Return {team_pk: ' (N)'} for use in standings / player-list templates."""
    return {
        team_pk: f' ({seed_num})'
        for (div_pk, team_pk), seed_num in seed_lookup.items()
        if div_pk == division.pk
    }


@login_required
def tournament_list(request):
    """Render all tournaments owned by the current user.

    Args:
        request: Django HTTP request.

    Returns:
        HttpResponse: Rendered tournament list page.
    """
    tournaments = Tournament.objects.filter(owner=request.user).prefetch_related('divisions').order_by('-date')
    return render(request, 'tournaments/tournament_list.html', {'tournaments': tournaments, 'has_demo': any(t.is_demo for t in tournaments)})


@login_required
def tournament_create(request):
    """Create a tournament for the current user.

    Args:
        request: Django HTTP request.

    Returns:
        HttpResponse: Tournament form page or redirect response.
    """
    if request.method == 'POST':
        form = TournamentForm(request.POST, request.FILES)
        day_formset = TournamentDayFormSet(request.POST, instance=Tournament(), prefix='days')
        if form.is_valid() and day_formset.is_valid():
            with transaction.atomic():
                tournament = form.save(commit=False)
                tournament.owner = request.user
                tournament.save()
                day_formset.instance = tournament
                day_formset.save()
                tournament.sync_date()
                tournament.save(update_fields=['date'])
            messages.success(request, _("Tournament \"%(name)s\" has been created.") % {'name': tournament.name})
            return redirect('tournament_detail', pk=tournament.pk)
    else:
        form = TournamentForm()
        day_formset = TournamentDayFormSet(instance=Tournament(), prefix='days')
    return render(request, 'tournaments/tournament_form.html', {'form': form, 'day_formset': day_formset})


@login_required
def tournament_edit(request, pk):
    """Edit an existing tournament.

    Args:
        request: Django HTTP request.
        pk: Primary key of the tournament.

    Returns:
        HttpResponse: Tournament form page or redirect response.
    """
    tournament = get_object_or_404(Tournament, pk=pk, owner=request.user)
    if request.method == 'POST':
        form = TournamentForm(request.POST, request.FILES, instance=tournament)
        day_formset = TournamentDayFormSet(request.POST, instance=tournament, prefix='days')
        if form.is_valid() and day_formset.is_valid():
            with transaction.atomic():
                form.save()
                day_formset.save()
                tournament.refresh_from_db()
                tournament.sync_date()
                tournament.save(update_fields=['date'])
            messages.success(request, _("Tournament \"%(name)s\" has been updated.") % {'name': tournament.name})
            return redirect('tournament_detail', pk=tournament.pk)
    else:
        form = TournamentForm(instance=tournament)
        day_formset = TournamentDayFormSet(instance=tournament, prefix='days')
    return render(request, 'tournaments/tournament_form.html', {'form': form, 'tournament': tournament, 'day_formset': day_formset})


def _confirm_ok(request, english, *others):
    """True when the typed confirmation matches the phrase in the active language,
    in English, or any legacy phrase (case and extra spaces ignored)."""
    typed = ' '.join(request.POST.get('confirm', '').split()).upper()
    accepted = {english, _(english), *others}
    return typed in {' '.join(a.split()).upper() for a in accepted}


@login_required
def tournament_delete(request, pk):
    """Delete a tournament after confirmation phrase validation.

    Args:
        request: Django HTTP request.
        pk: Primary key of the tournament.

    Returns:
        HttpResponse: Confirmation page or redirect response.
    """
    tournament = get_object_or_404(Tournament, pk=pk, owner=request.user)
    if request.method == 'POST':
        if not _confirm_ok(request, 'DELETE TOURNAMENT', 'SLET TURNERING'):
            messages.error(request, _("You must type %(word)s to confirm.") % {'word': _("DELETE TOURNAMENT")})
            return render(request, 'tournaments/tournament_confirm_delete.html',
                          {'tournament': tournament, 'confirm_word': _("DELETE TOURNAMENT")})
        name = tournament.name
        tournament.delete()
        messages.success(request, _("Tournament \"%(name)s\" has been deleted.") % {'name': name})
        return redirect('tournament_list')
    return render(request, 'tournaments/tournament_confirm_delete.html',
                  {'tournament': tournament, 'confirm_word': _("DELETE TOURNAMENT")})


@login_required
def tournament_export(request, pk):
    """Download a full JSON backup of a tournament."""
    tournament = get_object_or_404(Tournament, pk=pk, owner=request.user)
    data = tournament_export_data(tournament)
    filename = f"turnering_{tournament.pk}_{tournament.date}.json"
    response = HttpResponse(
        json.dumps(data, ensure_ascii=False, indent=2),
        content_type="application/json; charset=utf-8",
    )
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    return response


def tournament_export_data(tournament):
    """Everything needed to rebuild the tournament elsewhere, as a JSON-ready dict."""
    from players.models import Player, Team as PlayerTeam

    division_qs = list(tournament.divisions.prefetch_related('teams__player1', 'teams__player2', 'seeds'))

    player_ids = set()
    team_ids = set()
    for division in division_qs:
        for team in division.teams.all():
            team_ids.add(team.pk)
            player_ids.add(team.player1_id)
            if team.player2_id:
                player_ids.add(team.player2_id)

    players = {p.pk: p for p in Player.objects.filter(pk__in=player_ids)}
    teams = {t.pk: t for t in PlayerTeam.objects.filter(pk__in=team_ids).select_related('player1', 'player2')}

    matches = list(
        Match.objects
        .filter(division__tournament=tournament)
        .select_related('division', 'team1', 'team2', 'winner')
        .order_by('match_number')
    )
    seeds = list(DivisionSeed.objects.filter(division__tournament=tournament))

    data = {
        "version": 1,
        "exported_at": datetime.utcnow().isoformat() + "Z",
        "tournament": {
            "name": tournament.name,
            "date": str(tournament.date),
            "division_model": tournament.division_model,
            "scoring_model": tournament.scoring_model,
            "single_match_duration": tournament.single_match_duration,
            "double_match_duration": tournament.double_match_duration,
            "player_break_time": tournament.player_break_time,
            "schedule_locked": tournament.schedule_locked,
            "days": [
                {
                    "day_number": d.day_number,
                    "date": str(d.date),
                    "start_time": str(d.start_time),
                    "end_time": str(d.end_time) if d.end_time else None,
                    "court_count": d.court_count,
                    "buffer_minutes": d.buffer_minutes,
                }
                for d in tournament.days.order_by('day_number')
            ],
        },
        "players": [
            {
                "_id": p.pk,
                "name": p.name,
                "display_name": p.display_name,
                "age": p.age,
                "birth_year": p.birth_year,
                "division": p.division,
                "gender": p.gender,
                "school": p.school,
            }
            for p in players.values()
        ],
        "teams": [
            {
                "_id": t.pk,
                "player1_id": t.player1_id,
                "player2_id": t.player2_id,
                "pair_type": t.pair_type,
                "division": t.division,
                "name": t.name,
            }
            for t in teams.values()
        ],
        "divisions": [
            {
                "_id": d.pk,
                "name": d.name,
                "discipline": d.discipline,
                "tournament_type": d.tournament_type,
                "group_count": d.group_count,
                "advance_count": d.advance_count,
                "schedule_priority": d.schedule_priority,
                "gold_count": d.gold_count,
                "silver_count": d.silver_count,
                "bronze_count": d.bronze_count,
                "medals_by_age_group": d.medals_by_age_group,
                "final_format": d.final_format,
                "qualify_mode": d.qualify_mode,
                "final_qualifiers": d.final_qualifiers,
                "third_place_match": d.third_place_match,
                "final_split": d.final_split,
                "section_qualifiers": d.section_qualifiers,
                "target_min_matches": d.target_min_matches,
                "target_max_matches": d.target_max_matches,
                "team_ids": list(d.teams.values_list('pk', flat=True)),
                "medal_overrides": [
                    {"medal": o.medal, "team_id": o.team_id, "order": o.order, "subgroup": o.subgroup}
                    for o in d.medal_overrides.all()
                ],
            }
            for d in division_qs
        ],
        "matches": [
            {
                "division_id": m.division_id,
                "team1_id": m.team1_id,
                "team2_id": m.team2_id,
                "winner_id": m.winner_id,
                "score": m.score,
                "match_round": m.match_round,
                "match_number": m.match_number,
                "bracket_slot": m.bracket_slot,
                "bracket_label": m.bracket_label,
                "status": m.status,
                "walkover": m.walkover,
                "scheduled_time": m.scheduled_time.isoformat() if m.scheduled_time else None,
                "court": m.court,
                "group_number": m.group_number,
                "phase": m.phase,
                "started_at": m.started_at.isoformat() if m.started_at else None,
                "finished_at": m.finished_at.isoformat() if m.finished_at else None,
                "entered_by_court": m.entered_by_court,
                "final_section": m.final_section,
                "is_third_place": m.is_third_place,
            }
            for m in matches
        ],
        "seeds": [
            {
                "division_id": s.division_id,
                "team_id": s.team_id,
                "seed_number": s.seed_number,
            }
            for s in seeds
        ],
        "attendances": [
            {"player_id": a.player_id, "arrived": a.arrived, "withdrawn": a.withdrawn,
             "school": a.school, "age_group": a.age_group}
            for a in tournament.attendances.filter(player__in=player_ids)
        ],
    }
    return data


@login_required
def tournament_import(request):
    """Upload a JSON backup and recreate the tournament under the current user."""
    from django.db import transaction

    # Hard cap on uploaded JSON payload (defence-in-depth alongside nginx's
    # client_max_body_size). Prevents a malicious or accidental huge file
    # from being decoded into memory.
    MAX_IMPORT_BYTES = 5 * 1024 * 1024  # 5 MB

    if request.method != 'POST':
        return render(request, 'tournaments/tournament_import.html')

    upload = request.FILES.get('backup_file')
    if not upload:
        messages.error(request, _("No file selected."))
        return render(request, 'tournaments/tournament_import.html')

    if upload.size > MAX_IMPORT_BYTES:
        messages.error(
            request,
            _("The backup file is too large (max %(mb)d MB).")
            % {'mb': MAX_IMPORT_BYTES // (1024 * 1024)},
        )
        return render(request, 'tournaments/tournament_import.html')

    try:
        raw = upload.read().decode('utf-8-sig')  # handles BOM if present
        data = json.loads(raw)
    except Exception:
        messages.error(request, _("The file could not be read as JSON."))
        return render(request, 'tournaments/tournament_import.html')

    if not isinstance(data, dict) or data.get('version') != 1:
        messages.error(request, _("Unknown backup format (version missing or incorrect)."))
        return render(request, 'tournaments/tournament_import.html')

    if not isinstance(data.get('tournament'), dict):
        messages.error(request, _("Unknown backup format (version missing or incorrect)."))
        return render(request, 'tournaments/tournament_import.html')

    # Wrap the entire import in a single transaction so a malformed entry
    # halfway through doesn't leave orphan rows in the database.
    try:
        with transaction.atomic():
            return _do_tournament_import(request, data)
    except Exception as exc:
        messages.error(
            request,
            _("Import failed and was rolled back: %(err)s") % {'err': str(exc)[:200]},
        )
        return render(request, 'tournaments/tournament_import.html')


def _do_tournament_import(request, data):
    """Inner import logic — must run inside an atomic transaction."""
    from players.models import Player, Team as PlayerTeam
    from django.utils.dateparse import parse_datetime, parse_time, parse_date

    td = data['tournament']
    tournament = Tournament.objects.create(
        owner=request.user,
        name=td['name'] + _(" (restored)"),
        date=parse_date(td['date']),
        division_model=td['division_model'],
        scoring_model=td['scoring_model'],
        single_match_duration=td['single_match_duration'],
        double_match_duration=td['double_match_duration'],
        player_break_time=td['player_break_time'],
        schedule_locked=td.get('schedule_locked', False),
    )

    # Opret TournamentDay fra eksporteret days-liste eller legacy court_count/start_time
    from .models import TournamentDay
    from django.utils.dateparse import parse_time as _parse_time, parse_date as _parse_date
    if td.get('days'):
        for day_data in td['days']:
            TournamentDay.objects.create(
                tournament=tournament,
                day_number=day_data['day_number'],
                date=_parse_date(day_data['date']),
                start_time=_parse_time(day_data['start_time']),
                end_time=_parse_time(day_data['end_time']) if day_data.get('end_time') else None,
                court_count=day_data.get('court_count', 4),
                buffer_minutes=day_data.get('buffer_minutes', 30),
            )
    elif td.get('start_time') and td.get('court_count'):
        # Legacy JSON: opret én dag fra de gamle felter
        import datetime as _dt
        TournamentDay.objects.create(
            tournament=tournament,
            day_number=1,
            date=_dt.date.fromisoformat(td['date']),
            start_time=_parse_time(td['start_time']),
            court_count=td['court_count'],
        )

    # Players: reuse those of this owner, even if they have changed age group since then
    from players.identity import SAME, PlayerIndex
    player_map = {}  # old_id → Player instance
    index = PlayerIndex(request.user)
    known = list(index.items)
    for pd in data.get('players', []):
        fields = {'age': pd.get('age'), 'birth_year': pd.get('birth_year'), 'division': pd.get('division') or '',
                  'school': pd.get('school') or '', 'display_name': pd.get('display_name') or ''}
        player = Player(owner=request.user, name=pd['name'], gender=pd['gender'], **fields)
        index.items = known  # two players of the same backup are never the same one
        result, candidates = index.match(player)
        if result == SAME and candidates[0] not in player_map.values():
            player = candidates[0]
            missing = [f for f, value in fields.items() if value and not getattr(player, f)]
            for f in missing:
                setattr(player, f, fields[f])
            if missing:
                player.save(update_fields=missing)
        else:
            player.save()
        player_map[pd['_id']] = player

    # Teams: dedup by (player1, player2)
    team_map = {}  # old_id → Team instance
    for ti in data.get('teams', []):
        p1 = player_map.get(ti['player1_id'])
        p2 = player_map.get(ti['player2_id']) if ti.get('player2_id') else None
        if not p1:
            continue
        if p2:
            team, _created = PlayerTeam.objects.get_or_create(
                player1=p1, player2=p2,
                defaults={
                    'pair_type': ti.get('pair_type'),
                    'division': ti.get('division'),
                    'name': ti.get('name'),
                },
            )
        else:
            team, _created = PlayerTeam.objects.get_or_create(
                player1=p1, player2=None,
                defaults={'name': p1.name},
            )
        team_map[ti['_id']] = team

    # Divisions
    division_map = {}  # old_id → Division instance
    for dd in data.get('divisions', []):
        division = Division.objects.create(
            tournament=tournament,
            name=dd['name'],
            discipline=dd['discipline'],
            tournament_type=dd['tournament_type'],
            group_count=dd.get('group_count', 2),
            advance_count=dd.get('advance_count', 2),
            schedule_priority=dd.get('schedule_priority', 5),
            gold_count=dd.get('gold_count', 1),
            silver_count=dd.get('silver_count', 1),
            bronze_count=dd.get('bronze_count', 0),
            medals_by_age_group=dd.get('medals_by_age_group', False),
            final_format=dd.get('final_format', 'knockout'),
            qualify_mode=dd.get('qualify_mode', 'per_group'),
            final_qualifiers=dd.get('final_qualifiers', 4),
            third_place_match=dd.get('third_place_match', False),
            final_split=dd.get('final_split', ''),
            section_qualifiers=dd.get('section_qualifiers') or {},
            target_min_matches=dd.get('target_min_matches', 3),
            target_max_matches=dd.get('target_max_matches', 5),
        )
        teams_for_div = [team_map[tid] for tid in dd.get('team_ids', []) if tid in team_map]
        division.teams.set(teams_for_div)
        division_map[dd['_id']] = division
        from .models import MedalOverride
        for od in dd.get('medal_overrides', []):
            if od.get('team_id') in team_map:
                MedalOverride.objects.get_or_create(
                    division=division, subgroup=od.get('subgroup', ''), medal=od['medal'], order=od.get('order', 1),
                    defaults={'team': team_map[od['team_id']]})

    # Matches
    for md in data.get('matches', []):
        div = division_map.get(md['division_id'])
        if not div:
            continue
        scheduled_time = parse_datetime(md['scheduled_time']) if md.get('scheduled_time') else None
        Match.objects.create(
            division=div,
            team1=team_map.get(md['team1_id']) if md.get('team1_id') else None,
            team2=team_map.get(md['team2_id']) if md.get('team2_id') else None,
            winner=team_map.get(md['winner_id']) if md.get('winner_id') else None,
            score=md.get('score'),
            match_round=md.get('match_round', 1),
            match_number=md.get('match_number'),
            bracket_slot=md.get('bracket_slot'),
            bracket_label=md.get('bracket_label'),
            status=md.get('status', 'pending'),
            walkover=md.get('walkover', False),
            scheduled_time=scheduled_time,
            court=md.get('court'),
            group_number=md.get('group_number'),
            phase=md.get('phase', 'group'),
            started_at=parse_datetime(md['started_at']) if md.get('started_at') else None,
            finished_at=parse_datetime(md['finished_at']) if md.get('finished_at') else None,
            entered_by_court=md.get('entered_by_court', '') or '',
            final_section=md.get('final_section', '') or '',
            is_third_place=md.get('is_third_place', False),
        )

    # Check-in and withdrawals
    from .attendance import record_profiles, update as update_attendance
    for ad in data.get('attendances', []):
        if ad.get('player_id') in player_map:
            update_attendance(tournament, player_map[ad['player_id']],
                              arrived=bool(ad.get('arrived')), withdrawn=bool(ad.get('withdrawn')))
            if ad.get('school') is not None or ad.get('age_group') is not None:
                record_profiles(tournament, [player_map[ad['player_id']]], overwrite=True,
                                school=ad.get('school'), age_group=ad.get('age_group'))

    # Seeds
    for sd in data.get('seeds', []):
        div = division_map.get(sd['division_id'])
        team = team_map.get(sd['team_id'])
        if div and team:
            DivisionSeed.objects.get_or_create(
                division=div, team=team,
                defaults={'seed_number': sd['seed_number']},
            )

    messages.success(request, _("Tournament \"%(name)s\" restored with %(divs)s divisions and %(matches)s matches.") % {'name': tournament.name, 'divs': len(division_map), 'matches': len(data.get('matches', []))})
    return redirect('tournament_detail', pk=tournament.pk)


@login_required
def tournament_detail(request, pk):
    """Render the main tournament management page.

    Args:
        request: Django HTTP request.
        pk: Primary key of the tournament.

    Returns:
        HttpResponse: Rendered tournament detail page.
    """
    tournament = get_object_or_404(Tournament, pk=pk, owner=request.user)
    divisions = tournament.divisions.prefetch_related('teams', 'matches__team1', 'matches__team2', 'matches__winner', 'seeds')

    seed_lookup = _build_seed_lookup(tournament)

    def _seed_list(d):
        seeds_lkp = {team_pk: num for (div_pk, team_pk), num in seed_lookup.items() if div_pk == d.pk}
        return [(team, seeds_lkp.get(team.pk, '')) for team in d.teams.all().order_by('name')]

    def _group_teams(d):
        """Return {group_number: [team, ...]} from existing group-stage matches."""
        if not d.has_groups:
            return {}
        result = {}
        seen = {}  # group_num -> set of team pks already added
        for m in d.matches.filter(phase='group').select_related('team1', 'team2').order_by('group_number', 'match_round'):
            for team in (m.team1, m.team2):
                if team is None:
                    continue
                g = m.group_number or 1
                if g not in result:
                    result[g] = []
                    seen[g] = set()
                if team.pk not in seen[g]:
                    result[g].append(team)
                    seen[g].add(team.pk)
        return result

    def _player_items(d):
        """List of {player, checked} for single-discipline divisions."""
        if d.discipline != 'single':
            return []
        from players.models import Player as _P
        qs = _P.objects.order_by('name')
        if request.user:
            qs = qs.filter(owner=request.user)
        checked_pks = set(
            d.teams.filter(player2__isnull=True).values_list('player1_id', flat=True)
        )
        return [{'player': p, 'checked': p.pk in checked_pks} for p in qs]

    def _format_options(d):
        """Format suggestions for divisions where no match has been played yet."""
        if _division_has_results(d):
            return []
        from .format_suggestion import suggest_flexible
        minutes = tournament.single_match_duration if d.discipline == 'single' else tournament.double_match_duration
        options = suggest_flexible(d.teams.count(), match_minutes=minutes,
                                   target=(d.target_min_matches, d.target_max_matches))
        current = _division_format_key(d)
        for opt in options:
            opt['is_current'] = _division_format_key(opt['config'], opt['tournament_type']) == current
            opt['court_minutes'] = opt.get('court_minutes', opt['matches'] * minutes)
        return options

    division_data = [
        {
            'division': d,
            'standings': compute_standings(d) if d.tournament_type == 'group' else [],
            'group_standings': compute_group_standings(d) if d.has_groups else [],
            'participants_form': get_participants_form(d, owner=request.user),
            'player_items': _player_items(d),
            'match_count': d.matches.count(),
            'pending_count': d.matches.filter(status='pending').count(),
            'completed_count': d.matches.filter(status='completed').count(),
            'bracket_data': get_bracket_data(d) if d.tournament_type in ('tree', 'playoff') else None,
            'seed_list': _seed_list(d),
            'seeds_dict': _seeds_dict_for_division(d, seed_lookup),
            'group_teams': _group_teams(d),
            'format_options': _format_options(d),
            'format_sections': _format_sections(d),
            'current_format': _current_format_summary(d),
        }
        for d in divisions
    ]

    # Annotate prefetched match objects with seed display strings
    for dd in division_data:
        _apply_seed_labels(dd['division'].matches.all(), seed_lookup)

    # Annotate match objects with player status
    playing_pks, resting = get_busy_info()
    for dd in division_data:
        apply_status_to_matches(dd['division'].matches.all(), playing_pks, resting)
        # Also annotate standings rows with team status
        for row in dd['standings']:
            s, ru = _team_status(row['team'], playing_pks, resting)
            row['status'] = s
            row['rest_until'] = ru
        for _gnum, g_rows in dd['group_standings']:
            for row in g_rows:
                s, ru = _team_status(row['team'], playing_pks, resting)
                row['status'] = s
                row['rest_until'] = ru

    division_form = DivisionForm()
    from players.models import DivisionCategory
    player_division_choices = [
        (c, c) for c in
        DivisionCategory.objects.filter(owner=request.user).values_list('name', flat=True)
    ]

    total_matches    = sum(dd['match_count']     for dd in division_data)
    completed_matches = sum(dd['completed_count'] for dd in division_data)
    pending_matches  = sum(dd['pending_count']    for dd in division_data)

    return render(request, 'tournaments/tournament_detail.html', {
        'pending_registrations': tournament.registrations.filter(status='pending').count(),
        'tournament': tournament,
        'division_data': division_data,
        'division_form': division_form,
        'player_division_choices': player_division_choices,
        'total_matches': total_matches,
        'completed_matches': completed_matches,
        'pending_matches': pending_matches,
    })


@login_required
def division_create(request, tournament_pk):
    """Create a new division inside a tournament.

    Args:
        request: Django HTTP request.
        tournament_pk: Primary key of the parent tournament.

    Returns:
        HttpResponseRedirect: Redirect to tournament detail.
    """
    tournament = get_object_or_404(Tournament, pk=tournament_pk, owner=request.user)
    if request.method == 'POST':
        form = DivisionForm(request.POST)
        if form.is_valid():
            division = form.save(commit=False)
            division.tournament = tournament
            division.save()
            messages.success(request, _("Division \"%(name)s\" has been created.") % {'name': division.name})
    return redirect('tournament_detail', pk=tournament_pk)


@login_required
def division_update_teams(request, pk):
    """Update participants assigned to a division.

    Args:
        request: Django HTTP request.
        pk: Primary key of the division.

    Returns:
        HttpResponseRedirect: Redirect to tournament detail.
    """
    division = get_object_or_404(Division, pk=pk, tournament__owner=request.user)
    if request.method == 'POST':
        form = get_participants_form(division, request.POST, owner=request.user)
        if form.is_valid():
            if division.discipline == 'single':
                teams = []
                for player in form.cleaned_data['players']:
                    team, _created = Team.objects.get_or_create(
                        player1=player, player2=None,
                        defaults={'name': player.name},
                    )
                    teams.append(team)
                division.teams.set(teams)
                messages.success(request, _("Players in \"%(name)s\" have been updated.") % {'name': division.name})
            else:
                division.teams.set(form.cleaned_data['pairs'])
                messages.success(request, _("Teams in \"%(name)s\" have been updated.") % {'name': division.name})
    return redirect('tournament_detail', pk=division.tournament.pk)


@login_required
def division_update_seeds(request, pk):
    """Replace all manual seeds for a division from posted values.

    Args:
        request: Django HTTP request.
        pk: Primary key of the division.

    Returns:
        HttpResponseRedirect: Redirect to tournament detail.
    """
    division = get_object_or_404(Division, pk=pk, tournament__owner=request.user)
    if request.method == 'POST':
        DivisionSeed.objects.filter(division=division).delete()
        seen = set()
        for team in division.teams.all():
            raw = request.POST.get(f'seed_{team.pk}', '').strip()
            if raw:
                try:
                    seed_num = int(raw)
                    if seed_num > 0 and seed_num not in seen:
                        DivisionSeed.objects.create(division=division, team=team, seed_number=seed_num)
                        seen.add(seed_num)
                except ValueError:
                    pass
        messages.success(request, _("Seeding for \"%(name)s\" has been saved.") % {'name': division.name})
    return redirect('tournament_detail', pk=division.tournament.pk)


@login_required
def division_update_days(request, pk):
    """Update group_day and playoff_day assignments for a division.

    Args:
        request: Django HTTP request.
        pk: Primary key of the division.

    Returns:
        HttpResponseRedirect: Redirect to tournament detail.
    """
    division = get_object_or_404(Division, pk=pk, tournament__owner=request.user)
    if request.method == 'POST':
        valid_day_pks = set(division.tournament.days.values_list('pk', flat=True))
        raw_group = request.POST.get('group_day') or None
        raw_playoff = request.POST.get('playoff_day') or None

        group_day_id = int(raw_group) if raw_group and int(raw_group) in valid_day_pks else None
        playoff_day_id = int(raw_playoff) if raw_playoff and int(raw_playoff) in valid_day_pks else None

        division.group_day_id = group_day_id
        division.playoff_day_id = playoff_day_id
        division.save(update_fields=['group_day', 'playoff_day'])
        messages.success(request, _("Day assignment saved."))
    return redirect('tournament_detail', pk=division.tournament_id)


@login_required
def division_reassign_groups(request, pk):
    """
    Accept a JSON payload with the new group membership and regenerate
    all group-stage (and playoff bracket) matches.
    Only allowed before any result has been recorded.
    """
    import json
    division = get_object_or_404(Division, pk=pk, tournament__owner=request.user)

    if request.method != 'POST':
        return redirect('tournament_detail', pk=division.tournament.pk)

    if not division.has_groups:
        messages.error(request, _("Group reassignment is only possible for divisions with several groups."))
        return redirect('tournament_detail', pk=division.tournament.pk)

    if division.tournament.schedule_locked:
        messages.error(request, _("The schedule is locked and cannot be changed."))
        return redirect('tournament_detail', pk=division.tournament.pk)

    if division.matches.filter(status='completed').exists():
        messages.error(request, _("Cannot reassign groups – results have already been recorded."))
        return redirect('tournament_detail', pk=division.tournament.pk)

    try:
        raw = json.loads(request.POST.get('groups', '{}'))
        # raw = {"1": [pk, pk, ...], "2": [pk, pk, ...], ...}
        groups_by_num = {int(k): [int(x) for x in v] for k, v in raw.items()}
    except (ValueError, TypeError, AttributeError):
        messages.error(request, _("Invalid data."))
        return redirect('tournament_detail', pk=division.tournament.pk)

    # Validate: every division team appears in exactly one group
    division_team_pks = set(division.teams.values_list('pk', flat=True))
    submitted_pks = {pk for pks in groups_by_num.values() for pk in pks}
    if submitted_pks != division_team_pks:
        messages.error(request, _("Groups do not contain exactly the right teams."))
        return redirect('tournament_detail', pk=division.tournament.pk)

    # Build ordered list of Team objects per group
    team_map = {t.pk: t for t in division.teams.all()}
    groups = [
        [team_map[pk] for pk in groups_by_num[gnum]]
        for gnum in sorted(groups_by_num.keys())
    ]

    matches = regenerate_playoff_with_groups(division, groups)

    if matches:
        tournament_matches = Match.objects.filter(division__tournament=division.tournament)
        current_max = tournament_matches.exclude(
            pk__in=[m.pk for m in matches]
        ).aggregate(Max('match_number'))['match_number__max'] or 0
        for i, match in enumerate(matches, start=current_max + 1):
            match.match_number = i
            match.save(update_fields=['match_number'])
        messages.success(request, _("Group assignment in \"%(name)s\" saved and match schedule regenerated.") % {'name': division.name})
    else:
        messages.warning(request, _("No matches generated."))

    return redirect('tournament_detail', pk=division.tournament.pk)


@login_required
def division_delete(request, pk):
    """Delete a division after confirmation.

    Args:
        request: Django HTTP request.
        pk: Primary key of the division.

    Returns:
        HttpResponse: Confirmation page or redirect response.
    """
    division = get_object_or_404(Division, pk=pk, tournament__owner=request.user)
    tournament_pk = division.tournament.pk
    if request.method == 'POST':
        name = division.name
        division.delete()
        messages.success(request, _("Division \"%(name)s\" has been deleted.") % {'name': name})
        return redirect('tournament_detail', pk=tournament_pk)
    return render(request, 'players/player_confirm_delete.html', {
        'object': division.name,
        'type': _('division'),
    })


@login_required
def division_set_priority(request, pk):
    """POST: update schedule_priority for a division."""
    division = get_object_or_404(Division, pk=pk, tournament__owner=request.user)
    if request.method == 'POST':
        try:
            priority = max(1, min(10, int(request.POST.get('schedule_priority', 5))))
            division.schedule_priority = priority
            division.save(update_fields=['schedule_priority'])
        except (ValueError, TypeError):
            pass
    return redirect('tournament_detail', pk=division.tournament.pk)


def _format_sections(division):
    """Possible separate final phases of a division: {'gender': [(code, label, n)], 'age_group': [...]}."""
    from .final_phase import division_sections
    old = division.final_split
    out = {}
    try:
        for split in ('gender', 'age_group'):
            division.final_split = split
            out[split] = [(c, lbl, len(m)) for c, lbl, m in division_sections(division)]
    finally:
        division.final_split = old
    return out


def _current_format_summary(division):
    from .format_suggestion import evaluate_format
    n = division.teams.count()
    if n < 2:
        return None
    t = division.tournament
    minutes = t.single_match_duration if division.discipline == 'single' else t.double_match_duration
    cfg = {
        'group_count': 1 if division.tournament_type == 'group' else division.group_count,
        'final_format': division.final_format if division.tournament_type == 'playoff' else 'none',
        'qualify_mode': division.qualify_mode, 'advance_count': division.advance_count,
        'final_qualifiers': division.final_qualifiers, 'third_place_match': division.third_place_match,
        'final_split': division.final_split, 'section_qualifiers': division.section_qualifiers,
    }
    if division.tournament_type == 'tree':
        return None
    return evaluate_format(cfg, n, _section_counts(division, division.final_split), minutes,
                           (division.target_min_matches, division.target_max_matches))


def _division_has_results(division):
    """True once a real match of the division has been played (byes do not count)."""
    return division.matches.filter(status__in=['completed', 'in_progress']).exclude(score='Bye').exists()


def _division_format_key(d, ttype=None):
    """Comparable summary of a division's (or a config dict's) competition format."""
    get = (lambda k, default=None: d.get(k, default)) if isinstance(d, dict) else (lambda k, default=None: getattr(d, k, default))
    ttype = ttype or get('tournament_type')
    if ttype == 'group':
        return ('group',)
    if ttype == 'groups':
        return ('groups', get('group_count'))
    ff = get('final_format') or 'knockout'
    total = get('qualify_mode') == 'total' or bool(get('final_split'))
    return ('playoff', get('group_count'), ff, get('final_split') or '', bool(get('third_place_match')),
            get('final_qualifiers') if total else ('pg', get('advance_count')))


def _format_config_from_request(data, division):
    """Free format configuration from a POST/GET (configurator or suggested option)."""
    from .final_phase import division_sections
    cfg = {
        'group_count': data.get('group_count') or 1,
        'final_format': data.get('final_format') or 'none',
        'qualify_mode': data.get('qualify_mode') or 'per_group',
        'advance_count': data.get('advance_count') or 1,
        'final_qualifiers': data.get('final_qualifiers') or 4,
        'third_place_match': data.get('third_place_match') in ('1', 'on', 'true', 'True'),
        'final_split': data.get('final_split') or '',
    }
    # Legacy suggested options post only tournament_type
    ttype = data.get('tournament_type')
    if ttype and 'final_format' not in data:
        cfg['final_format'] = {'playoff': 'knockout'}.get(ttype, 'none')
        if ttype == 'group':
            cfg['group_count'] = 1
    sq = {}
    if cfg['final_split']:
        old_split = division.final_split
        division.final_split = cfg['final_split']
        for code, _label, _members in division_sections(division):
            val = data.get(f'sq_{code}')
            if val not in (None, ''):
                try:
                    sq[code] = max(0, min(32, int(val)))
                except ValueError:
                    pass
        division.final_split = old_split
    cfg['section_qualifiers'] = sq
    return cfg


def _target_from_request(data, division):
    """Wished matches per player (min, max) from the configurator, falling back to the division."""
    try:
        lo = max(1, min(20, int(data.get('target_min') or division.target_min_matches)))
        hi = max(1, min(20, int(data.get('target_max') or division.target_max_matches)))
    except (TypeError, ValueError):
        lo, hi = division.target_min_matches, division.target_max_matches
    return (min(lo, hi), max(lo, hi))


def _section_counts(division, split):
    from .final_phase import division_sections
    old = division.final_split
    division.final_split = split
    try:
        return {code: len(members) for code, _l, members in division_sections(division)} if split else None
    finally:
        division.final_split = old


@login_required
def division_format_preview(request, pk):
    """JSON: totals and matches per player for a format being configured."""
    from .format_suggestion import evaluate_format
    division = get_object_or_404(Division, pk=pk, tournament__owner=request.user)
    cfg = _format_config_from_request(request.GET, division)
    t = division.tournament
    minutes = t.single_match_duration if division.discipline == 'single' else t.double_match_duration
    lo, hi = _target_from_request(request.GET, division)
    res = evaluate_format(cfg, division.teams.count(), _section_counts(division, cfg['final_split']), minutes, (lo, hi))
    return JsonResponse({k: res[k] for k in ('label', 'matches', 'court_minutes', 'min_matches_per_team',
                                             'max_matches_per_team', 'ok', 'sizes')})


@login_required
def division_apply_format(request, pk):
    """POST: apply a suggested competition format to a division without matches."""
    division = get_object_or_404(Division, pk=pk, tournament__owner=request.user)
    if request.method == 'POST' and not division.tournament.schedule_locked:
        if _division_has_results(division):
            messages.error(request, _("The format can only be changed before any match has been played."))
        else:
            division.matches.all().delete()
            from .format_suggestion import normalise_config
            cfg = normalise_config(_format_config_from_request(request.POST, division), division.teams.count() or 2)
            division.tournament_type = cfg['tournament_type']
            division.group_count = cfg['group_count']
            division.advance_count = cfg['advance_count']
            division.final_format = cfg['final_format'] if cfg['final_format'] != 'none' else 'knockout'
            division.qualify_mode = cfg['qualify_mode']
            division.final_qualifiers = cfg['final_qualifiers']
            division.third_place_match = cfg['third_place_match']
            division.final_split = cfg['final_split']
            division.section_qualifiers = cfg['section_qualifiers']
            division.target_min_matches, division.target_max_matches = _target_from_request(request.POST, division)
            if division.third_place_match and division.bronze_count > 1:
                division.bronze_count = 1
            division.save()
            messages.success(request, _("Format of \"%(name)s\" updated. You can now generate the match programme.") % {'name': division.name})
    return redirect('tournament_detail', pk=division.tournament.pk)


@login_required
def division_generate_schedule(request, pk):
    """Generate match schedules for one division.

    Args:
        request: Django HTTP request.
        pk: Primary key of the division.

    Returns:
        HttpResponseRedirect: Redirect to tournament detail.
    """
    division = get_object_or_404(Division, pk=pk, tournament__owner=request.user)
    if request.method == 'POST':
        if division.tournament.schedule_locked:
            messages.error(request, _("The schedule is locked and cannot be changed."))
            return redirect('tournament_detail', pk=division.tournament.pk)
        if _division_has_results(division):
            # Generating again would delete (or duplicate) matches already played.
            messages.error(request, _("\"%(name)s\" already has matches played or in progress, so its programme has not "
                                      "been generated again: the results would be lost. To start the whole tournament "
                                      "from scratch, use \"Reset match programme\" in the Maintenance tab.")
                           % {'name': division.name})
            return redirect('tournament_detail', pk=division.tournament.pk)
        matches = generate_schedule(division)
        if matches:
            # Assign sequential match numbers to ALL matches immediately
            # (playoff bracket matches are visible in programs but scheduled after group stage)
            tournament_matches = Match.objects.filter(division__tournament=division.tournament)
            current_max = tournament_matches.exclude(
                pk__in=[m.pk for m in matches]
            ).aggregate(Max('match_number'))['match_number__max'] or 0
            for i, match in enumerate(matches, start=current_max + 1):
                match.match_number = i
                match.save(update_fields=['match_number'])

            # For bracket divisions: update placeholder labels to use actual match numbers
            if division.tournament_type == 'tree':
                slot_to_num = {
                    (m.match_round, m.bracket_slot): m.match_number
                    for m in matches if m.bracket_slot is not None and not m.is_third_place
                }
                for match in matches:
                    if match.bracket_label is not None:
                        match.bracket_label = tree_label(match, slot_to_num)
                        match.save(update_fields=['bracket_label'])

        group_count = sum(1 for m in matches if getattr(m, 'phase', 'group') == 'group')
        playoff_count = sum(1 for m in matches if getattr(m, 'phase', 'group') == 'playoff' and not (m.team1 is None and m.team2 is None and m.score == 'Bye'))
        placeholder_count = sum(1 for m in matches if m.team1 is None and m.phase != 'playoff')
        if division.tournament_type == 'groups':
            messages.success(
                request,
                _("Schedule generated: %(group)s group matches in %(gc)s groups.") % {'group': group_count, 'gc': division.group_count}
            )
        elif division.tournament_type == 'playoff':
            messages.success(
                request,
                _("Schedule generated: %(group)s group matches in %(gc)s groups + %(playoff)s playoff matches (scheduled after group stage).") % {'group': group_count, 'gc': division.group_count, 'playoff': playoff_count}
            )
        elif placeholder_count:
            messages.success(
                request,
                _("Schedule generated with %(n)s matches (+ %(p)s bracket final matches reserved).") % {'n': len(matches) - placeholder_count, 'p': placeholder_count}
            )
        else:
            messages.success(request, _("Schedule generated with %(n)s matches.") % {'n': len(matches)})
    return redirect('tournament_detail', pk=division.tournament.pk)


@login_required
def match_record_result(request, pk):
    """Record score and winner for a match.

    Args:
        request: Django HTTP request.
        pk: Primary key of the match.

    Returns:
        HttpResponse: Match result form page or redirect response.
    """
    match = get_object_or_404(Match, pk=pk, division__tournament__owner=request.user)
    next_url = request.GET.get('next') or request.POST.get('next') or ''
    popup_mode = request.GET.get('popup') == '1' or request.POST.get('popup') == '1'
    if not (match.team1_id and match.team2_id):
        return _players_unknown(request, match, next_url)
    correcting, old_score = match.status == 'completed', match.score
    affected = []
    if request.method == 'POST':
        form = MatchResultForm(request.POST, instance=match)
        saved = False
        if form.is_valid() and not form.cleaned_data.get('status'):
            form.add_error(None, _("Enter the score of the sets and the winner."))
        elif form.is_valid():
            def store():
                m = form.save(commit=False)
                m.status = form.cleaned_data['status']
                if m.score != old_score:
                    m.walkover = False  # a real score replaces a walk-over
                m.save()

            try:
                if correcting:
                    tell(request, correct_result(match, store, confirmed_matches(request)))
                else:
                    store()
                    match.refresh_from_db()
                    advance_bracket(match)
                    if match.division.tournament_type == 'playoff' and match.phase == 'group':
                        fill_playoff_bracket_from_group(match.division, match.group_number)
                saved = True
            except NeedsConfirmation as exc:
                affected = exc.matches
        if saved:
            if not correcting:  # they played it a while ago: a correction must not make them rest again
                set_player_rest(match)
            from .live_ops import apply_withdrawals
            apply_withdrawals(match.division.tournament)
            messages.success(request, _("Result saved."))
            if popup_mode:
                return HttpResponse(status=204)
            if next_url:
                return redirect(next_url)
            return redirect('tournament_detail', pk=match.division.tournament.pk)
    else:
        form = MatchResultForm(instance=match)
    return render(request, 'tournaments/match_result_form.html', {
        'form': form,
        'match': match,
        'next_url': next_url,
        'popup_mode': popup_mode,
        'affected': affected,
    })


def _players_unknown(request, match, next_url):
    """The match has no players yet (for instance, an earlier result has just been corrected)."""
    messages.error(request, _("The players of this match are not known yet."))
    return redirect(next_url or reverse('tournament_detail', args=[match.division.tournament_id]))


def _walkover_score(match):
    """Return default walkover score based on tournament scoring model.

    Args:
        match: Match instance being resolved as walkover.

    Returns:
        str: Default score line for walkover.
    """
    from .live_ops import walkover_score
    return walkover_score(match, match.winner)


@login_required
def match_start(request, pk):
    """Transition a pending match to in-progress when start checks pass.

    Args:
        request: Django HTTP request.
        pk: Primary key of the match.

    Returns:
        HttpResponseRedirect: Redirect to tournament detail or next URL.
    """
    match = get_object_or_404(Match, pk=pk, division__tournament__owner=request.user)
    next_url = request.POST.get('next') or ''
    ajax = request.method == 'POST' and request.headers.get('X-Requested-With') == 'XMLHttpRequest'
    if request.method == 'POST' and match.status == 'pending':
        if request.POST.get('mark_arrived') == '1':
            # Started from the loudspeaker panel after calling the players: they are here.
            check_in(match.division.tournament, match_players(match))
        force_rest = request.POST.get('force_rest') == '1'
        errors = check_match_startable(match, ignore_rest=force_rest)
        # Only the rest is missing: the table may decide to start anyway.
        can_force = bool(errors) and not force_rest and not check_match_startable(match, ignore_rest=True)
        court = (request.POST.get('court') or '').strip()
        error = None
        if errors:
            error = _("Cannot start match: ") + ' · '.join(errors)
        elif not court:
            error = _("Please choose a court before starting the match.")
        elif Match.objects.filter(
            division__tournament=match.division.tournament, status='in_progress', court=court
        ).exclude(pk=match.pk).exists():
            error = _("Court %(court)s is already in use.") % {'court': court}
        if ajax:
            # The run page shows the reason next to the button it was clicked from.
            if error is None:
                _do_start(match, court, force_rest)
                messages.success(request, _("Match #%(n)s is now in progress.") % {'n': match.match_number or match.pk})
            return JsonResponse({'ok': error is None, 'error': error or '', 'can_force': can_force})
        if error:
            messages.error(request, error)
        else:
            _do_start(match, court, force_rest)
            messages.success(request, _("Match #%(n)s is now in progress.") % {'n': match.match_number or match.pk})
    elif ajax:
        return JsonResponse({'ok': False, 'error': _("This match is no longer pending.")})
    if next_url:
        return redirect(next_url)
    return redirect('tournament_detail', pk=match.division.tournament.pk)


def _do_start(match, court, forced_rest=False):
    if forced_rest:
        logging.getLogger('btp.matches').info(
            'match_start_forced_rest match=%s court=%s', match.pk, court)
    match.status = 'in_progress'
    match.court = court
    match.started_at = timezone.now()
    match.save(update_fields=['status', 'court', 'started_at'])


@login_required
def match_postpone(request, pk):
    """Reset an in-progress match back to pending.

    Args:
        request: Django HTTP request.
        pk: Primary key of the match.

    Returns:
        HttpResponseRedirect: Redirect to next URL or tournament detail.
    """
    match = get_object_or_404(Match, pk=pk, division__tournament__owner=request.user)
    next_url = request.POST.get('next') or ''
    if request.method == 'POST' and match.status == 'in_progress':
        match.status = 'pending'
        match.save(update_fields=['status'])
        messages.success(request, _("Match #%(n)s has been reset to pending.") % {'n': match.match_number or match.pk})
    if next_url:
        return redirect(next_url)
    return redirect('tournament_detail', pk=match.division.tournament.pk)


@login_required
def match_walkover(request, pk):
    """Record a walkover result for a match.

    Args:
        request: Django HTTP request.
        pk: Primary key of the match.

    Returns:
        HttpResponse: Walkover form page or redirect response.
    """
    match = get_object_or_404(Match, pk=pk, division__tournament__owner=request.user)
    next_url = request.GET.get('next') or request.POST.get('next') or ''
    if not (match.team1_id and match.team2_id):
        return _players_unknown(request, match, next_url)
    affected = []
    if request.method == 'POST':
        form = WalkoverForm(request.POST, match=match)
        saved = False
        if form.is_valid():
            from .live_ops import apply_withdrawals, record_walkover, store_walkover
            winner = form.cleaned_data['winner']
            try:
                if match.status == 'completed':
                    tell(request, correct_result(match, lambda: store_walkover(match, winner), confirmed_matches(request)))
                else:
                    record_walkover(match, winner)
                saved = True
            except NeedsConfirmation as exc:
                affected = exc.matches
        if saved:
            apply_withdrawals(match.division.tournament)
            messages.success(request, _("Walk-over recorded – %(winner)s wins.") % {'winner': match.winner})
            if next_url:
                return redirect(next_url)
            return redirect('tournament_detail', pk=match.division.tournament.pk)
    else:
        form = WalkoverForm(match=match)
    return render(request, 'tournaments/match_walkover_form.html', {'form': form, 'match': match, 'next_url': next_url,
                                                                        'affected': affected})


@login_required
def match_bracket_override(request, pk):
    """
    Manually set team1 and/or team2 of a pending bracket match –
    used when a player is injured and a different team must advance.
    """
    match = get_object_or_404(Match, pk=pk, division__tournament__owner=request.user)
    division = match.division
    next_url = request.GET.get('next') or request.POST.get('next') or ''

    # All teams in the division are candidates
    teams = list(division.teams.order_by('name'))

    if request.method == 'POST':
        team1_id = request.POST.get('team1') or None
        team2_id = request.POST.get('team2') or None

        if team1_id:
            match.team1 = division.teams.filter(pk=team1_id).first()
        if team2_id:
            match.team2 = division.teams.filter(pk=team2_id).first()

        # Clear placeholder label if both slots are now filled
        if match.team1 and match.team2:
            match.bracket_label = None

        match.save(update_fields=['team1', 'team2', 'bracket_label'])
        messages.success(request, _("Bracket match updated: %(t1)s vs %(t2)s.") % {'t1': match.team1, 't2': match.team2})

        if next_url:
            return redirect(next_url)
        return redirect('tournament_run', pk=division.tournament.pk)

    return render(request, 'tournaments/match_bracket_override.html', {
        'match': match,
        'teams': teams,
        'next_url': next_url,
    })


@login_required
def tournament_scoresheet(request, pk):
    """Render tournament-wide printable score sheets.

    Args:
        request: Django HTTP request.
        pk: Primary key of the tournament.

    Returns:
        HttpResponse: Rendered tournament scoresheet page.
    """
    tournament = get_object_or_404(Tournament, pk=pk, owner=request.user)
    matches = (
        Match.objects
        .filter(division__tournament=tournament)
        .exclude(match_number=None)
        .exclude(walkover=True)
        .select_related('team1', 'team2', 'division')
        .order_by('match_number')
    )
    return render(request, 'tournaments/scoresheet.html', {
        'tournament': tournament,
        'matches': matches,
        'title_suffix': None,
    })


@login_required
def tournament_wallchart(request, pk):
    """Printable wall-chart: one section per division, matches listed with blank result boxes."""
    tournament = get_object_or_404(Tournament, pk=pk, owner=request.user)

    divisions = list(tournament.divisions.prefetch_related('teams', 'seeds').order_by('schedule_priority', 'name'))
    seed_lookup = _build_seed_lookup(tournament)

    wallchart_data = []
    for div in divisions:
        matches = list(
            Match.objects
            .filter(division=div)
            .exclude(match_number=None)
            .exclude(walkover=True)
            .select_related('team1', 'team2')
            .order_by('scheduled_time', 'match_number')
        )
        _apply_seed_labels(matches, seed_lookup)
        slot_to_num = {
            (m.match_round, m.bracket_slot): m.match_number
            for m in matches
            if m.bracket_slot is not None
        }
        for m in matches:
            if m.team1 is None and m.bracket_slot is not None:
                r, s = m.match_round, m.bracket_slot
                m.feeder1_num = slot_to_num.get((r - 1, 2 * s - 1))
                m.feeder2_num = slot_to_num.get((r - 1, 2 * s))
            else:
                m.feeder1_num = m.feeder2_num = None

        # Build groups for playoff type
        groups = []
        if div.has_groups:
            group_teams_dict = {}
            seen = {}
            for m in div.matches.filter(phase='group').select_related('team1', 'team2').order_by('group_number', 'match_round'):
                for team in (m.team1, m.team2):
                    if team is None:
                        continue
                    g = m.group_number or 1
                    if g not in group_teams_dict:
                        group_teams_dict[g] = []
                        seen[g] = set()
                    if team.pk not in seen[g]:
                        group_teams_dict[g].append(team)
                        seen[g].add(team.pk)
            group_matches_dict = {}
            for m in matches:
                if m.phase != 'group':
                    continue
                g = m.group_number or 1
                if g not in group_matches_dict:
                    group_matches_dict[g] = []
                group_matches_dict[g].append(m)
            for g_num in sorted(group_teams_dict.keys()):
                groups.append({
                    'number': g_num,
                    'teams': group_teams_dict[g_num],
                    'matches': group_matches_dict.get(g_num, []),
                })

        bracket_data = get_bracket_data(div) if div.tournament_type in ('tree', 'playoff') else None
        playoff_matches = [m for m in matches if m.phase == 'playoff'] if div.tournament_type == 'playoff' else []

        wallchart_data.append({
            'division': div,
            'matches': matches,
            'seeds_dict': _seeds_dict_for_division(div, seed_lookup),
            'groups': groups,
            'bracket_data': bracket_data,
            'playoff_matches': playoff_matches,
        })

    return render(request, 'tournaments/tournament_wallchart_print.html', {
        'tournament': tournament,
        'wallchart_data': wallchart_data,
    })


@login_required
def tournament_court_signs(request, pk):
    """Printable A3 court-number signs — one page per court."""
    tournament = get_object_or_404(Tournament, pk=pk, owner=request.user)
    from .court_access import court_count as _court_count, court_url, qr_svg
    courts = list(range(1, _court_count(tournament) + 1))
    # With court referees enabled, each sign carries the QR code of its court page.
    court_qrs = {}
    if tournament.court_access_enabled:
        court_qrs = {c: qr_svg(court_url(request, tournament, c)) for c in courts}
    return render(request, 'tournaments/tournament_court_signs_print.html', {
        'tournament': tournament,
        'courts': courts,
        'court_qrs': court_qrs,
    })


@login_required
def tournament_schedule_print(request, pk):
    """Print-venlig tidssorteret spilleplan for hele turneringen (én A4-tabel pr. bane/tidspunkt)."""
    tournament = get_object_or_404(Tournament, pk=pk, owner=request.user)
    matches = list(
        Match.objects
        .filter(division__tournament=tournament, scheduled_time__isnull=False)
        .exclude(match_number=None)
        .select_related('division', 'team1', 'team2', 'winner')
        .order_by('scheduled_time', 'court', 'match_number')
    )
    seed_lookup = _build_seed_lookup(tournament)
    _apply_seed_labels(matches, seed_lookup)

    # Build per-division lookup: (division_id, round, bracket_slot) → match_number
    # so placeholder matches can show "Vinder kamp X vs vinder kamp Y"
    all_div_matches = list(
        Match.objects
        .filter(division__tournament=tournament)
        .exclude(match_number=None)
        .values('id', 'division_id', 'match_round', 'bracket_slot', 'match_number')
    )
    slot_to_num = {
        (m['division_id'], m['match_round'], m['bracket_slot']): m['match_number']
        for m in all_div_matches
        if m['bracket_slot'] is not None and m['match_number'] is not None
    }
    for m in matches:
        if m.team1 is None and m.bracket_slot is not None:
            prev_round = m.match_round - 1
            m.feeder1_num = slot_to_num.get((m.division_id, prev_round, 2 * m.bracket_slot - 1))
            m.feeder2_num = slot_to_num.get((m.division_id, prev_round, 2 * m.bracket_slot))
        else:
            m.feeder1_num = None
            m.feeder2_num = None

    return render(request, 'tournaments/tournament_schedule_print.html', {
        'tournament': tournament,
        'matches': matches,
    })


@login_required
def tournament_program_print(request, pk):
    """Print-venligt samlet kampprogram for hele turneringen, division for division."""
    tournament = get_object_or_404(Tournament, pk=pk, owner=request.user)
    divisions = tournament.divisions.prefetch_related(
        'teams', 'teams__player1', 'teams__player2',
        'matches__team1', 'matches__team2',
    ).order_by('name')

    seed_lookup = _build_seed_lookup(tournament)

    division_data = []
    for division in divisions:
        teams = list(division.teams.select_related('player1', 'player2').order_by('name'))
        matches = list(
            division.matches
            .exclude(match_number=None)
            .filter(
                Q(team1__isnull=False, team2__isnull=False) |
                Q(bracket_label__isnull=False)
            )
            .select_related('team1', 'team2')
            .order_by('scheduled_time', 'match_number')
        )
        _apply_seed_labels(matches, seed_lookup)

        # Build lookup: (round, bracket_slot) → match_number for feeder annotations
        slot_to_num = {
            (m.match_round, m.bracket_slot): m.match_number
            for m in matches
            if m.bracket_slot is not None and m.match_number is not None
        }
        for m in matches:
            if m.team1 is None and m.bracket_slot is not None:
                prev_round = m.match_round - 1
                feeder1 = slot_to_num.get((prev_round, 2 * m.bracket_slot - 1))
                feeder2 = slot_to_num.get((prev_round, 2 * m.bracket_slot))
                m.feeder1_num = feeder1
                m.feeder2_num = feeder2
            else:
                m.feeder1_num = None
                m.feeder2_num = None

        # Build groups for playoff type (teams + matches per group)
        groups = []
        if division.has_groups:
            group_teams_dict = {}
            seen = {}
            for m in division.matches.filter(phase='group').select_related('team1', 'team2').order_by('group_number', 'match_round'):
                for team in (m.team1, m.team2):
                    if team is None:
                        continue
                    g = m.group_number or 1
                    if g not in group_teams_dict:
                        group_teams_dict[g] = []
                        seen[g] = set()
                    if team.pk not in seen[g]:
                        group_teams_dict[g].append(team)
                        seen[g].add(team.pk)
            group_matches_dict = {}
            for m in matches:
                if m.phase != 'group':
                    continue
                g = m.group_number or 1
                if g not in group_matches_dict:
                    group_matches_dict[g] = []
                group_matches_dict[g].append(m)
            for g_num in sorted(group_teams_dict.keys()):
                groups.append({
                    'number': g_num,
                    'teams': group_teams_dict[g_num],
                    'matches': group_matches_dict.get(g_num, []),
                })

        # Bracket data for tree / playoff types
        bracket_data = get_bracket_data(division) if division.tournament_type in ('tree', 'playoff') else None

        # Playoff bracket-phase matches (same objects from matches list, already annotated)
        playoff_matches = [m for m in matches if m.phase == 'playoff'] if division.tournament_type == 'playoff' else []

        division_data.append({
            'division': division,
            'teams': teams,
            'matches': matches,
            'seeds_dict': _seeds_dict_for_division(division, seed_lookup),
            'groups': groups,
            'bracket_data': bracket_data,
            'playoff_matches': playoff_matches,
        })
    return render(request, 'tournaments/tournament_program_print.html', {
        'tournament': tournament,
        'division_data': division_data,
    })


@login_required
def division_scoresheet(request, pk):
    """Render printable score sheets for one division.

    Args:
        request: Django HTTP request.
        pk: Primary key of the division.

    Returns:
        HttpResponse: Rendered division scoresheet page.
    """
    division = get_object_or_404(Division, pk=pk, tournament__owner=request.user)
    matches = (
        Match.objects
        .filter(division=division)
        .exclude(match_number=None)
        .exclude(walkover=True)
        .select_related('team1', 'team2', 'division')
        .order_by('match_number')
    )
    return render(request, 'tournaments/scoresheet.html', {
        'tournament': division.tournament,
        'matches': matches,
        'title_suffix': division.name,
    })


def _compute_medals(division):
    """Return (gold, silver, bronze) lists of Team objects from match results."""
    gold, silver, bronze = [], [], []

    if division.tournament_type == 'group':
        from .standings import compute_standings
        rows = compute_standings(division)
        teams = [r['team'] for r in rows]
        pos = 0
        for _ in range(division.gold_count):
            if pos < len(teams):
                gold.append(teams[pos]); pos += 1
        for _ in range(division.silver_count):
            if pos < len(teams):
                silver.append(teams[pos]); pos += 1
        for _ in range(division.bronze_count):
            if pos < len(teams):
                bronze.append(teams[pos]); pos += 1
    elif division.tournament_type == 'groups':
        # Several round-robin groups without playoff: one podium per group.
        from .standings import compute_group_standings
        for _g_num, rows in compute_group_standings(division):
            teams = [r['team'] for r in rows]
            pos = 0
            for bucket, count in ((gold, division.gold_count), (silver, division.silver_count), (bronze, division.bronze_count)):
                for _ in range(count):
                    if pos < len(teams):
                        bucket.append(teams[pos]); pos += 1
    elif division.third_place_match or division.final_format == 'league' or division.final_split:
        from .final_phase import section_podiums
        pods = section_podiums(division)
        if pods:
            gold, silver, bronze = pods[0]['gold'], pods[0]['silver'], pods[0]['bronze']
    else:
        phase_filter = {'phase': 'playoff'} if division.tournament_type == 'playoff' else {}
        bracket_matches = list(
            Match.objects
            .filter(division=division, status='completed', **phase_filter)
            .exclude(score='Bye')
            .select_related('team1', 'team2', 'winner')
            .order_by('-match_round', 'bracket_slot')
        )
        if bracket_matches:
            final = bracket_matches[0]
            if final.winner:
                loser = final.team2 if final.winner == final.team1 else final.team1
                for _ in range(division.gold_count):
                    gold.append(final.winner)
                for _ in range(division.silver_count):
                    if loser:
                        silver.append(loser)
            if division.bronze_count > 0:
                semi_round = final.match_round - 1
                semis = [m for m in bracket_matches if m.match_round == semi_round]
                for semi in semis[:division.bronze_count]:
                    if semi.winner:
                        loser = semi.team2 if semi.winner == semi.team1 else semi.team1
                        if loser:
                            bronze.append(loser)

    return gold, silver, bronze


@login_required
def division_medals(request, pk):
    """Printable medal overview for a single division."""
    division = get_object_or_404(Division, pk=pk, tournament__owner=request.user)
    ctx = _division_medal_context(division)
    ctx['all_done'] = not division.matches.filter(status__in=['pending', 'in_progress']).exists()
    return render(request, 'tournaments/division_medals.html', ctx)


def _final_section_medals(division):
    """One podium per separate final phase (e.g. boys and girls), with manual corrections."""
    from .final_phase import section_podiums
    overrides = {}
    for o in division.medal_overrides.filter(subgroup__startswith='final:').select_related('team').order_by('order'):
        overrides.setdefault(o.subgroup, {}).setdefault(o.medal, []).append(o.team)
    teams_by_code = {}
    from .final_phase import division_sections
    for code, _label, members in division_sections(division):
        teams_by_code[code] = members
    result = []
    for p in section_podiums(division):
        code = f"final:{p['code']}"
        entry = {'code': code, 'label': p['label'], 'ranking': [], 'override': code in overrides,
                 'teams': teams_by_code.get(p['code'], [])}
        for medal in ('gold', 'silver', 'bronze'):
            entry[medal] = overrides[code].get(medal, []) if code in overrides else p[medal]
        result.append(entry)
    return result


def _division_medal_context(division):
    """Medals of a division, either one podium or one per age group × gender."""
    if division.final_split and division.tournament_type == 'playoff' and not division.medals_by_age_group:
        subgroups = _final_section_medals(division)
        return {'division': division, 'subgroups': subgroups,
                'has_override': any(sg['override'] for sg in subgroups)}
    if division.medals_by_age_group:
        from .medals import compute_subgroup_medals
        subgroups = compute_subgroup_medals(division)
        return {
            'division': division,
            'subgroups': subgroups,
            'has_override': any(sg['override'] for sg in subgroups),
        }
    overrides = division.medal_overrides.filter(subgroup='')
    has_override = overrides.exists()
    if has_override:
        gold   = [o.team for o in overrides.filter(medal='gold').order_by('order')]
        silver = [o.team for o in overrides.filter(medal='silver').order_by('order')]
        bronze = [o.team for o in overrides.filter(medal='bronze').order_by('order')]
    else:
        gold, silver, bronze = _compute_medals(division)
    return {'division': division, 'gold': gold, 'silver': silver, 'bronze': bronze, 'has_override': has_override}


@login_required
def division_medals_mode(request, pk):
    """Switch between one podium for the category and one podium per age group × gender."""
    division = get_object_or_404(Division, pk=pk, tournament__owner=request.user)
    if request.method == 'POST':
        division.medals_by_age_group = request.POST.get('by_age_group') == '1'
        division.save(update_fields=['medals_by_age_group'])
    return redirect('division_medals', pk=pk)


@login_required
def division_medals_edit(request, pk):
    """Manually override which teams receive each medal in a division."""
    from .models import MedalOverride
    division = get_object_or_404(Division, pk=pk, tournament__owner=request.user)
    all_teams = list(division.teams.select_related('player1', 'player2').order_by('name'))

    if division.medals_by_age_group or (division.final_split and division.tournament_type == 'playoff'):
        from .medals import PODIUM
        subgroups = _division_medal_context(division)['subgroups']
        if request.method == 'POST':
            division.medal_overrides.exclude(subgroup='').delete()
            team_by_pk = {str(t.pk): t for t in all_teams}
            for i, sg in enumerate(subgroups):
                for medal in PODIUM:
                    team = team_by_pk.get(request.POST.get(f'sg{i}_{medal}', ''))
                    if team:
                        MedalOverride.objects.create(division=division, subgroup=sg['code'],
                                                     medal=medal, team=team, order=1)
            return redirect('division_medals', pk=pk)
        for sg in subgroups:
            if sg['ranking']:
                sg['teams'] = [r['team'] for r in sg['ranking']]
            sg['slots'] = [(m, sg[m][0] if sg[m] else None) for m in PODIUM]
        return render(request, 'tournaments/division_medals_edit.html', {
            'division': division,
            'subgroups': subgroups,
            'has_override': any(sg['override'] for sg in subgroups),
        })

    if request.method == 'POST':
        division.medal_overrides.filter(subgroup='').delete()
        for medal, count in [('gold', division.gold_count), ('silver', division.silver_count), ('bronze', division.bronze_count)]:
            for i in range(1, count + 1):
                team_pk = request.POST.get(f'{medal}_{i}')
                if team_pk:
                    try:
                        team = division.teams.get(pk=team_pk)
                        MedalOverride.objects.create(division=division, medal=medal, team=team, order=i)
                    except Exception:
                        pass
        return redirect('division_medals', pk=pk)

    # Pre-populate form from existing overrides or computed values
    ctx = _division_medal_context(division)
    pre_gold, pre_silver, pre_bronze = ctx['gold'], ctx['silver'], ctx['bronze']

    def slots(medal_name, count, preselected):
        return [
            {'field': f'{medal_name}_{i}', 'selected': preselected[i - 1] if i <= len(preselected) else None}
            for i in range(1, count + 1)
        ]

    return render(request, 'tournaments/division_medals_edit.html', {
        'division': division,
        'all_teams': all_teams,
        'gold_slots':   slots('gold',   division.gold_count,   pre_gold),
        'silver_slots': slots('silver', division.silver_count, pre_silver),
        'bronze_slots': slots('bronze', division.bronze_count, pre_bronze),
        'has_override': ctx['has_override'],
    })


@login_required
def division_medals_reset(request, pk):
    """Remove all manual medal overrides for a division."""
    if request.method == 'POST':
        from .models import MedalOverride
        division = get_object_or_404(Division, pk=pk, tournament__owner=request.user)
        if division.medals_by_age_group or division.final_split:
            division.medal_overrides.exclude(subgroup='').delete()
        else:
            division.medal_overrides.filter(subgroup='').delete()
    return redirect('division_medals', pk=pk)


@login_required
def tournament_bigscreen(request, pk):
    """Storskærmsvisning – viser de 5 næste ikke-startede kampe."""
    tournament = get_object_or_404(Tournament, pk=pk, owner=request.user)
    matches = list(
        Match.objects
        .filter(division__tournament=tournament, scheduled_time__isnull=False, status='pending')
        .exclude(team1__isnull=True, team2__isnull=True, bracket_label__isnull=False)
        .select_related('division', 'team1', 'team2')
        .order_by('scheduled_time', 'court')
    )[:5]
    seed_lookup = _build_seed_lookup(tournament)
    _apply_seed_labels(matches, seed_lookup)
    playing_pks, resting = get_busy_info()
    apply_status_to_matches(matches, playing_pks, resting)
    # Courts: what is being played right now on each court
    court_count = max((d.court_count for d in tournament.days.all()), default=0)
    active = {
        str(m.court): m for m in Match.objects
        .filter(division__tournament=tournament, status='in_progress')
        .select_related('division', 'team1', 'team2')
    }
    courts = [{'number': c, 'match': active.get(str(c))} for c in range(1, court_count + 1)]
    from .live_info import apply_estimates, compute_delay
    delay = compute_delay(tournament)
    apply_estimates(matches, delay)
    return render(request, 'tournaments/bigscreen.html', {
        'tournament': tournament,
        'matches': matches,
        'courts': courts,
        'delay': delay,
        'public_names': True,  # everybody in the hall can read it
    })


@login_required
def tournament_run(request, pk):
    """Afviklingsside – fokuseret visning til turneringsdagen."""
    tournament = get_object_or_404(Tournament, pk=pk, owner=request.user)

    divisions = tournament.divisions.prefetch_related(
        'teams', 'matches__team1', 'matches__team2', 'matches__winner', 'seeds',
    ).order_by('schedule_priority', 'name')

    seed_lookup = _build_seed_lookup(tournament)
    playing_pks, resting = get_busy_info()

    division_data = []
    for division in divisions:
        # Standings
        if division.tournament_type == 'group':
            standings = compute_standings(division)
            group_standings = []
        elif division.has_groups:
            standings = []
            group_standings = compute_group_standings(division)
        else:
            standings = []
            group_standings = []

        # Annotate standings rows with team status
        for row in standings:
            s, ru = _team_status(row['team'], playing_pks, resting)
            row['status'] = s
            row['rest_until'] = ru
        for _gnum, g_rows in group_standings:
            for row in g_rows:
                s, ru = _team_status(row['team'], playing_pks, resting)
                row['status'] = s
                row['rest_until'] = ru

        # All division matches (with time/number ordering); exclude auto-completed byes
        all_matches = list(
            division.matches
            .exclude(match_number=None)
            .exclude(team2__isnull=True, score='Bye')
            .select_related('team1', 'team2', 'winner')
            .order_by('scheduled_time', 'match_number')
        )
        _apply_seed_labels(all_matches, seed_lookup)
        apply_status_to_matches(all_matches, playing_pks, resting)

        # Bracket data for tree/playoff
        bracket_data = get_bracket_data(division) if division.tournament_type in ('tree', 'playoff') else None

        division_data.append({
            'division': division,
            'standings': standings,
            'group_standings': group_standings,
            'bracket_data': bracket_data,
            'seeds_dict': _seeds_dict_for_division(division, seed_lookup),
            'matches': all_matches,
            'match_count': len(all_matches),
            'pending_count': sum(1 for m in all_matches if m.status == 'pending'),
            'in_progress_count': sum(1 for m in all_matches if m.status == 'in_progress'),
            'completed_count': sum(1 for m in all_matches if m.status == 'completed'),
        })

    # Next 5 matches: scheduled matches first, then ready bracket matches (no scheduled time yet)
    next_matches = list(
        Match.objects
        .filter(division__tournament=tournament, status='pending',
                team1__isnull=False, team2__isnull=False)
        .filter(
            Q(scheduled_time__isnull=False) |
            Q(scheduled_time__isnull=True, bracket_slot__isnull=False)
        )
        .select_related('division', 'team1', 'team2')
        .order_by(F('scheduled_time').asc(nulls_last=True), 'match_round', 'bracket_slot')
    )[:20]  # fetch extra so we can filter down to 5 after removing busy
    _apply_seed_labels(next_matches, seed_lookup)
    apply_status_to_matches(next_matches, playing_pks, resting)
    # Exclude matches where a player is currently playing (not just resting)
    # Show at least one upcoming match per court (min. 5) so every free court has a candidate.
    _n_next = max(5, max((d.court_count for d in tournament.days.all()), default=4))
    next_matches = [m for m in next_matches if m.t1_status != 'playing' and m.t2_status != 'playing'][:_n_next]

    # Matches currently in progress
    active_matches = list(
        Match.objects
        .filter(division__tournament=tournament, status='in_progress')
        .select_related('division', 'team1', 'team2')
        .order_by('scheduled_time', 'match_number')
    )
    _apply_seed_labels(active_matches, seed_lookup)

    # Summary counts
    total_matches = sum(dd['match_count'] for dd in division_data)
    completed_matches = sum(dd['completed_count'] for dd in division_data)
    in_progress_matches = sum(dd['in_progress_count'] for dd in division_data)

    import datetime as _dt
    today_date = _dt.date.today()

    # Build day_anchor_pks: {day_pk: first division_pk that has matches on that day}
    # Used by the template to place day section headers before the right division block.
    day_anchor_pks = {}
    for dd in division_data:  # already in priority order
        div = dd['division']
        for day_pk in [div.group_day_id, div.playoff_day_id]:
            if day_pk and day_pk not in day_anchor_pks:
                day_anchor_pks[day_pk] = div.pk

    max_court_count = max((d.court_count for d in tournament.days.all()), default=4)
    court_choices = list(range(1, max_court_count + 1))
    occupied_courts = set(
        Match.objects
        .filter(division__tournament=tournament, status='in_progress')
        .exclude(court__isnull=True).exclude(court='')
        .values_list('court', flat=True)
    )
    active_matches_by_court = {
        str(match.court): match for match in active_matches if match.court
    }
    court_indicators = [
        {'number': court, 'active_match': active_matches_by_court.get(str(court))}
        for court in court_choices
    ]
    occupied_court_count = sum(1 for court in court_indicators if court['active_match'])

    from .day_views import live_context
    live = live_context(tournament)
    return render(request, 'tournaments/tournament_run.html', {
        **live,
        'tournament': tournament,
        'division_data': division_data,
        'next_matches': next_matches,
        'in_progress_matches': in_progress_matches,
        'today_date': today_date,
        'day_anchor_pks': day_anchor_pks,
        'playing_pks': playing_pks,
        'resting': resting,
        'arrived_pks': states(tournament)[0],
    })


@login_required
def tournament_schedule(request, pk):
    """Render the generated time schedule for a tournament.

    Args:
        request: Django HTTP request.
        pk: Primary key of the tournament.

    Returns:
        HttpResponse: Rendered schedule page.
    """
    from django.utils import timezone
    tournament = get_object_or_404(Tournament, pk=pk, owner=request.user)
    matches = list(
        Match.objects
        .filter(division__tournament=tournament, scheduled_time__isnull=False)
        .select_related('division', 'team1', 'team2', 'winner')
        .order_by('scheduled_time', 'court')
    )
    seed_lookup = _build_seed_lookup(tournament)
    _apply_seed_labels(matches, seed_lookup)
    playing_pks, resting = get_busy_info()
    apply_status_to_matches(matches, playing_pks, resting)
    unscheduled_count = (
        Match.objects
        .filter(division__tournament=tournament, scheduled_time__isnull=True)
        .exclude(match_number=None)
        .exclude(walkover=True)
        .count()
    )
    has_unscheduled = unscheduled_count > 0
    now = timezone.now()
    from .live_info import compute_delay
    return render(request, 'tournaments/schedule.html', {
        'tournament': tournament,
        'matches': matches,
        'now': now,
        'has_unscheduled': has_unscheduled,
        'unscheduled_count': unscheduled_count,
        'days': list(tournament.days.order_by('date', 'start_time')),
        'delay': compute_delay(tournament, now),
    })


@login_required
def tournament_generate_time_schedule(request, pk):
    """Generate scheduled times for all matches in the tournament.

    Args:
        request: Django HTTP request.
        pk: Primary key of the tournament.

    Returns:
        HttpResponseRedirect: Redirect to tournament schedule.
    """
    from .schedule_planner import check_schedule_feasibility
    tournament = get_object_or_404(Tournament, pk=pk, owner=request.user)
    if request.method == 'POST':
        if tournament.schedule_locked:
            messages.error(request, _("The schedule is locked and cannot be changed."))
        elif not tournament.days.exists():
            messages.error(request, _("Configure at least one tournament day before generating the time schedule."))
        else:
            force = request.POST.get('force') == '1'
            errors = check_schedule_feasibility(tournament)
            if errors and not force:
                for err in errors:
                    messages.error(request, err)
            else:
                if errors and force:
                    messages.warning(request, _("Warning: schedule may be incomplete despite forced run."))
                with transaction.atomic():
                    count = generate_time_schedule(tournament)
                left = (Match.objects.filter(division__tournament=tournament, scheduled_time__isnull=True)
                        .exclude(match_number=None).exclude(walkover=True).count())
                if count and left:
                    messages.warning(request, _("Time schedule generated for %(n)s matches, but %(left)s do not fit in the tournament day.") % {'n': count, 'left': left})
                elif count:
                    messages.success(request, _("Time schedule generated for %(n)s matches.") % {'n': count})
                else:
                    messages.warning(request, _("No matches to schedule. Generate match programmes for divisions first."))
    return redirect('tournament_schedule', pk=pk)


@login_required
def tournament_toggle_lock(request, pk):
    """Toggle whether the tournament schedule is locked.

    Args:
        request: Django HTTP request.
        pk: Primary key of the tournament.

    Returns:
        HttpResponseRedirect: Redirect to tournament schedule.
    """
    tournament = get_object_or_404(Tournament, pk=pk, owner=request.user)
    if request.method == 'POST':
        tournament.schedule_locked = not tournament.schedule_locked
        tournament.save(update_fields=['schedule_locked'])
        if tournament.schedule_locked:
            messages.success(request, _("The schedule is now locked."))
        else:
            messages.success(request, _("The schedule is now unlocked."))
    return redirect('tournament_schedule', pk=pk)


@login_required
def tournament_reset_schedule(request, pk):
    """GET: confirmation page. POST: delete all matches if confirmed."""
    tournament = get_object_or_404(Tournament, pk=pk, owner=request.user)
    if request.method == 'POST':
        if not _confirm_ok(request, 'RESET SCHEDULE', 'NULSTIL KAMPPROGRAM', 'RESET PROGRAMME'):
            messages.error(request, _("You must type %(word)s to confirm.") % {'word': _("RESET SCHEDULE")})
            return render(request, 'tournaments/tournament_confirm_reset.html',
                          {'tournament': tournament, 'confirm_word': _("RESET SCHEDULE")})
        Match.objects.filter(division__tournament=tournament).delete()
        if tournament.schedule_locked:
            tournament.schedule_locked = False
            tournament.save(update_fields=['schedule_locked'])
        messages.success(request, _("All matches deleted and match number counter reset."))
        return redirect('tournament_detail', pk=pk)
    return render(request, 'tournaments/tournament_confirm_reset.html',
                  {'tournament': tournament, 'confirm_word': _("RESET SCHEDULE")})


# ---------------------------------------------------------------------------
# Manual schedule editor
# ---------------------------------------------------------------------------

def _match_duration_td(match, tournament):
    """Return expected match duration as a ``timedelta``.

    Args:
        match: Match used to determine singles or doubles duration.
        tournament: Tournament holding duration configuration.

    Returns:
        timedelta: Expected duration for the given match.
    """
    minutes = (
        tournament.single_match_duration
        if match.division.discipline == 'single'
        else tournament.double_match_duration
    )
    return timedelta(minutes=minutes)


@login_required
def schedule_editor(request, pk):
    """Render the manual schedule editor grid."""
    tournament = get_object_or_404(Tournament, pk=pk, owner=request.user)

    slot_interval = max(5, min(120, int(request.GET.get('interval', 30))))

    scheduled = list(
        Match.objects
        .filter(division__tournament=tournament, scheduled_time__isnull=False)
        .exclude(match_number=None)
        .select_related('division', 'team1', 'team2')
        .order_by('scheduled_time', 'court')
    )
    unscheduled_count = (
        Match.objects
        .filter(division__tournament=tournament, scheduled_time__isnull=True)
        .exclude(match_number=None)
        .count()
    )

    # Build grid: {slot_key: {court_str: match}}
    # Slot keys use "YYYY-MM-DD HH:MM" so multi-day times don't collide.
    # Slots are generated only within each day's start_time → end_time window.
    slots = []
    grid = {}
    day_headers = {}  # slot_key → day label (first slot of each day)

    days = list(tournament.days.order_by('date', 'start_time'))
    if days:
        from .schedule_planner import _build_day_windows
        day_windows = _build_day_windows(days)
        _court_count = max(w['court_count'] for w in day_windows)
        slot_td = timedelta(minutes=slot_interval)
        multi_day = len(days) > 1

        for w in day_windows:
            current = w['start']
            day_obj = w['day']
            first_in_day = True
            while current < w['end']:
                key = current.strftime("%Y-%m-%d %H:%M")
                slots.append(key)
                grid[key] = {str(c): None for c in range(1, _court_count + 1)}
                if first_in_day:
                    first_in_day = False
                    if multi_day:
                        day_headers[key] = _("Day %(n)s") % {'n': day_obj.day_number} + f" \u2013 {day_obj.date.strftime('%d/%m')}"
                current += slot_td

        # Place scheduled matches into the nearest slot row
        if slots and scheduled:
            slot_dts = {}
            for key in slots:
                naive = datetime.strptime(key, "%Y-%m-%d %H:%M")
                slot_dts[key] = timezone.make_aware(naive) if timezone.is_naive(naive) else naive

            for m in scheduled:
                best_key = min(slots, key=lambda k: abs((m.scheduled_time - slot_dts[k]).total_seconds()))
                court = str(m.court or '1')
                if grid[best_key].get(court) is None:
                    grid[best_key][court] = m
                else:
                    idx = slots.index(best_key)
                    for j in range(idx + 1, len(slots)):
                        if grid[slots[j]].get(court) is None:
                            grid[slots[j]][court] = m
                            break
    else:
        _court_count = 4

    courts = [str(c) for c in range(1, _court_count + 1)]

    return render(request, 'tournaments/schedule_editor.html', {
        'tournament': tournament,
        'slots': slots,
        'courts': courts,
        'grid': grid,
        'day_headers': day_headers,
        'unscheduled_count': unscheduled_count,
        'slot_interval': slot_interval,
    })


@login_required
def schedule_suggestions(request, pk):
    """
    GET ?time=HH:MM&court=1&interval=30
    Returns JSON list of unscheduled matches that can start at the given slot
    without causing player conflicts or court collisions.
    """
    tournament = get_object_or_404(Tournament, pk=pk, owner=request.user)
    time_str = request.GET.get('time', '')
    court_str = request.GET.get('court', '')
    try:
        slot_interval = max(5, int(request.GET.get('interval', 30)))
        naive_dt = datetime.strptime(time_str, "%Y-%m-%d %H:%M")
        slot_dt = timezone.make_aware(naive_dt) if timezone.is_naive(naive_dt) else naive_dt
    except (ValueError, TypeError):
        return JsonResponse({'error': 'Invalid time'}, status=400)

    break_td = timedelta(minutes=tournament.player_break_time)

    # All currently scheduled matches → build player & court intervals
    scheduled = list(
        Match.objects
        .filter(division__tournament=tournament, scheduled_time__isnull=False)
        .select_related('division', 'team1__player1', 'team1__player2',
                        'team2__player1', 'team2__player2')
    )

    player_intervals = {}  # player_pk → [(busy_start, busy_end)]
    court_intervals = {}   # court_str → [(start, end)]

    for m in scheduled:
        dur = _match_duration_td(m, tournament)
        m_start = m.scheduled_time
        m_end = m_start + dur
        # Include break buffer around each match for player checks
        for team in (m.team1, m.team2):
            if team is None:
                continue
            for p_id in filter(None, [team.player1_id, getattr(team, 'player2_id', None)]):
                player_intervals.setdefault(p_id, []).append(
                    (m_start - break_td, m_end + break_td)
                )
        if m.court:
            court_intervals.setdefault(m.court, []).append((m_start, m_end))

    # Unscheduled matches (real matches with two teams assigned, not byes)
    unscheduled = list(
        Match.objects
        .filter(division__tournament=tournament, scheduled_time__isnull=True)
        .exclude(match_number=None)
        .select_related('division', 'team1__player1', 'team1__player2',
                        'team2__player1', 'team2__player2')
        .order_by('division__schedule_priority', 'division__name', 'match_round', 'match_number')
    )

    suggestions = []
    for m in unscheduled:
        dur = _match_duration_td(m, tournament)
        slot_end = slot_dt + dur

        # Court conflict check
        if court_str:
            if any(cs < slot_end and ce > slot_dt
                   for cs, ce in court_intervals.get(court_str, [])):
                continue

        # Player conflict check (includes break buffer)
        conflict = False
        players = []
        for team in (m.team1, m.team2):
            if team is None:
                continue
            for p_id in filter(None, [team.player1_id, getattr(team, 'player2_id', None)]):
                players.append(p_id)

        for p_id in players:
            if any(ps < slot_end + break_td and pe > slot_dt - break_td
                   for ps, pe in player_intervals.get(p_id, [])):
                conflict = True
                break
        if conflict:
            continue

        suggestions.append({
            'id': m.id,
            'match_number': m.match_number,
            'division': m.division.name,
            'priority': m.division.schedule_priority,
            'discipline': m.division.discipline,
            'team1': m.team1.name if m.team1 else (m.bracket_label or 'TBD'),
            'team2': m.team2.name if m.team2 else 'TBD',
            'phase': m.phase,
            'round': m.match_round,
        })

    return JsonResponse({'suggestions': suggestions, 'slot': time_str, 'court': court_str})


@login_required
@require_POST
def schedule_assign(request, pk):
    """POST: assign a match to a time slot + court."""
    tournament = get_object_or_404(Tournament, pk=pk, owner=request.user)
    if tournament.schedule_locked:
        return JsonResponse({'error': _('The schedule is locked.')}, status=403)

    try:
        data = json.loads(request.body)
        match_id = int(data['match_id'])
        time_str = data['time']      # "YYYY-MM-DD HH:MM"
        court_str = str(data['court'])
        naive_dt = datetime.strptime(time_str, "%Y-%m-%d %H:%M")
        slot_dt = timezone.make_aware(naive_dt) if timezone.is_naive(naive_dt) else naive_dt
    except (KeyError, ValueError, TypeError):
        return JsonResponse({'error': _('Invalid data.')}, status=400)

    match = get_object_or_404(Match, pk=match_id, division__tournament=tournament)
    match.scheduled_time = slot_dt
    match.court = court_str
    match.save(update_fields=['scheduled_time', 'court'])

    return JsonResponse({
        'ok': True,
        'match_number': match.match_number,
        'division': match.division.name,
        'team1': match.team1.name if match.team1 else (match.bracket_label or 'TBD'),
        'team2': match.team2.name if match.team2 else 'TBD',
    })


@login_required
@require_POST
def schedule_unassign(request, pk):
    """POST: remove a match from its time slot."""
    tournament = get_object_or_404(Tournament, pk=pk, owner=request.user)
    if tournament.schedule_locked:
        return JsonResponse({'error': _('The schedule is locked.')}, status=403)

    try:
        data = json.loads(request.body)
        match_id = int(data['match_id'])
    except (KeyError, ValueError, TypeError):
        return JsonResponse({'error': _('Invalid data.')}, status=400)

    match = get_object_or_404(Match, pk=match_id, division__tournament=tournament)
    match.scheduled_time = None
    match.court = None
    match.save(update_fields=['scheduled_time', 'court'])

    return JsonResponse({'ok': True})


@login_required
@require_POST
def schedule_clear(request, pk):
    """POST: clear scheduled_time and court from all matches (keeps matches intact)."""
    tournament = get_object_or_404(Tournament, pk=pk, owner=request.user)
    if tournament.schedule_locked:
        return JsonResponse({'error': _('The schedule is locked.')}, status=403)

    count = (
        Match.objects
        .filter(division__tournament=tournament, scheduled_time__isnull=False)
        .update(scheduled_time=None, court=None)
    )
    invalidate_public_cache(tournament.pk)
    return JsonResponse({'ok': True, 'cleared': count})


@login_required
@require_POST
def tournament_renumber_matches(request, pk):
    """
    POST: Re-assign consecutive match_numbers starting from 1 across the whole
    tournament, ordered by scheduled_time / division priority / match_round.
    Does NOT change scheduled_time, court or any other field.
    """
    tournament = get_object_or_404(Tournament, pk=pk, owner=request.user)

    matches = list(
        Match.objects
        .filter(division__tournament=tournament)
        .exclude(match_number=None)
        .order_by(
            'division__schedule_priority',
            'scheduled_time',
            'match_round',
            'division',
            'match_number',
        )
    )

    for i, match in enumerate(matches, start=1):
        match.match_number = i

    Match.objects.bulk_update(matches, ['match_number'])
    invalidate_public_cache(tournament.pk)
    messages.success(request, _("Match numbers recalculated – %(n)s matches numbered from 1.") % {'n': len(matches)})
    return redirect('tournament_detail', pk=pk)


@login_required
@require_POST
def tournament_rebuild_playoff_labels(request, pk):
    """
    POST: Rebuild bracket_label for all pending playoff-type matches whose labels
    have been corrupted (e.g. replaced with 'V-kamp #?'), following the real format of each
    final phase. Safe to run at any time: matches that already have a player are not touched.
    """
    from .final_phase import fill_final_phase, original_labels
    tournament = get_object_or_404(Tournament, pk=pk, owner=request.user)
    updated, skipped = 0, []

    for division in tournament.divisions.filter(tournament_type='playoff'):
        labels, unknown = original_labels(division)
        if unknown:
            skipped.append(division.name)
        changed = 0
        for match in division.matches.filter(pk__in=labels, team1__isnull=True, team2__isnull=True):
            if match.bracket_label != labels[match.pk]:
                match.bracket_label = labels[match.pk]
                match.save(update_fields=['bracket_label'])
                changed += 1
        if changed:
            fill_final_phase(division)  # the groups may have finished while the labels were broken
        updated += changed

    if skipped:
        messages.warning(request, _("The labels of %(names)s were not changed: its final phase does not match the "
                                    "current format and players.") % {'names': ', '.join(skipped)})
    messages.success(request, _("Bracket labels rebuilt (%(n)s matches updated).") % {'n': updated})
    return redirect('tournament_detail', pk=pk)


@login_required
@require_POST
def tournament_renumber_by_schedule(request, pk):
    """
    POST: Re-assign match_numbers so they follow the time-schedule order.
    Matches with scheduled_time come first (sorted by scheduled_time, then court,
    then match_number for ties). Matches without scheduled_time are numbered last
    (sorted by division priority, match_round, match_number).
    Bracket labels are rebuilt to reflect the new numbers.
    Does NOT change scheduled_time, court or any other field.
    """
    tournament = get_object_or_404(Tournament, pk=pk, owner=request.user)

    base_qs = (
        Match.objects
        .filter(division__tournament=tournament)
        .exclude(match_number=None)
        .select_related('division', 'team1', 'team2')
    )

    scheduled = list(
        base_qs
        .filter(scheduled_time__isnull=False)
        .order_by('scheduled_time', 'court', 'match_number')
    )
    unscheduled = list(
        base_qs
        .filter(scheduled_time__isnull=True)
        .order_by('division__schedule_priority', 'match_round', 'division', 'match_number')
    )

    ordered = scheduled + unscheduled
    for i, match in enumerate(ordered, start=1):
        match.match_number = i

    Match.objects.bulk_update(ordered, ['match_number'])

    # Rebuild bracket_label only for pure tree-type divisions.
    # Playoff divisions use group-position labels ("Nr.1 gr.1 vs Nr.2 gr.2") that
    # must not be replaced with match-number references.
    tree_division_ids = {
        m.division_id for m in ordered
        if m.division.tournament_type == 'tree'
    }
    numbers = {}  # division -> {(round, slot): match number}
    for m in ordered:
        if m.bracket_slot is not None and not m.is_third_place and m.division_id in tree_division_ids:
            numbers.setdefault(m.division_id, {})[(m.match_round, m.bracket_slot)] = m.match_number
    label_updates = []
    for match in ordered:
        if match.bracket_label is not None and match.division_id in tree_division_ids:
            new_label = tree_label(match, numbers.get(match.division_id, {}))
            if new_label != match.bracket_label:
                match.bracket_label = new_label
                label_updates.append(match)

    if label_updates:
        Match.objects.bulk_update(label_updates, ['bracket_label'])

    invalidate_public_cache(tournament.pk)
    messages.success(
        request,
        _("Match numbers sorted by schedule – %(n)s matches numbered from 1 (%(u)s without time placed last).") % {'n': len(ordered), 'u': len(unscheduled)}
        if unscheduled else
        _("Match numbers sorted by schedule – %(n)s matches numbered from 1.") % {'n': len(ordered)}
    )
    return redirect('tournament_detail', pk=pk)
