"""Fixes of December 2026: public names, protected results, bracket labels, corrected results
and check-in / withdrawals per tournament."""
import datetime

from django.test import Client, SimpleTestCase, TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from players.models import Player, Team, short_name

from .court_access import court_path, ensure_key
from .models import Division, Match, Tournament, TournamentDay
from .scheduler import generate_schedule
from .tests import make_user


class Base(TestCase):
    def setUp(self):
        self.user = make_user(username='clubfix')
        self.c = Client()
        self.c.force_login(self.user)
        self.t = self.make_tournament()

    def make_tournament(self, **kwargs):
        t = Tournament.objects.create(name='Hivern', date=timezone.localdate(), division_model='youth',
                                      scoring_model='best_of_5_15', owner=self.user, **kwargs)
        TournamentDay.objects.create(tournament=t, day_number=1, date=t.date,
                                     start_time=datetime.time(0, 5), court_count=3, buffer_minutes=0)
        return t

    def players(self, names, gender='M'):
        return [Player.objects.create(owner=self.user, name=n, gender=gender) for n in names]

    def division(self, players, tournament=None, **kwargs):
        d = Division.objects.create(tournament=tournament or self.t, name='Prova', discipline='single', **kwargs)
        d.teams.set([Team.objects.get_or_create(player1=p, player2=None)[0] for p in players])
        self.c.post(reverse('division_generate_schedule', args=[d.pk]))
        return d

    def result(self, match, winner, **extra):
        match.refresh_from_db()
        score = '15-5, 15-6' if winner.pk == match.team1_id else '5-15, 6-15'
        return self.c.post(reverse('match_record_result', args=[match.pk]),
                           {'score': score, 'winner': winner.pk, **extra})


class ShortNameTest(SimpleTestCase):
    def test_only_the_first_surname(self):
        for full, short in {
            'Pau Garcia Puig': 'Pau Garcia', 'Pau Garcia i Puig': 'Pau Garcia', 'Pau Garcia': 'Pau Garcia',
            'Pau': 'Pau', '': '', 'Garcia Puig, Pau': 'Pau Garcia', 'Oscar de la Fuente Vila': 'Oscar de la Fuente',
            'Youssef El Amrani Benali': 'Youssef El Amrani', "Ona d'Arc Vila": "Ona d'Arc", 'Anna Maria Vila': 'Anna Maria',
        }.items():
            self.assertEqual(short_name(full), short, full)


class PublicNamesTest(Base):
    """The second surname of a player must not be on any page that opens without a user."""
    SECRET = 'Secretíssim'

    def setUp(self):
        super().setUp()
        self.ps = self.players([f'Nom{i} Cognom{i} {self.SECRET}{i}' for i in range(5)])
        self.t.court_access_enabled = True
        self.t.save()
        ensure_key(self.t)

    def pages(self):
        yield reverse('public_tournament', args=[self.t.pk])
        yield reverse('public_schedule', args=[self.t.pk])
        yield from (reverse('public_player', args=[self.t.pk, p.pk]) for p in self.ps)
        yield from (court_path(self.t, n) for n in (1, 2, 3))

    def check(self):
        from django.core.cache import cache
        cache.clear()
        for url in self.pages():
            r = Client().get(url)
            self.assertEqual(r.status_code, 200, url)
            self.assertNotContains(r, self.SECRET, msg_prefix=url)
        r = self.c.get(reverse('tournament_bigscreen', args=[self.t.pk]))
        self.assertNotContains(r, self.SECRET)

    def play_with(self, kind):
        d = self.division(self.ps, tournament_type=kind, group_count=2, advance_count=1)
        self.c.post(reverse('tournament_generate_time_schedule', args=[self.t.pk]), {'force': '1'})
        self.check()
        m = d.matches.filter(status='pending', team1__isnull=False, team2__isnull=False).first()
        self.c.post(reverse('match_start', args=[m.pk]), {'court': '1', 'mark_arrived': '1'})
        m.refresh_from_db()
        self.assertEqual(m.status, 'in_progress')
        self.check()
        self.result(m, m.team1)
        self.check()

    def test_knockout_before_and_after_playing(self):
        self.play_with('tree')

    def test_groups_with_final_before_and_after_playing(self):
        self.play_with('playoff')

    def test_league_before_and_after_playing(self):
        self.play_with('group')

    def test_court_messages(self):
        d = self.division(self.ps, tournament_type='group')
        path = court_path(self.t, 1)
        sig = path.rstrip('/').split('/')[-1]
        m = d.matches.first()
        r = Client().post(reverse('court_start', args=[self.t.pk, 1, sig, m.pk]), follow=True)
        self.assertNotContains(r, self.SECRET)
        r = Client().post(reverse('court_walkover', args=[self.t.pk, 1, sig, m.pk]), {'winner': m.team1_id}, follow=True)
        self.assertNotContains(r, self.SECRET)
        self.assertContains(r, m.team1.public_name)

    def test_club_pages_keep_the_full_name(self):
        self.division(self.ps, tournament_type='group')
        self.c.post(reverse('tournament_generate_time_schedule', args=[self.t.pk]), {'force': '1'})
        for name in ('tournament_schedule', 'tournament_run', 'tournament_reception', 'tournament_detail'):
            self.assertContains(self.c.get(reverse(name, args=[self.t.pk])), self.SECRET)

    def test_custom_public_name_and_backup(self):
        p = self.ps[0]
        self.c.post(reverse('player_edit', args=[p.pk]),
                    {'name': 'Anna Maria Vila Puig', 'display_name': 'Anna Maria Vila', 'gender': 'K'})
        p.refresh_from_db()
        self.assertEqual(p.public_name, 'Anna Maria Vila')
        self.division(self.ps, tournament_type='group')
        self.assertContains(Client().get(reverse('public_tournament', args=[self.t.pk])), 'Anna Maria Vila')
        from .views import tournament_export_data
        exported = {x['name']: x['display_name'] for x in tournament_export_data(self.t)['players']}
        self.assertEqual(exported['Anna Maria Vila Puig'], 'Anna Maria Vila')


