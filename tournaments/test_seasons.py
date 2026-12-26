"""From one tournament to the next: recognising players, the Excel list of the sports council,
the school and age group of every tournament, the overall result and copying a tournament."""
import datetime
import io

import openpyxl
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase
from django.urls import reverse

from players.groups import match_group, split_group
from players.identity import DOUBT, NEW, SAME, PlayerIndex, name_key, possible_duplicates
from players.merge import MergeError, merge_players
from players.models import DivisionCategory, Player, Team
from players.roster import Person, read_people, save_person

from .attendance import sync_player, update
from .models import Attendance, Division, DivisionSeed, Match, MedalOverride, Registration, Tournament, TournamentDay
from .scheduler import generate_schedule
from .tests import make_user

THIS_YEAR = datetime.date.today().year


def xlsx(*sheets, name='inscrits.xlsx'):
    """sheets: (title, rows)"""
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    for title, rows in sheets:
        ws = wb.create_sheet(title)
        for row in rows:
            ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    return SimpleUploadedFile(name, buf.getvalue())


class Base(TestCase):
    def setUp(self):
        self.user = make_user(username='clubseasons')
        self.user.profile.tier = 'unlimited'
        self.user.profile.save()
        self.c = Client()
        self.c.force_login(self.user)
        for g in ('Benjamí F', 'Benjamí M', 'Aleví F', 'Aleví M'):
            DivisionCategory.objects.create(owner=self.user, name=g)

    def player(self, name, gender='M', **kw):
        return Player.objects.create(owner=self.user, name=name, gender=gender, **kw)

    def tournament(self, name='T', date=datetime.date(2026, 10, 3), **kw):
        t = Tournament.objects.create(name=name, date=date, division_model='youth', owner=self.user,
                                      scoring_model='best_of_5_15', **kw)
        TournamentDay.objects.create(tournament=t, day_number=1, date=date, start_time=datetime.time(9, 0),
                                     court_count=3, buffer_minutes=0)
        return t

    def team(self, player):
        return (Team.objects.filter(player1=player, player2__isnull=True).first()
                or Team.objects.create(player1=player))

    def league(self, tournament, players, name='Aleví', play=True, **kw):
        """A league that always ends in the order of ``players``."""
        kw = {'discipline': 'single', 'tournament_type': 'group', 'bronze_count': 1, **kw}
        d = Division.objects.create(tournament=tournament, name=name, **kw)
        d.teams.set([self.team(p) for p in players])
        generate_schedule(d)
        if play:
            order = {self.team(p).pk: i for i, p in enumerate(players)}
            for m in d.matches.all():
                first = order[m.team1_id] < order[m.team2_id]
                m.winner, m.score, m.status = (m.team1, '15-5, 15-5', 'completed') if first else (
                    m.team2, '5-15, 5-15', 'completed')
                m.save()
        return d


