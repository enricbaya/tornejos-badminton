import re

from django import template

register = template.Library()


@register.filter
def split(value, sep):
    """Split a string by *sep* and return a list."""
    if value:
        return value.split(sep)
    return [value]


@register.filter
def dict_get(d, key):
    """Look up *key* in dict *d*. Returns '' if not found."""
    if isinstance(d, dict):
        return d.get(key, '')
    return ''


@register.filter
def unix_ts(dt):
    """Convert a datetime to a Unix timestamp integer for JS timers."""
    if dt is None:
        return ''
    try:
        return int(dt.timestamp())
    except Exception:
        return ''


_POS_GROUP_RE = None


def _ordinal(n):
    """Short ordinal in the active language (1r/2n/3r/4t in Catalan, 1st/2nd in English)."""
    from django.utils.translation import get_language
    lang = (get_language() or 'en')[:2]
    n = int(n)
    if lang == 'ca':
        return {1: '1r', 2: '2n', 3: '3r', 4: '4t'}.get(n, f'{n}è')
    if lang == 'da':
        return f'{n}.'
    if 10 <= n % 100 <= 20:
        return f'{n}th'
    return f"{n}{ {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th') }"


@register.filter
def bracket_label_i18n(label):
    """Translate stored bracket placeholder labels for display.

    Labels are stored in a fixed (Danish) internal format because the scheduler
    parses them: "Nr.1 gr.2", "... (fri)" for byes and "V-kamp #12" for
    "winner of match 12". This filter renders them in the active language.
    """
    import re
    from django.utils.translation import gettext as _
    if not label:
        return label
    text = str(label)
    text = re.sub(
        r'Nr\.(\d+) gr\.(\d+)',
        lambda m: _("%(ordinal)s of group %(group)s") % {'ordinal': _ordinal(m.group(1)), 'group': m.group(2)},
        text,
    )
    text = re.sub(
        r'Top\.(\d+)',
        lambda m: _("%(ordinal)s overall") % {'ordinal': _ordinal(m.group(1))},
        text,
    )
    text = re.sub(r'Loser SF(\d)', lambda m: _("Loser of semi-final %(n)s") % {'n': m.group(1)}, text)
    text = text.replace('(fri)', _("(bye)"))
    text = re.sub(r'V-kamp #(\S+)', lambda m: _("Winner of #%(n)s") % {'n': m.group(1)}, text)
    return text


# ---------------------------------------------------------------------------
# Player names: link to the public player page + school / club
# ---------------------------------------------------------------------------

from django.urls import reverse  # noqa: E402
from django.utils.html import format_html, format_html_join  # noqa: E402
from django.utils.safestring import mark_safe  # noqa: E402


@register.filter
def team_school(team):
    """Small school/club label of a team ('' when none is set)."""
    label = getattr(team, 'school_label', '') if team else ''
    # Leading space: name and school stay apart even if the stylesheet is missing or old.
    return format_html(' <span class="school-tag">{}</span>', label) if label else ''


@register.filter
def team_html(team, tournament_pk):
    """Public name of the team with each player linked to their public page, plus the school label."""
    return _team_links(team, tournament_pk, public=True)


def _team_links(team, tournament_pk, public):
    if not team:
        return ''
    players = team.players
    if not players or not tournament_pk:
        return format_html('{}{}', team.public_name if public else team.name, team_school(team))
    links = format_html_join(
        mark_safe(' &amp; '), '<a class="player-link" href="{}">{}</a>',
        ((reverse('public_player', args=[tournament_pk, p.pk]), p.public_name if public else p.name)
         for p in players))
    return format_html('{}{}', links, team_school(team))


# Templates shared by the club and the public: the view sets ``public_names`` in the context
# of every page that can be seen without a user (or on a screen in the hall).

@register.simple_tag(takes_context=True)
def team_link(context, team):
    """Linked team name: public name on public pages, full name on the club's pages."""
    tournament = context.get('tournament')
    return _team_links(team, tournament.pk if tournament else None, bool(context.get('public_names')))


@register.simple_tag(takes_context=True)
def team_label(context, team):
    """Plain team name: public name on public pages, full name on the club's pages."""
    if not team:
        return ''
    return team.public_name if context.get('public_names') else team.name