class GenerateAgainTest(Base):
    def test_results_are_never_lost_nor_duplicated(self):
        ps = self.players([f'J{i}' for i in range(6)])
        for kind in ('tree', 'playoff', 'groups', 'group'):
            with self.subTest(kind):
                d = self.division(ps, tournament_type=kind, group_count=2, advance_count=1)
                before = set(d.matches.values_list('pk', flat=True))
                self.assertTrue(before)
                self.c.post(reverse('division_generate_schedule', args=[d.pk]))   # nothing played: allowed
                again = set(d.matches.values_list('pk', flat=True))
                self.assertFalse(before & again)
                m = d.matches.filter(status='pending', team1__isnull=False, team2__isnull=False).first()
                self.result(m, m.team1)
                r = self.c.post(reverse('division_generate_schedule', args=[d.pk]), follow=True)
                self.assertEqual(set(d.matches.values_list('pk', flat=True)), again)
                self.assertContains(r, 'already has matches played')
                m.refresh_from_db()
                self.assertEqual(m.winner_id, m.team1_id)


class RebuildLabelsTest(Base):
    FORMATS = [
        dict(advance_count=2),
        dict(advance_count=3),                                            # byes
        dict(advance_count=1, third_place_match=True),                    # 3rd v 4th without semi-finals
        dict(qualify_mode='total', final_qualifiers=4, third_place_match=True),
        dict(qualify_mode='total', final_qualifiers=4, final_format='league'),
        dict(final_split='gender', final_qualifiers=4, third_place_match=True),
        dict(final_split='gender', section_qualifiers={'M': 4, 'K': 2}, third_place_match=True),
    ]

    def rebuild(self):
        return self.c.post(reverse('tournament_rebuild_playoff_labels', args=[self.t.pk]), follow=True)

    def labels(self, d):
        return dict(d.matches.filter(phase='playoff').values_list('pk', 'bracket_label'))

    def test_keeps_good_labels_and_repairs_broken_ones(self):
        ps = self.players([f'M{i}' for i in range(5)]) + self.players([f'K{i}' for i in range(5)], 'K')
        for fmt in self.FORMATS:
            with self.subTest(fmt):
                self.t.divisions.all().delete()
                d = self.division(ps, tournament_type='playoff', group_count=2, **fmt)
                good = self.labels(d)
                self.assertTrue(good)
                self.rebuild()
                self.assertEqual(self.labels(d), good)
                d.matches.filter(phase='playoff').update(bracket_label='V-kamp #? vs V-kamp #?')
                self.rebuild()
                self.assertEqual(self.labels(d), good)

    def test_finals_with_players_are_not_touched(self):
        ps = self.players([f'M{i}' for i in range(4)]) + self.players([f'K{i}' for i in range(4)], 'K')
        d = self.division(ps, tournament_type='playoff', group_count=2, final_split='gender', final_qualifiers=4)
        for m in d.matches.filter(phase='group'):
            self.result(m, m.team1)
        fields = ('pk', 'team1', 'team2', 'bracket_label', 'status')
        before = list(d.matches.order_by('pk').values_list(*fields))
        self.rebuild()
        self.assertEqual(list(d.matches.order_by('pk').values_list(*fields)), before)
        for m in d.matches.filter(phase='playoff', match_round=d.matches.filter(phase='playoff').order_by('match_round')[0].match_round):
            self.assertEqual({m.team1.player1.gender, m.team2.player1.gender}, {m.final_section})

    def test_format_that_does_not_match_is_left_alone(self):
        d = self.division(self.players([f'M{i}' for i in range(8)]), tournament_type='playoff', group_count=2)
        good = self.labels(d)
        Division.objects.filter(pk=d.pk).update(advance_count=1)
        r = self.rebuild()
        self.assertEqual(self.labels(d), good)
        self.assertContains(r, 'were not changed')


