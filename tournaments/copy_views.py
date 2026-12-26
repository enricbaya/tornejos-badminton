"""Create a tournament with the same set-up as another one: days, courts, times, categories and formats.

Players, matches and results are never copied.
"""
from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy

from .models import Division, Tournament, TournamentDay

# Everything is copied except what belongs to that tournament only.
_OWN = {
    Tournament: {'id', 'name', 'date', 'schedule_locked', 'registration_open', 'is_demo', 'court_access_key',
                 'court_access_enabled'},
    TournamentDay: {'id', 'tournament', 'date'},
    Division: {'id', 'tournament', 'group_day', 'playoff_day'},
}


def _values(obj):
    return {f.name: getattr(obj, f.name) for f in obj._meta.concrete_fields if f.name not in _OWN[type(obj)]}


class CopyForm(forms.Form):
    name = forms.CharField(max_length=200, label=gettext_lazy("Name"))
    date = forms.DateField(label=gettext_lazy("Date"), widget=forms.DateInput(attrs={'type': 'date'}, format='%Y-%m-%d'))


@transaction.atomic
def copy_tournament(source, name, date):
    new = Tournament.objects.create(name=name, date=date, **_values(source))
    days = {}
    source_days = list(source.days.order_by('date', 'day_number'))
    for day in source_days:
        days[day.pk] = TournamentDay.objects.create(
            tournament=new, date=date + (day.date - source_days[0].date), **_values(day))
    for d in source.divisions.order_by('pk'):
        Division.objects.create(tournament=new, group_day=days.get(d.group_day_id),
                                playoff_day=days.get(d.playoff_day_id), **_values(d))
    return new


@login_required
def tournament_copy(request, pk):
    source = get_object_or_404(Tournament, pk=pk, owner=request.user)
    form = CopyForm(request.POST or None, initial={'name': source.name})
    if request.method == 'POST' and form.is_valid():
        new = copy_tournament(source, form.cleaned_data['name'], form.cleaned_data['date'])
        messages.success(request, _("Tournament \"%(name)s\" has been created.") % {'name': new.name}
                         + ' ' + _("Now upload the list of players."))
        return redirect('roster_upload', pk=new.pk)
    return render(request, 'tournaments/tournament_copy.html', {'form': form, 'source': source})