class IdentityTest(Base):
    def match(self, name, gender='M', birth_year=None, school=''):
        return PlayerIndex(self.user).match(Person(name=name, gender=gender, birth_year=birth_year, school=school))[0]

    def test_same_name_written_in_other_ways(self):
        self.player('Núria García i Puig-Gal·la', 'K')
        for name in ('NURIA GARCIA PUIG GALLA', 'García Puig-Gal·la, Núria', ' núria  garcia puig  galla '):
            self.assertEqual(self.match(name, 'K'), SAME, name)

    def test_doubts_and_new_ones(self):
        self.player('Pau Garcia Puig', birth_year=2015, school='Escola Pia')
        self.assertEqual(self.match('Pau Garcia Puig', birth_year=2015, school='Una altra'), SAME)
        self.assertEqual(self.match('Pau Garcia'), DOUBT)
        self.assertEqual(self.match('Garcia Puig Pau'), DOUBT)
        self.assertEqual(self.match('Pau Garcia Puig', birth_year=2012), DOUBT)
        self.assertEqual(self.match('Pau Garcia Puig', 'K'), DOUBT)
        self.assertEqual(self.match('Pau Garsia Puig'), DOUBT)
        self.assertEqual(self.match('Pol Garcia Puig'), NEW)
        self.assertEqual(self.match('Pau Garcia', birth_year=2009), NEW)

    def test_one_surname_and_another_school_is_a_doubt(self):
        self.player('Pau Garcia', school='Escola Pia')
        self.assertEqual(self.match('Pau Garcia', school='escola pia'), SAME)
        self.assertEqual(self.match('Pau Garcia', school='Maristes'), DOUBT)

    def test_players_of_another_club_are_not_seen(self):
        Player.objects.create(owner=make_user(username='other'), name='Pau Garcia', gender='M')
        self.assertEqual(self.match('Pau Garcia'), NEW)

    def test_groups_with_the_gender_in_their_name(self):
        valid = ['Benjamí F', 'Benjamí M', 'Prebenjamí F', 'Aleví F', 'Aleví M', 'Sènior']
        self.assertEqual(split_group('Aleví F'), ('Aleví', 'K'))
        self.assertEqual(split_group('Cadet masculí'), ('Cadet', 'M'))
        self.assertEqual(split_group('Sènior'), ('Sènior', ''))
        self.assertEqual(split_group('M'), ('M', ''))
        self.assertEqual(match_group('ALEVI', 'K', valid), 'Aleví F')
        self.assertEqual(match_group('Alevín', 'M', valid), 'Aleví M')
        self.assertEqual(match_group('Aleví Femení', 'K', valid), 'Aleví F')
        self.assertEqual(match_group('Pre-benjamí', 'K', valid), 'Prebenjamí F')
        self.assertEqual(match_group('Benjamín', 'K', valid), 'Benjamí F')
        self.assertEqual(match_group('senior', 'K', valid), 'Sènior')
        self.assertEqual(match_group('Infantil', 'K', valid), '')


