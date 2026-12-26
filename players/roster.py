"""Read a list of players from an Excel file, whoever prepared it, and save them without repeating anybody.

The title row can be anywhere in the first rows, the columns can have other names, the name can
come in one, two or three columns, and there can be one sheet per category.
"""
import datetime
import re
from dataclasses import asdict, dataclass

from django.utils import timezone
from django.utils.translation import gettext as _

from .groups import split_group
from .identity import plain
from .models import Player, _first_surname

_FIELDS = {
    'name': ['name', 'nom', 'nom i cognoms', 'nom cognoms', 'nom complet', 'jugador', 'jugadora', 'jugador a',
             'participant', 'esportista', 'alumne', 'alumna', 'alumne a', 'navn', 'nombre', 'nombre y apellidos'],
    'surname_first': ['cognoms i nom', 'cognoms nom', 'apellidos y nombre', 'apellidos nombre'],
    'surname1': ['cognoms', 'cognom', 'primer cognom', '1r cognom', '1er cognom', 'cognom 1', 'cognom1',
                 'apellidos', 'primer apellido', 'surname'],
    'surname2': ['segon cognom', '2n cognom', 'cognom 2', 'cognom2', 'segundo apellido'],
    'gender': ['gender', 'sexe', 'genere', 'sex', 'sexo', 'genero', 'køn'],
    'age': ['age', 'edat', 'edad', 'alder'],
    'birth_year': ['birth year', 'year of birth', 'date of birth', 'any de naixement', 'any naixement', 'any naix',
                   'any', 'data de naixement', 'data naixement', 'data naix', 'naixement', 'fecha de nacimiento',
                   'fecha nacimiento', 'ano de nacimiento'],
    'division': ['division', 'age group', 'grup d edat', 'grup edat', 'categoria', 'categoria d edat'],
    'school': ['school', 'school club', 'escola club', 'escola', 'club', 'klub', 'centre', 'centre educatiu',
               'centre escolar', 'nom del centre', 'nom de l escola', 'entitat', 'equip', 'institut'],
}
_ALIASES = {alias: field for field, names in _FIELDS.items() for alias in names}

_GENDERS = {
    'm': 'M', 'h': 'M', 'masculi': 'M', 'masculina': 'M', 'masculino': 'M', 'masc': 'M', 'home': 'M', 'hombre': 'M',
    'noi': 'M', 'nen': 'M', 'nino': 'M', 'male': 'M', 'mand': 'M',
    'k': 'K', 'f': 'K', 'd': 'K', 'femeni': 'K', 'femenina': 'K', 'femenino': 'K', 'fem': 'K', 'dona': 'K',
    'mujer': 'K', 'noia': 'K', 'nena': 'K', 'nina': 'K', 'female': 'K', 'kvinde': 'K',
}
HEADER_ROWS = 20
MAX_ROWS = 2000


@dataclass
class Person:
    """One row of the file. ``division`` is the age group exactly as it was written."""
    name: str
    gender: str
    age: int | None = None
    birth_year: int | None = None
    division: str = ''
    school: str = ''

    def as_dict(self):
        return asdict(self)


class RosterError(Exception):
    """The file cannot be used at all (the message is ready to be shown)."""


# ---------------------------------------------------------------------------
# Cells
# ---------------------------------------------------------------------------

def _text(value):
    if value is None:
        return ''
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return ' '.join(str(value).split())


def _capitals(name):
    """"PAU DE LA FUENTE" → "Pau de la Fuente". Names that are not all in capitals stay as they are."""
    if name != name.upper() or len(name) < 4:
        return name
    small = {'de', 'del', 'dels', 'la', 'les', 'las', 'los', 'el', 'els', 'i', 'y', 'da', 'dos', 'van', 'von'}
    words = [w.lower() for w in name.split()]
    return ' '.join(w if w in small and i else re.sub(r"(^|[-'’])(\w)", lambda m: m[1] + m[2].upper(), w)
                    for i, w in enumerate(words))


def _surname_first(name):
    """"Garcia Puig Pau" → "Pau Garcia Puig" when the column says that surnames go first."""
    if ',' in name:
        return name
    words = name.split()
    first = len(_first_surname(words))
    rest = words[first:]
    second = len(_first_surname(rest)) if len(rest) > 1 else 0
    given = rest[second:]
    return ' '.join(given + words[:first] + rest[:second]) if given else name


def _tidy(name):
    """Always "Name Surnames": without commas, extra spaces or everything in capitals."""
    surnames, comma, given = name.partition(',')
    if comma and given.strip():
        name = f'{given} {surnames}'
    return _capitals(' '.join(name.replace(',', ' ').split()))


def _birth_year(value):
    """The year of a date, of a text with a date or of a plain year (None when it makes no sense)."""
    this_year = timezone.localdate().year
    if isinstance(value, (datetime.datetime, datetime.date)):
        year = value.year
    else:
        text = _text(value)
        full = re.search(r'(?<!\d)(?:19|20)\d\d(?!\d)', text)
        short = re.search(r'\d{1,2}[-/.]\d{1,2}[-/.](\d\d)$', text)
        if full:
            year = int(full[0])
        elif short:
            year = 2000 + int(short[1])
            year -= 100 if year > this_year else 0
        else:
            return None
    return year if this_year - 100 <= year < this_year else None