class CorrectKnockoutTest(Base):
    def setUp(self):
        super().setUp()
        self.d = self.division(self.players([f'J{i}' for i in range(8)]), tournament_type='tree', third_place_match=True)
        self.quarters = list(self.d.matches.filter(match_round=1).order_by('bracket_slot'))
        self.semis = list(self.d.matches.filter(match_round=2).order_by('bracket_slot'))
        self.final = self.d.matches.get(match_round=3, is_third_place=False)
        self.third = self.d.matches.get(is_third_place=True)

    def refresh(self):
        for m in (*self.quarters, *self.semis, self.final, self.third):
            m.refresh_from_db()

    def play(self, *matches):
        for m in matches:
            m.refresh_from_db()
            self.result(m, m.team1)
        self.refresh()

    def test_third_place_label(self):
        self.assertEqual(self.third.bracket_label, 'Loser SF1 vs Loser SF2')
        self.c.post(reverse('tournament_renumber_by_schedule', args=[self.t.pk]))
        self.refresh()
        self.assertEqual(self.third.bracket_label, 'Loser SF1 vs Loser SF2')
        self.assertIn('V-kamp #', self.final.bracket_label)
        self.assertNotIn('?', self.final.bracket_label)

    def test_next_match_not_started_gets_the_right_player(self):
        self.play(*self.quarters[:2])
        q = self.quarters[0]
        r = self.c.get(reverse('match_record_result', args=[q.pk]))
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.result(q, q.team2).status_code, 302)
        self.refresh()
        self.assertEqual(self.semis[0].team1, q.team2)
        self.assertEqual(self.semis[0].team2, self.quarters[1].team1)

    def test_same_winner_changes_nothing_else(self):
        self.play(*self.quarters, *self.semis, self.final)
        q = self.quarters[0]
        r = self.c.post(reverse('match_record_result', args=[q.pk]), {'score': '15-1, 15-2', 'winner': q.team1_id})
        self.assertEqual(r.status_code, 302)
        self.refresh()
        self.assertEqual((q.score, self.final.status), ('15-1, 15-2', 'completed'))

    def test_played_matches_need_confirmation_and_are_played_again(self):
        self.play(*self.quarters, *self.semis, self.final, self.third)
        q, semi = self.quarters[0], self.semis[0]
        other_finalist = self.final.team2
        r = self.result(q, q.team2)
        self.assertEqual(r.status_code, 200)
        self.assertEqual({m['pk'] for m in r.context['affected']}, {semi.pk, self.final.pk, self.third.pk})
        self.assertContains(r, 'name="confirm_replay"')
        self.refresh()
        self.assertEqual((q.winner, semi.status, self.final.status), (q.team1, 'completed', 'completed'))
        # confirming only some of them is not enough
        self.assertEqual(self.result(q, q.team2, confirm_replay=str(semi.pk)).status_code, 200)
        ids = ','.join(str(m['pk']) for m in r.context['affected'])
        self.assertEqual(self.result(q, q.team2, confirm_replay=ids).status_code, 302)
        self.refresh()
        self.assertEqual((q.winner, semi.team1, semi.status, semi.score, semi.winner),
                         (q.team2, q.team2, 'pending', None, None))
        for m in (self.final, self.third):
            self.assertEqual((m.status, m.team1, m.winner, m.finished_at), ('pending', None, None, None))
            self.assertTrue(m.bracket_label)
        self.assertEqual(self.final.team2, other_finalist)
        # pages work with a half-known final, and the result page does not break
        for name in ('tournament_run', 'tournament_detail', 'tournament_bigscreen', 'public_tournament'):
            self.assertEqual(self.c.get(reverse(name, args=[self.t.pk])).status_code, 200, name)
        for name in ('match_record_result', 'match_walkover'):
            self.assertEqual(self.c.get(reverse(name, args=[self.final.pk])).status_code, 302)
        # and the tournament can be finished again
        self.play(semi, self.final, self.third)
        self.assertEqual((self.final.team1, self.final.winner), (q.team2, q.team2))

    def test_correcting_does_not_make_the_players_rest_again(self):
        q = self.quarters[0]
        self.play(q)
        self.assertTrue(Player.objects.filter(rest_until__isnull=False).exists())
        Player.objects.update(rest_until=None)
        self.result(q, q.team2)
        self.assertFalse(Player.objects.filter(rest_until__isnull=False).exists())

    def test_correcting_a_semifinal_changes_final_and_third_place(self):
        self.play(*self.quarters, *self.semis)
        s = self.semis[1]
        self.result(s, s.team2)
        self.refresh()
        self.assertEqual((self.final.team2, self.third.team2), (s.team2, s.team1))

    def test_player_put_by_hand_is_kept(self):
        self.play(*self.quarters)
        semi, hand = self.semis[0], self.quarters[3].team2
        self.c.post(reverse('match_bracket_override', args=[semi.pk]), {'team1': hand.pk})
        q = self.quarters[0]
        r = self.c.post(reverse('match_record_result', args=[q.pk]),
                        {'score': '5-15, 5-15', 'winner': q.team2_id}, follow=True)
        self.refresh()
        self.assertEqual(semi.team1, hand)
        self.assertContains(r, 'put by hand')

    def test_correction_with_walkover(self):
        self.play(*self.quarters, *self.semis)
        q = self.quarters[0]
        url = reverse('match_walkover', args=[q.pk])
        r = self.c.post(url, {'winner': q.team2_id})
        self.assertEqual([m['pk'] for m in r.context['affected']], [self.semis[0].pk])
        self.c.post(url, {'winner': q.team2_id, 'confirm_replay': str(self.semis[0].pk)})
        self.refresh()
        self.assertEqual((q.walkover, q.winner, self.semis[0].team1), (True, q.team2, q.team2))
        self.result(q, q.team2)
        q.refresh_from_db()
        self.assertFalse(q.walkover)

    def test_result_without_score_is_an_error(self):
        q = self.quarters[0]
        r = self.c.post(reverse('match_record_result', args=[q.pk]), {'score': '', 'winner': q.team1_id})
        self.assertEqual(r.status_code, 200)
        q.refresh_from_db()
        self.assertEqual(q.status, 'pending')

    def test_season_medals_follow_the_correction(self):
        from .stats import medal_map
        self.play(*self.quarters, *self.semis, self.final, self.third)
        gold = lambda: [pk for pk, ms in medal_map(self.t).items() if ms[0]['medal'] == 'gold']
        self.assertEqual(gold(), [self.final.team1.player1_id])
        self.result(self.final, self.final.team2)
        self.assertEqual(gold(), [self.final.team2.player1_id])