class MergeTest(Base):
    def test_everything_goes_to_the_one_that_stays(self):
        a = self.player('Pau Garcia Puig', division='Aleví M')
        b = self.player('Pau Garcia', school='Escola Pia', birth_year=2015)
        rivals = [self.player(n) for n in ('Jan Soler Vidal', 'Nil Roca Mas')]
        t1, t2 = self.tournament('T1'), self.tournament('T2', datetime.date(2027, 1, 16))
        self.league(t1, [a] + rivals)
        d2 = self.league(t2, [b] + rivals)
        doubles = Division.objects.create(tournament=t2, name='Dobles', discipline='double')
        pair = Team.objects.create(player1=rivals[0], player2=b, pair_type='double')
        doubles.teams.add(pair)
        old = self.team(b)
        DivisionSeed.objects.create(division=d2, team=old, seed_number=1)
        MedalOverride.objects.create(division=d2, medal='gold', team=old)
        Registration.objects.create(tournament=t2, name='Pau Garcia', gender='M', player=b)
        update(t2, b, arrived=True)

        from .season_results import season_results
        before = season_results(self.user, [t1, t2])
        self.assertEqual(sum(r['gold'] for g in before for r in g['rows'] if r['player'].name.startswith('Pau')), 2)
        merge_players(a, b)

        self.assertFalse(Player.objects.filter(pk=b.pk).exists())
        a.refresh_from_db()
        self.assertEqual((a.name, a.school, a.birth_year, a.division), ('Pau Garcia Puig', 'Escola Pia', 2015, 'Aleví M'))
        self.assertEqual(Team.objects.filter(player1=a, player2__isnull=True).count(), 1)
        self.assertEqual(d2.teams.count(), 3)
        self.assertEqual(Match.objects.filter(winner=self.team(a)).count(), 4)
        self.assertEqual(DivisionSeed.objects.get().team, self.team(a))
        self.assertEqual(MedalOverride.objects.get().team, self.team(a))
        self.assertEqual(Registration.objects.get().player, a)
        pair.refresh_from_db()
        self.assertEqual((pair.player2, pair.name), (a, 'Jan Soler Vidal & Pau Garcia Puig'))
        self.assertTrue(Attendance.objects.get(tournament=t2, player=a).arrived)
        rows = [r for g in season_results(self.user, [t1, t2]) for r in g['rows'] if r['player'].pk == a.pk]
        self.assertEqual([(r['gold'], r['won'], r['entered']) for r in rows], [(2, 4, 2)])

    def test_every_relation_is_known(self):
        """A new relation to players or teams must be added to merge.py, or results would be lost."""
        self.assertEqual({r.get_accessor_name() for r in Player._meta.related_objects if r.get_accessor_name()},
                         {'team_player1', 'team_player2', 'attendances', 'registrations',
                          'player1_matches', 'player2_matches'})
        self.assertEqual({r.get_accessor_name() for r in Team._meta.related_objects},
                         {'divisions', 'team1_matches', 'team2_matches', 'won_matches', 'division_seeds', 'medal_overrides'})

    def test_rivals_and_partners_cannot_be_the_same(self):
        a, b, c = self.player('Pau Garcia Puig'), self.player('Pau Garcia'), self.player('Jan Soler')
        self.league(self.tournament(), [a, b, c])
        with self.assertRaises(MergeError):
            merge_players(a, b)
        d, e = self.player('Nil Roca Mas'), self.player('Nil Roca')
        Team.objects.create(player1=d, player2=e, pair_type='double')
        with self.assertRaises(MergeError):
            merge_players(d, e)
        self.assertEqual(Player.objects.filter(owner=self.user).count(), 5)
        self.assertEqual(Match.objects.filter(status='completed').count(), 3)

    def test_page_joins_or_separates(self):
        a, b = self.player('Pau Garcia Puig'), self.player('Pau García Puig')
        c, d = self.player('Jan Soler Vidal'), self.player('Jan Soler')
        self.assertEqual([x[2] for x in possible_duplicates(self.user)], [True, False])
        r = self.c.get(reverse('player_duplicates'))
        self.assertContains(r, 'Pau García Puig')
        self.c.post(reverse('player_merge'), {'keep': b.pk, 'drop': a.pk})
        self.c.post(reverse('player_not_same'), {'keep': c.pk, 'drop': d.pk})
        self.assertEqual(possible_duplicates(self.user), [])
        self.assertEqual(Player.objects.filter(owner=self.user).count(), 3)

    def test_only_own_players(self):
        other = Player.objects.create(owner=make_user(username='other'), name='Pau Garcia', gender='M')
        mine = self.player('Pau Garcia')
        r = self.c.post(reverse('player_merge'), {'keep': mine.pk, 'drop': other.pk})
        self.assertEqual(r.status_code, 404)
        self.assertTrue(Player.objects.filter(pk=other.pk).exists())


