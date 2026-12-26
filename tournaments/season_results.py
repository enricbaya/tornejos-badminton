"""Overall result of the players, by age group and gender, over the tournaments of a season.

It is what the club hands over to the sports council at the end of the season. Only for the
club: it has full names and years of birth of minors, so it must never reach the public pages.
"""
import datetime
from collections import defaultdict
from io import BytesIO

from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, render
from django.utils import timezone
from django.utils.translation import gettext as _

from players.groups import group_order, split_group

from . import stats
from .attendance import annotate
from .models import Tournament

_PLACE = {'gold': 1, 'silver': 2, 'bronze': 3}


# ---------------------------------------------------------------------------
# Final position in each tournament
# ---------------------------------------------------------------------------

def _podium_unit(division, team):
    """Teams with the same value compete for the same medals."""
    from .final_phase import section_of
    from .medals import subgroup_key
    if division.medals_by_age_group:
        return subgroup_key(team)
    if division.final_split and division.tournament_type == 'playoff':
        return section_of(team, division.final_split)
    return ''


def tournament_places(tournament):
    """{player pk: final position} in the singles of the tournament, medals first and then the club's criteria.

    Categories still being played have no positions, and neither do players without any match.
    """
    key = f'stats-places-{tournament.pk}-{stats._fingerprint(tournament)}'
    places = cache.get(key)
    if places is not None:
        return places
    from .attendance import apply_profiles
    from .final_views import tournament_medals
    from .medals import rank_teams
    places = {}
    for entry in tournament_medals(tournament):
        division = entry['division']
        if not entry['done'] or division.discipline != 'single':
            continue
        medal_of = {team.pk: _PLACE[medal] for podium in entry['podiums'] for medal in _PLACE
                    for team in podium[medal]}
        teams = [r['team'] for r in rank_teams(division) if r['played'] or r['team'].pk in medal_of]
        apply_profiles(tournament, [t.player1 for t in teams])
        units = defaultdict(list)
        for team in teams:
            units[_podium_unit(division, team)].append(team)
        for members in units.values():
            rest = [t for t in members if t.pk not in medal_of]
            for t in members:
                if t.pk in medal_of:
                    places[t.player1_id] = medal_of[t.pk]
            for i, t in enumerate(rest, start=len(members) - len(rest) + 1):
                places[t.player1_id] = i
    cache.set(key, places, 3600)
    return places


# ---------------------------------------------------------------------------
# Season
# ---------------------------------------------------------------------------

def group_title(base, gender):
    return f"{base or _('No age group')} · {_('Female') if gender == 'K' else _('Male')}"


def season_results(owner, tournaments):
    """[{base, gender, title, rows}] with one row per player.

    A player who changed age group during the season is in the one of their last tournament.
    Order: gold, silver and bronze medals, matches won, % won, set and point difference.
    """
    people = {}
    for i, t in enumerate(tournaments):
        medals, places = stats.medal_map(t), tournament_places(t)
        for p in annotate(t, stats._participants(t)):
            row = people.setdefault(p.pk, dict(stats._empty(), gold=0, silver=0, bronze=0, entered=0,
                                               results=[None] * len(tournaments)))
            row['player'], row['school'], row['age_group'] = p, p.school, p.division  # the last tournament wins
            row['entered'] += 1
            row['results'][i] = dict(stats._empty(), place=places.get(p.pk), withdrawn=p.withdrawn,
                                     medals=[m['medal'] for m in medals.get(p.pk, [])])
            for m in medals.get(p.pk, []):
                row[m['medal']] += 1
    position = {t.pk: i for i, t in enumerate(tournaments)}
    for m in stats._completed_matches(tournaments):
        for team, own_is_team1 in ((m.team1, True), (m.team2, False)):
            for p in team.players:
                row = people.get(p.pk)
                if row is None:
                    continue
                result = row['results'][position[m.division.tournament_id]]
                for target in (row, result):
                    if target is not None:
                        stats._add_match(target, m, own_is_team1, m.winner_id == team.pk)
    groups = defaultdict(list)
    for row in people.values():
        row['set_diff'] = row['sets_won'] - row['sets_lost']
        stats._finish(row)
        groups[split_group(row['age_group'])[0], row['player'].gender].append(row)
    order = group_order(owner)
    result = []
    for base, gender in sorted(groups, key=lambda g: (order(g[0]), g[1])):
        rows = groups[base, gender]
        rows.sort(key=lambda r: (-r['gold'], -r['silver'], -r['bronze'], -r['won'], -(r['win_pct'] or 0),
                                 -r['set_diff'], -r['point_diff'], r['player'].name.lower()))
        for i, r in enumerate(rows, start=1):
            r['rank'] = i
        result.append({'base': base, 'gender': gender, 'title': group_title(base, gender), 'rows': rows})
    return result


# ---------------------------------------------------------------------------
# Excel
# ---------------------------------------------------------------------------

def _sheet_name(title, used):
    name = ''.join(c for c in title if c not in '[]:*?/\\').replace(' · ', ' ').strip()[:28] or 'x'
    final, n = name, 2
    while final.lower() in used:
        final, n = f'{name} {n}', n + 1
    used.add(final.lower())
    return final