_SOURCE_RE = re.compile(r'^(V-kamp #|Nr\.\d|Top\.\d|Loser )')


@register.simple_tag(takes_context=True)
def source_label(context, match):
    """Who will play a match that is not complete yet ("Winner of #3 vs Pau Garcia").

    Knockout labels keep the full name of the players already known: here it is replaced
    by the name that corresponds to the page.
    """
    from django.utils.translation import gettext as _
    text = match.bracket_label or ''
    if ' vs ' not in text:
        return bracket_label_i18n(text)
    sides = []
    for side, team in zip(text.split(' vs ', 1), (match.team1, match.team2)):
        if team is not None:
            sides.append(team_label(context, team))
        elif context.get('public_names') and not _SOURCE_RE.match(side.strip()):
            sides.append(_("to be decided"))  # a name nobody can match to a player: do not show it
        else:
            sides.append(bracket_label_i18n(side))
    return ' vs '.join(sides)


@register.filter
def signed(value):
    """+3 / 0 / -2"""
    try:
        v = int(value)
    except (TypeError, ValueError):
        return value
    return f'+{v}' if v > 0 else str(v)


@register.filter
def stage_label(stage, division):
    """Readable final-phase stage from medals.rank_teams (0 = did not reach the final phase)."""
    from django.db.models import Max, Min
    from django.utils.translation import gettext as _
    if not stage:
        return _("Group stage") if (division.has_groups or division.tournament_type == 'group') else '–'
    if division.final_format == 'league' and division.tournament_type == 'playoff':
        return _("Final phase")
    qs = division.matches.filter(is_third_place=False, bracket_slot__isnull=False)
    if division.tournament_type == 'playoff':
        qs = qs.filter(phase='playoff')
    agg = qs.aggregate(lo=Min('match_round'), hi=Max('match_round'))
    rounds = (agg['hi'] or 0) - (agg['lo'] or 0) + 1
    left = rounds + 1 - int(stage)  # 0 champion, 1 final, 2 semi-final, 3 quarter-final …
    names = {0: _("Champion"), 1: _("Final"), 2: _("Semi-final"), 3: _("Quarter-final")}
    label = names.get(left, _("Round %(n)s") % {'n': int(stage)})
    third = _("3rd place")
    return f"{label} · {third}" if stage != int(stage) else label


@register.filter
def add_minutes(dt, minutes):
    from datetime import timedelta
    try:
        return dt + timedelta(minutes=int(minutes))
    except (TypeError, ValueError):
        return dt


@register.filter
def has_pending(matches):
    return any(getattr(m, 'status', '') == 'pending' for m in matches)


@register.filter
def hm(minutes):
    """205 → '3 h 25 min'"""
    try:
        m = int(minutes)
    except (TypeError, ValueError):
        return '–'
    return f'{m // 60} h {m % 60:02d} min' if m >= 60 else f'{m} min'


@register.filter
def ordinal(n):
    try:
        return _ordinal(n)
    except (TypeError, ValueError):
        return n


@register.filter
def court_tag(match):
    """'COURT 3' tag: where the match is being played, or the court planned in the time schedule."""
    from django.utils.translation import gettext as _
    if not match or not getattr(match, 'court', None):
        return ''
    if match.status == 'in_progress':
        return format_html('<span class="court-tag playing" title="{}">🏸 {} {}</span>',
                           _("Being played on this court"), _("Court"), match.court)
    if match.status == 'pending':
        return format_html('<span class="court-tag" title="{}">{} {}</span>',
                           _("Court planned in the time schedule"), _("Court"), match.court)
    return ''


@register.filter
def podium(match):
    """Podium info of a match (final, semi-final, quarter-final, 3rd place, final round-robin) or None."""
    from ..podium import podium_info
    if match is None:
        return None
    if not hasattr(match, 'podium'):
        match.podium = podium_info(match)
    return match.podium


@register.filter
def podium_badge(match, size=''):
    """Gold badge for matches that can end on the podium ('' for ordinary matches)."""
    info = podium(match)
    if not info:
        return ''
    return format_html('<span class="podium-badge podium-{} {}">{} {} <small>{}</small></span>',
                       info['code'], 'podium-big' if size == 'big' else '',
                       info['icon'], info['label'], info['where'])