class ReadExcelTest(Base):
    def test_titles_below_and_name_in_three_columns(self):
        people, errors = read_people(xlsx(('Full1', [
            ['Consell Esportiu'], [], ['Núm.', 'Nom', 'Primer cognom', 'Segon cognom', 'Sexe', 'Data naixement', 'Categoria', 'Centre'],
            [1, 'ANNA', 'DE LA FUENTE', 'PUIG', 'Femení', datetime.datetime(2015, 5, 3), 'Aleví', 'Escola Pia'],
            [2, 'Pau', 'Garcia', None, 'M', '12/11/2016', 'Aleví', None],
            [None, None, None, None, None, None, None, None]])))
        self.assertEqual(errors, [])
        self.assertEqual([(p.name, p.gender, p.birth_year, p.division, p.school) for p in people],
                         [('Anna de la Fuente Puig', 'K', 2015, 'Aleví', 'Escola Pia'),
                          ('Pau Garcia', 'M', 2016, 'Aleví', '')])

    def test_one_sheet_per_category_and_gender_in_the_category(self):
        people, _e = read_people(xlsx(
            ('Aleví femení', [['Cognoms i nom'], ['x']]),  # one title only: not a list
            ('Benjamí masculí', [['Nom i cognoms', 'Escola'], ['Garcia Puig, Pau', 'A']]),
            ('Aleví F', [['Cognoms i nom', 'Escola'], ['de la Fuente Puig Anna Maria', 'B']])))
        self.assertEqual([(p.name, p.gender, p.division) for p in people],
                         [('Pau Garcia Puig', 'M', 'Benjamí masculí'), ('Anna Maria de la Fuente Puig', 'K', 'Aleví F')])

    def test_wrong_rows_are_listed(self):
        people, errors = read_people(xlsx(('F', [
            ['Nom', 'Sexe', 'Any de naixement'], ['Pau', '?', 2015], ['Jan', 'M', 'ahir'], [None, 'M', 2014]])))
        self.assertEqual([(p.name, p.birth_year) for p in people], [('Jan', None)])
        self.assertEqual(len(errors), 3)

    def test_second_upload_does_not_repeat_anybody(self):
        rows = [['Nom', 'Sexe', 'Any de naixement', 'Escola'], ['Anna Puig Mas', 'F', 2015, 'A'], ['Pau Roca Vila', 'M', '', 'A']]
        self.c.post(reverse('player_upload'), {'excel_file': xlsx(('F', rows))})
        rows[1] = ['PUIG MAS, ANNA', 'F', 2015, 'B']
        self.c.post(reverse('player_upload'), {'excel_file': xlsx(('F', rows))})
        self.assertEqual(Player.objects.count(), 2)
        self.assertEqual(Player.objects.get(gender='K').school, 'B')


