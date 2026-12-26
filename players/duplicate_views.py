"""Players that are probably the same one, to join them or to say that they are different."""
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Count
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST

from .identity import possible_duplicates
from .merge import MergeError, merge_players
from .models import Player


@login_required
def player_duplicates(request):
    pairs = possible_duplicates(request.user)
    pks = {p.pk for a, b, _sure in pairs for p in (a, b)}
    played = dict(Player.objects.filter(pk__in=pks).annotate(n=Count('attendances')).values_list('pk', 'n'))
    for a, b, _sure in pairs:
        a.tournament_count, b.tournament_count = played.get(a.pk, 0), played.get(b.pk, 0)
    return render(request, 'players/player_duplicates.html', {
        'pairs': pairs,
        'players': Player.objects.filter(owner=request.user).order_by('name'),
    })


def _two_players(request):
    return [get_object_or_404(Player, pk=request.POST.get(k) or 0, owner=request.user) for k in ('keep', 'drop')]


@login_required
@require_POST
def player_merge(request):
    keep, drop = _two_players(request)
    dropped = drop.name
    try:
        merge_players(keep, drop)
    except MergeError as e:
        messages.error(request, _("\"%(a)s\" and \"%(b)s\" have not been joined.") % {'a': keep.name, 'b': dropped}
                       + ' ' + str(e))
    else:
        messages.success(request, _("Joined: everything from \"%(b)s\" now belongs to \"%(a)s\".")
                         % {'a': keep.name, 'b': dropped})
    return redirect('player_duplicates')


@login_required
@require_POST
def player_not_same(request):
    a, b = _two_players(request)
    if a != b:
        a.not_same_as.add(b)
        messages.success(request, _("Noted: \"%(a)s\" and \"%(b)s\" are different players.")
                         % {'a': a.name, 'b': b.name})
    return redirect('player_duplicates')