class CorrectGroupTest(Base):
    """8 or 6 players in 2 groups; inside a group the first name always wins."""

    def build(self, n=8, genders=False, **fmt):
        ps = self.players([f'J{i}' for i in range(n)])
        if genders:
            Player.objects.filter(pk__in=[p.pk for p in ps[::2]]).update(gender='K')
        d = self.division(ps, tournament_type='playoff', group_count=2, **fmt)
        self.play(d, 'group')
        return d

    def play(self, d, phase):
        for _i in range(6):
            for m in d.matches.filter(phase=phase, status='pending', team1__isnull=False, team2__isnull=False):
                m.refresh_from_db()
                self.result(m, min((m.team1, m.team2), key=lambda t: t.name))

    def rows(self, d, group=1):
        from .standings import compute_group_standings
        return [r['team'] for r in dict(compute_group_standings(d))[group]]

    def swap_first_two(self, d, group=1, **extra):
        """Correct the match between 1st and 2nd (and give the 2nd one more win if needed)."""
        a, b = self.rows(d, group)[:2]
        m = d.matches.get(phase='group', team1__in=[a, b], team2__in=[a, b])
        r = self.result(m, b, **extra)
        return a, b, r

    def check_consistent(self, d):
        """Every first-round match has the players that a tournament without mistakes would have."""
        from .final_phase import _resolve, _token_map, original_labels
        tmap = _token_map(d)
        labels, unknown = original_labels(d)
        self.assertFalse(unknown)
        for m in d.matches.filter(phase='playoff'):
            label = labels[m.pk]
            if ' vs ' in label and ('Nr.' in label or 'Top.' in label):
                expected = {_resolve(tmap, m.final_section, t) for t in label.split(' vs ')}
                self.assertEqual({m.team1, m.team2}, expected, label)

    def test_pending_final_phase_is_updated(self):
        for fmt in (dict(advance_count=1), dict(advance_count=2), dict(qualify_mode='total', final_qualifiers=4),
                    dict(final_split='gender', final_qualifiers=2, genders=True)):
            with self.subTest(fmt):
                self.t.divisions.all().delete()
                d = self.build(**fmt)
                self.check_consistent(d)
                a, b, r = self.swap_first_two(d)
                self.assertEqual(r.status_code, 302)
                self.assertEqual(self.rows(d)[0], b)
                self.check_consistent(d)

    def test_played_final_needs_confirmation(self):
        d = self.build(advance_count=1)
        self.play(d, 'playoff')
        final = d.matches.get(phase='playoff')
        a, b, r = self.swap_first_two(d)
        self.assertEqual([m['pk'] for m in r.context['affected']], [final.pk])
        self.assertEqual(self.rows(d)[0], a)
        self.swap_first_two(d, confirm_replay=str(final.pk))
        final.refresh_from_db()
        self.assertEqual((final.status, final.team1, final.winner), ('pending', b, None))
        self.check_consistent(d)

    def test_bye_in_the_final_phase(self):
        d = self.build(n=6, advance_count=3)   # 6 qualified: the two winners rest in the first round
        self.play(d, 'playoff')
        a, b, r = self.swap_first_two(d)
        self.assertEqual(r.status_code, 200)
        ids = ','.join(str(m['pk']) for m in r.context['affected'])
        self.swap_first_two(d, confirm_replay=ids)
        byes = {m.team1 for m in d.matches.filter(phase='playoff', score='Bye')}
        self.assertEqual(byes, {self.rows(d, 1)[0], self.rows(d, 2)[0]})
        self.play(d, 'playoff')
        self.assertFalse(d.matches.filter(status='pending').exists())

    def test_final_league_only_replaces_who_drops_out(self):
        d = self.build(advance_count=1, final_format='league')
        self.play(d, 'playoff')
        a, b, r = self.swap_first_two(d)
        self.assertEqual(len(r.context['affected']), 1)
        self.t.divisions.all().delete()
        d = self.build(advance_count=2, final_format='league')
        self.play(d, 'playoff')
        a, b, r = self.swap_first_two(d)    # both still qualify: nothing to play again
        self.assertEqual(r.status_code, 302)
        self.assertFalse(d.matches.filter(status='pending').exists())