class RosterTest(Base):
    HEAD = ['Nom i cognoms', 'Sexe', 'Any naixement', 'Categoria', 'Escola']

    def upload(self, t, *rows):
        r = self.c.post(reverse('roster_upload', args=[t.pk]), {'excel_file': xlsx(('Inscrits', [self.HEAD, *rows]))})
        self.assertRedirects(r, reverse('roster_review', args=[t.pk]), fetch_redirect_response=False)
        return self.c.get(reverse('roster_review', args=[t.pk]))

    def confirm(self, t, r, **data):
        for g in r.context['groups']:
            data.setdefault(f"group_{g['n']}", str(g['division'].pk) if g['division'] else 'new')
        return self.c.post(reverse('roster_review', args=[t.pk]), data, follow=True)

    def test_whole_flow(self):
        known = self.player('Anna Puig Mas', 'K', division='Benjamí F', school='Escola A')
        similar = self.player('Pau Garcia', division='Aleví M')
        t = self.tournament(date=datetime.date(THIS_YEAR + 1, 1, 16))
        alevi = Division.objects.create(tournament=t, name='Aleví M', discipline='single')
        r = self.upload(t, ['PUIG MAS, ANNA', 'F', 2015, 'Aleví', 'escola a'], ['Pau Garcia Puig', 'M', 2015, 'Aleví', 'B'],
                        ['Jan Soler Vidal', 'M', 2015, 'Aleví', ''], ['Jan Soler Vidal', 'M', 2015, 'Aleví', ''],
                        ['Ona Vila Roig', 'F', 2010, 'Cadet', 'B'])
        self.assertEqual((r.context['known_count'], r.context['new_count'], len(r.context['doubts']),
                          len(r.context['repeated'])), (1, 2, 1, 1))
        self.assertEqual(Player.objects.count(), 2)  # nothing saved yet
        self.assertEqual([(g['name'], g['unknown']) for g in r.context['groups']],
                         [('Aleví F', False), ('Aleví M', False), ('Cadet', True)])
        doubt = r.context['doubts'][0]
        self.confirm(t, r)  # without saying who the doubtful one is
        self.assertEqual(Player.objects.count(), 2)
        self.confirm(t, r, **{f"who_{doubt['n']}": str(similar.pk)})
        self.assertEqual(Player.objects.count(), 4)
        self.assertEqual({x.name for x in t.divisions.all()}, {'Aleví F', 'Aleví M', 'Cadet'})
        self.assertEqual({x.player1.name for x in alevi.teams.all()}, {'Pau Garcia', 'Jan Soler Vidal'})
        known.refresh_from_db()
        self.assertEqual((known.division, known.school, known.birth_year), ('Aleví F', 'Escola A', 2015))
        self.assertTrue(DivisionCategory.objects.filter(owner=self.user, name='Cadet').exists())
        self.assertNotIn('roster', self.c.session)

    def test_boys_and_girls_together_get_their_own_medals(self):
        t = self.tournament()
        r = self.upload(t, ['Anna Puig Mas', 'F', '', 'Aleví', ''], ['Pau Roca Vila', 'M', '', 'Aleví', ''])
        self.confirm(t, r, group_0='both', group_1='both')
        d = t.divisions.get()
        self.assertEqual((d.name, d.teams.count(), d.medals_by_age_group), ('Aleví', 2, True))

    def test_corrected_list_moves_players_unless_already_drawn(self):
        t = self.tournament()
        r = self.upload(t, ['Anna Puig Mas', 'F', '', 'Benjamí', ''], ['Ona Vila Roig', 'F', '', 'Benjamí', ''])
        self.confirm(t, r)
        r = self.upload(t, ['Anna Puig Mas', 'F', '', 'Aleví', ''])
        self.assertEqual([p.name for p in r.context['missing']], ['Ona Vila Roig'])
        self.confirm(t, r)
        count = {d.name: d.teams.count() for d in t.divisions.all()}
        self.assertEqual(count, {'Benjamí F': 1, 'Aleví F': 1})
        d = t.divisions.get(name='Aleví F')
        d.teams.add(self.team(self.player('Mar Pons Rius', 'K')))
        generate_schedule(d)
        r = self.upload(t, ['Anna Puig Mas', 'F', '', 'Benjamí', ''])
        self.confirm(t, r)
        self.assertEqual(d.teams.count(), 2)

    def test_an_old_tournament_does_not_change_the_current_data(self):
        p = self.player('Anna Puig Mas', 'K', division='Aleví F', school='Nova')
        self.league(self.tournament('Now', datetime.date(2027, 1, 16)), [p, self.player('Ona Vila Roig', 'K')], play=False)
        old = self.tournament('Old', datetime.date(2026, 10, 3))
        save_person(self.user, Person('Anna Puig Mas', 'K', birth_year=2015, division='Benjamí F', school='Vella'), p, old)
        p.refresh_from_db()
        self.assertEqual((p.division, p.school, p.birth_year), ('Aleví F', 'Nova', 2015))
        a = Attendance.objects.get(tournament=old, player=p)
        self.assertEqual((a.age_group, a.school), ('Benjamí F', 'Vella'))

    def test_only_the_owner(self):
        t = self.tournament()
        t.owner = make_user(username='other')
        t.save()
        for name in ('roster_upload', 'roster_review', 'tournament_copy'):
            self.assertEqual(self.c.get(reverse(name, args=[t.pk])).status_code, 404)
        self.assertEqual(self.c.get(reverse('player_results') + f'?tournament={t.pk}').status_code, 404)
        self.assertEqual(Client().get(reverse('player_results')).status_code, 302)

    def test_player_limit_saves_nothing(self):
        self.user.profile.tier = 'small'
        self.user.profile.save()
        t = self.tournament()
        with self.settings(CLUB_TIER_LIMITS={'small': 1}):
            r = self.upload(t, ['Anna Puig Mas', 'F', '', 'Aleví', ''], ['Ona Vila Roig', 'F', '', 'Aleví', ''])
            self.confirm(t, r)
        self.assertEqual((Player.objects.count(), t.divisions.count()), (0, 0))