def build_results_workbook(groups, tournaments, title):
    """First sheet with everybody, then one sheet per age group and gender."""
    import openpyxl
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    before = [(_("Position"), 9), (_("Name"), 32), (_("Year of birth"), 11), (_("School / club"), 28)]
    after = [(_("Tournaments"), 9), (_("Gold"), 7), (_("Silver"), 7), (_("Bronze"), 8), (_("Played"), 8),
             (_("Won"), 9), (_("Lost"), 9), (_("% won"), 9), (_("Set difference"), 11), (_("Point difference"), 11)]
    several = len(tournaments) > 1
    dark, light = PatternFill('solid', fgColor='111111'), PatternFill('solid', fgColor='FCE7EF')
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    used = set()

    def write(ws, r, c, value):
        cell = ws.cell(row=r, column=c, value=value)
        if isinstance(value, str):
            cell.data_type = 's'  # a name that starts with "=" is still a name, not a formula
        return cell

    def sheet(name, heading, sections, with_group):
        ws = wb.create_sheet(_sheet_name(name, used))
        write(ws, 1, 1, heading).font = Font(bold=True, size=14, color='EB1C60')
        columns = list(before)
        if with_group:
            columns[1:1] = [(_("Category"), 14), (_("Gender"), 11)]
        first = len(columns) + 1
        if several:
            for i, t in enumerate(tournaments):
                cell = write(ws, 2, first + 3 * i, f'{t.name} ({t.date:%d/%m/%Y})')
                cell.font, cell.fill = Font(bold=True), light
                ws.merge_cells(start_row=2, end_row=2, start_column=first + 3 * i, end_column=first + 3 * i + 2)
                columns += [(_("Position"), 9), (_("Won"), 9), (_("Lost"), 9)]
        else:
            after_one = [c for c in after if c[0] != _("Tournaments")]
        columns += after if several else after_one
        for c, (label, width) in enumerate(columns, start=1):
            cell = write(ws, 3, c, label)
            cell.font, cell.fill = Font(bold=True, color='FFFFFF'), dark
            cell.alignment = Alignment(wrap_text=True, vertical='center')
            ws.column_dimensions[get_column_letter(c)].width = width
        n = 3
        for group in sections:
            for r in group['rows']:
                n += 1
                p = r['player']
                values = [r['rank']]
                if with_group:
                    values += [group['base'], _('Female') if group['gender'] == 'K' else _('Male')]
                values += [p.name, p.birth_year, r['school'] or _("Independent")]
                if several:
                    for result in r['results']:
                        values += ([result['place'], result['won'], result['lost']] if result else [None] * 3)
                    values.append(r['entered'])
                values += [r['gold'], r['silver'], r['bronze'], r['played'], r['won'], r['lost'],
                           None if r['win_pct'] is None else r['win_pct'] / 100, r['set_diff'], r['point_diff']]
                for c, value in enumerate(values, start=1):
                    cell = write(ws, n, c, value)
                    if columns[c - 1][0] == _("% won"):
                        cell.number_format = '0%'
        ws.freeze_panes = ws.cell(row=4, column=4 if with_group else 3)
        ws.auto_filter.ref = f'A3:{get_column_letter(len(columns))}{max(n, 4)}'
        ws.page_setup.orientation, ws.page_setup.fitToWidth, ws.page_setup.fitToHeight = 'landscape', 1, 0
        ws.sheet_properties.pageSetUpPr = openpyxl.worksheet.properties.PageSetupProperties(fitToPage=True)

    sheet(_("Everybody"), title, groups, True)
    for group in groups:
        sheet(group['title'], f"{group['title']} — {title}", [group], False)
    out = BytesIO()
    wb.save(out)
    return out.getvalue()


# ---------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------

@login_required
def player_results(request):
    """?season=2026-09-01 for a whole season, or ?tournament=5 for just one. ?format=xlsx downloads it."""
    seasons = stats.available_seasons(request.user)
    one = None
    if request.GET.get('tournament', '').isdigit():
        one = get_object_or_404(Tournament, pk=request.GET['tournament'], owner=request.user)
        tournaments, ref = [one], one.date
        title = one.name
    else:
        try:
            ref = datetime.date.fromisoformat(request.GET.get('season', ''))
        except ValueError:
            ref = seasons[0]['start'] if seasons else timezone.localdate()
        tournaments = stats.season_tournaments(request.user, ref)
        title = _("Overall result, season %(season)s") % {'season': stats.season_label(ref)}
    groups = season_results(request.user, tournaments)
    if request.GET.get('format') == 'xlsx' and groups:
        data = build_results_workbook(groups, tournaments, title)
        response = HttpResponse(
            data, content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        name = f'{one.date}' if one else stats.season_label(ref)
        response['Content-Disposition'] = f'attachment; filename="{_("results")}-{name}.xlsx"'
        return response
    return render(request, 'tournaments/player_results.html', {
        'title': title, 'one': one, 'seasons': seasons, 'season': stats.season_label(ref),
        'season_start': stats.season_start(ref), 'tournaments': tournaments, 'groups': groups,
    })