class AttendanceTest(Base):
    def setUp(self):
        super().setUp()
        self.ps = self.players(['Anna', 'Bru', 'Carla', 'Dani'])
        self.d = self.division(self.ps, tournament_type='group')

    def arrived(self, player, tournament=None, **kwargs):
        t = tournament or self.t
        return self.c.post(reverse('tournament_player_arrived', args=[t.pk, player.pk]), **kwargs)

    def test_withdrawal_and_arrival_stay_in_their_tournament(self):
        anna, bru = self.ps[:2]
        self.arrived(bru)
        self.c.post(reverse('tournament_player_withdraw', args=[self.t.pk, anna.pk]))
        self.assertEqual(self.d.matches.filter(walkover=True).count(), 3)
        t2 = self.make_tournament()
        d2 = self.division(self.ps, tournament=t2, tournament_type='group')
        r = self.c.get(reverse('tournament_reception', args=[t2.pk]))
        self.assertEqual((r.context['present'], r.context['absent'], r.context['withdrawn']), (0, 4, 0))
        m = d2.matches.exclude(team1__player1=anna).exclude(team2__player1=anna).first()
        self.result(m, m.team1)
        self.assertFalse(d2.matches.filter(walkover=True).exists())
        # the first tournament keeps its own
        r = self.c.get(reverse('tournament_reception', args=[self.t.pk]))
        self.assertEqual((r.context['present'], r.context['absent'], r.context['withdrawn']), (1, 2, 1))
        from .final_views import tournament_summary
        self.assertEqual((tournament_summary(self.t)['withdrawn'], tournament_summary(t2)['withdrawn']), (1, 0))
        # withdrawing from the second one does not touch the first one
        self.c.post(reverse('tournament_player_withdraw', args=[t2.pk, bru.pk]))
        self.assertEqual(self.d.matches.filter(walkover=True).count(), 3)

    def test_check_in_button(self):
        anna = self.ps[0]
        r = self.arrived(anna, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertEqual(r.json(), {'ok': True, 'has_arrived': True})
        self.assertContains(self.c.get(reverse('tournament_run', args=[self.t.pk])), 'arrival-bullet arrived')
        r = self.arrived(anna, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertEqual(r.json(), {'ok': True, 'has_arrived': False})
        self.assertRedirects(self.arrived(anna), reverse('tournament_reception', args=[self.t.pk]))
        self.assertEqual(self.c.get(reverse('tournament_player_arrived', args=[self.t.pk, anna.pk])).status_code, 405)

    def test_only_the_owner(self):
        self.c.force_login(make_user(username='altreclub'))
        self.assertEqual(self.arrived(self.ps[0]).status_code, 404)

    def test_backup_keeps_it(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        from .attendance import states
        self.arrived(self.ps[1])
        self.c.post(reverse('tournament_player_withdraw', args=[self.t.pk, self.ps[0].pk]))
        data = self.c.get(reverse('tournament_export', args=[self.t.pk])).content
        self.c.post(reverse('tournament_import'), {'backup_file': SimpleUploadedFile('c.json', data)})
        copy = Tournament.objects.exclude(pk=self.t.pk).get()
        self.assertEqual(states(copy), ({self.ps[1].pk}, {self.ps[0].pk}))


class AttendanceMigrationTest(TransactionTestCase):
    """The marks stored in the player go to the last tournament they have played."""

    def test_forwards_and_backwards(self):
        from django.db import connection
        from django.db.migrations.executor import MigrationExecutor
        latest = MigrationExecutor(connection).loader.graph.leaf_nodes()
        old = [('players', '0019_player_display_name'), ('tournaments', '0035_demo_tournament')]
        ex = MigrationExecutor(connection)
        ex.migrate(old)
        try:
            apps = ex.loader.project_state(old).apps
            P, T = apps.get_model('players', 'Player'), apps.get_model('tournaments', 'Tournament')
            Team_, D = apps.get_model('players', 'Team'), apps.get_model('tournaments', 'Division')
            today = timezone.localdate()
            ts = [T.objects.create(name=str(n), date=today + datetime.timedelta(days=n), division_model='youth')
                  for n in (-60, -10, 30)]
            anna = P.objects.create(name='Anna', withdrawn=True)
            bru = P.objects.create(name='Bru', has_arrived=True)
            P.objects.create(name='Sense torneig', withdrawn=True)
            for t in ts:
                D.objects.create(tournament=t, name='A').teams.set(
                    [Team_.objects.get_or_create(player1=p, name=p.name)[0] for p in (anna, bru)])
            ex = MigrationExecutor(connection)
            ex.migrate(latest)
            from .models import Attendance
            marked = Attendance.objects.exclude(arrived=False, withdrawn=False)  # the others only have the school then
            self.assertEqual(sorted(marked.values_list('tournament_id', 'player_id', 'arrived', 'withdrawn')),
                             sorted([(ts[1].pk, anna.pk, False, True), (ts[1].pk, bru.pk, True, False)]))
            ex = MigrationExecutor(connection)
            ex.migrate(old)
            self.assertEqual(list(P.objects.order_by('name').values_list('name', 'has_arrived', 'withdrawn')),
                             [('Anna', False, True), ('Bru', True, False), ('Sense torneig', False, False)])
        finally:
            MigrationExecutor(connection).migrate(latest)