class ProfileTest(Base):
    def setUp(self):
        super().setUp()
        self.anna = self.player('Anna Puig Mas', 'K', division='Benjamí F', school='Vella')
        self.ona = self.player('Ona Vila Roig', 'K', division='Aleví F', school='Vella')
        self.past = self.tournament('Past', datetime.date(2025, 10, 4))
        self.league(self.past, [self.ona, self.anna], medals_by_age_group=True)
        self.next = self.tournament('Next', datetime.date(THIS_YEAR + 1, 6, 1))
        self.league(self.next, [self.ona, self.anna], play=False)

    def edit(self, **kw):
        data = {'name': self.anna.name, 'gender': 'K', 'division': 'Aleví F', 'school': 'Nova', 'birth_year': 2015, **kw}
        self.assertEqual(self.c.post(reverse('player_edit', args=[self.anna.pk]), data).status_code, 302)

    def profile(self, t):
        a = Attendance.objects.get(tournament=t, player=self.anna)
        return a.age_group, a.school

    def test_past_medals_and_schools_do_not_change_when_the_player_grows(self):
        from .stats import medal_map, school_stats
        self.edit()
        self.assertEqual(self.profile(self.past), ('Benjamí F', 'Vella'))
        self.assertEqual(self.profile(self.next), ('Aleví F', 'Nova'))
        self.assertEqual({m[0]['medal'] for m in medal_map(self.past).values()}, {'gold'})  # one per age group
        self.assertEqual([(s['name'], s['player_count'], s['played']) for s in school_stats([self.past])], [('Vella', 2, 2)])

    def test_a_correction_reaches_past_tournaments(self):
        self.edit(everywhere='on')
        self.assertEqual(self.profile(self.past), ('Aleví F', 'Nova'))

    def test_backup_keeps_them(self):
        from .views import tournament_export_data
        self.edit()
        data = tournament_export_data(self.past)
        import json
        f = SimpleUploadedFile('b.json', json.dumps(data).encode())
        players = Player.objects.count()
        self.c.post(reverse('tournament_import'), {'backup_file': f})
        restored = Tournament.objects.latest('pk')
        self.assertEqual(self.profile(restored), ('Benjamí F', 'Vella'))
        self.assertEqual(Player.objects.count(), players)

    def test_year_of_birth_is_never_public(self):
        self.edit(birth_year=2013)
        for name, args in (('public_tournament', [self.past.pk]), ('public_player', [self.past.pk, self.anna.pk])):
            self.assertNotContains(Client().get(reverse(name, args=args)), '2013')