# ---------------------------------------------------------------------------
# File
# ---------------------------------------------------------------------------

def _header(row, extra):
    """{field: [column, …]} of a possible title row."""
    columns = {}
    for i, value in enumerate(row):
        title = plain(value)
        field = _ALIASES.get(title) or extra.get(title)
        if field:
            columns.setdefault(field, []).append(i)
    return columns


def _find_header(rows, extra):
    for i, row in enumerate(rows[:HEADER_ROWS]):
        columns = _header(row, extra)
        if len(columns) >= 2 and ('name' in columns or 'surname_first' in columns):
            return i, columns
    return None


def read_people(uploaded):
    """(people, errors) from an uploaded .xlsx. Raises RosterError when nothing can be read."""
    import openpyxl
    from .excel_template import template_headers
    if not uploaded.name.lower().endswith('.xlsx'):
        raise RosterError(_("Please upload an Excel file (.xlsx)."))
    try:
        wb = openpyxl.load_workbook(uploaded, read_only=True, data_only=True)
        sheets = [(ws.title, [list(r) for r in ws.iter_rows(values_only=True, max_row=MAX_ROWS)])
                  for ws in wb.worksheets if ws.sheet_state == 'visible']
        wb.close()
    except Exception:
        raise RosterError(_("Could not read the file. Please upload a valid Excel file (.xlsx)."))

    extra = {plain(label): field for field, label in template_headers()}
    found = [(title, rows, _find_header(rows, extra)) for title, rows in sheets]
    found = [f for f in found if f[2]]
    if not found:
        first = _header(sheets[0][1][0], extra) if sheets and sheets[0][1] else {}
        _missing({'name', 'gender'} - set(first))

    people, errors = [], []
    no_gender = 0
    for title, rows, (start, columns) in found:
        # One sheet per category: its title is the category when there is no such column.
        sheet_group = title if len(found) > 1 and 'division' not in columns else ''
        for n, row in enumerate(rows[start + 1:], start=start + 2):
            if not any(_text(v) for v in row):
                continue
            where = f'{title} · {n}' if len(found) > 1 else n
            person = _read_row(row, columns, sheet_group, where, errors)
            if person == 'gender':
                no_gender += 1
            elif person:
                people.append(person)
    if no_gender and not people and not any('gender' in f[2][1] for f in found):
        _missing({'gender'})
    return people, errors


def _missing(columns):
    raise RosterError(
        _("The spreadsheet is missing required columns: %(cols)s. "
          "Use the template: name, gender, year of birth, age group, school / club.")
        % {'cols': ', '.join(sorted(columns)) or 'name, gender'})


def _read_row(row, columns, sheet_group, n, errors):
    def raw(field):
        for i in columns.get(field, []):
            if i < len(row) and _text(row[i]):
                return row[i]
        return None

    name = _text(raw('name'))
    if not name and raw('surname_first'):
        name = _surname_first(_text(raw('surname_first')))
    if name and ',' not in name:
        name = ' '.join(x for x in (name, _text(raw('surname1')), _text(raw('surname2'))) if x)
    name = _tidy(name)[:100]
    if not name:
        errors.append(_("Row %(n)s: name is required.") % {'n': n})
        return None

    age = None
    if raw('age') is not None:
        try:
            age = int(_text(raw('age')))
            if not 1 <= age <= 100:
                raise ValueError
        except ValueError:
            errors.append(_("Row %(n)s (%(name)s): age must be a whole number between 1 and 100.")
                          % {'n': n, 'name': name})
            return None

    group = _text(raw('division')) or sheet_group
    gender = _GENDERS.get(plain(raw('gender'))) or (split_group(group)[1] if not _text(raw('gender')) else '')
    if not gender:
        errors.append(_("Row %(n)s (%(name)s): gender must be M, K or F.") % {'n': n, 'name': name})
        return 'gender'

    year = _birth_year(raw('birth_year'))
    if year is None and raw('birth_year') is not None:
        errors.append(_("Row %(n)s (%(name)s): the year of birth is not valid and has been left empty.")
                      % {'n': n, 'name': name})
    return Person(name=name, gender=gender, age=age, birth_year=year,
                  division=group[:30], school=_text(raw('school'))[:100])


# ---------------------------------------------------------------------------
# Saving
# ---------------------------------------------------------------------------

def save_person(owner, person, player=None, tournament=None):
    """Create the player, or bring an existing one up to date, and note down how they enter the tournament.

    ``person.division`` must already be an age group of the club. The data of an old tournament
    never replaces what a more recent one says.
    """
    from tournaments.attendance import played_after, record_profiles
    if player is None:
        player = Player.objects.create(owner=owner, name=person.name, gender=person.gender, age=person.age,
                                       birth_year=person.birth_year, division=person.division, school=person.school)
    else:
        latest = tournament is None or not played_after(player, tournament)
        changed = []
        for field in ('school', 'division', 'age', 'birth_year'):
            value = getattr(person, field)
            if value and value != getattr(player, field) and (latest or not getattr(player, field)):
                setattr(player, field, value)
                changed.append(field)
        if changed:
            player.save(update_fields=changed)
    if tournament is not None:
        record_profiles(tournament, [player], overwrite=True, school=person.school or player.school,
                        age_group=person.division or player.division)
    return player