class SeasonResultsTest(Base):
    def setUp(self):
        super().setUp()
        self.girls = [self.player(n, 'K', division='Aleví F') for n in ('Anna Puig Mas', 'Bet Roca Vila', 'Carla Mir Pons', 'Duna Rius Sala')]
        self.boys = [self.player(n, 'M', division='Aleví M') for n in ('=Eloi Font Bosch', 'Ferran Coll Prat')]
        self.t1, self.t2 = self.tournament('Un'), self.tournament('Dos', datetime.date(2027, 1, 16))
        self.league(self.t1, self.girls, 'Aleví F')
        self.league(self.t1, self.boys, 'Aleví M')
        # Boys and girls together, each with their own medals
        self.league(self.t2, [self.boys[1], self.girls[1], self.boys[0], self.girls[0]], 'Aleví', medals_by_age_group=True)

    def test_positions_medals_and_order(self):
        from .season_results import season_results
        groups = season_results(self.user, [self.t1, self.t2])
        self.assertEqual([(g['base'], g['gender']) for g in groups], [('Aleví', 'K'), ('Aleví', 'M')])
        girls = {r['player'].name.split()[0]: r for r in groups[0]['rows']}
        self.assertEqual([r['player'].name.split()[0] for r in groups[0]['rows']], ['Bet', 'Anna', 'Carla', 'Duna'])
        self.assertEqual([x and x['place'] for x in girls['Anna']['results']], [1, 2])
        self.assertEqual([x and x['place'] for x in girls['Duna']['results']], [4, None])
        self.assertEqual((girls['Bet']['gold'], girls['Bet']['silver'], girls['Bet']['won'], girls['Bet']['lost']), (1, 1, 4, 2))

    def test_unfinished_category_has_no_position(self):
        from .season_results import tournament_places
        m = Match.objects.filter(division__tournament=self.t1, division__name='Aleví M').first()
        m.status, m.winner = 'pending', None
        m.save()
        places = tournament_places(self.t1)
        self.assertNotIn(self.boys[0].pk, places)
        self.assertIn(self.girls[0].pk, places)

    def test_page_and_excel(self):
        r = self.c.get(reverse('player_results'))
        self.assertContains(r, 'Duna Rius Sala')
        r = self.c.get(reverse('player_results') + '?season=2026-09-01&format=xlsx')
        wb = openpyxl.load_workbook(io.BytesIO(r.content))
        self.assertEqual(len(wb.sheetnames), 3)
        everybody, girls = wb.worksheets[0], wb.worksheets[1]
        self.assertEqual(everybody.max_row, 3 + 6)
        self.assertEqual([girls.cell(4, c).value for c in (1, 2, 5, 6, 7, 8)], [1, 'Bet Roca Vila', 2, 2, 1, 1])
        cell = next(c for row in wb.worksheets[2].iter_rows() for c in row if str(c.value).startswith('=Eloi'))
        self.assertEqual(cell.data_type, 's')  # opened as a name, never as a formula
        r = self.c.get(reverse('player_results') + f'?tournament={self.t1.pk}&format=xlsx')
        self.assertEqual(len(openpyxl.load_workbook(io.BytesIO(r.content)).sheetnames), 3)

    def test_a_category_not_played_yet_gives_no_medals(self):
        from .stats import medal_map
        t = self.tournament('Tres', datetime.date(2027, 4, 10))
        self.league(t, self.girls, 'Aleví F', play=False).matches.all().delete()
        self.assertEqual(medal_map(t), {})

    def test_empty_season(self):
        Tournament.objects.all().delete()
        self.assertEqual(self.c.get(reverse('player_results') + '?format=xlsx').status_code, 200)


class CopyTest(Base):
    def test_same_setup_without_players(self):
        t = self.tournament(single_match_duration=22, registration_open=True, court_access_key='secret')
        day2 = TournamentDay.objects.create(tournament=t, day_number=2, date=datetime.date(2026, 10, 4),
                                            start_time=datetime.time(10, 0), court_count=5)
        d = self.league(t, [self.player(n) for n in 'ABCD'], group_count=3, schedule_priority=2, medals_by_age_group=True)
        d.playoff_day = day2
        d.save()
        r = self.c.post(reverse('tournament_copy', args=[t.pk]), {'name': 'Segon', 'date': '2027-01-16'})
        new = Tournament.objects.get(name='Segon')
        self.assertRedirects(r, reverse('roster_upload', args=[new.pk]))
        self.assertEqual((new.single_match_duration, new.registration_open, new.court_access_key, new.owner),
                         (22, False, '', self.user))
        self.assertEqual([(x.date, x.court_count) for x in new.days.all()],
                         [(datetime.date(2027, 1, 16), 3), (datetime.date(2027, 1, 17), 5)])
        c = new.divisions.get()
        self.assertEqual((c.group_count, c.schedule_priority, c.medals_by_age_group, c.playoff_day.day_number),
                         (3, 2, True, 2))
        self.assertEqual((c.teams.count(), c.matches.count(), t.divisions.get().matches.count()), (0, 0, 6))
