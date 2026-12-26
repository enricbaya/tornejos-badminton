"""Age groups whose name may already say the gender: "Aleví F", "Cadet masculí"."""
from difflib import SequenceMatcher

from .identity import plain

_WORDS = {'masculi': 'M', 'masculina': 'M', 'masculino': 'M', 'masc': 'M', 'nois': 'M', 'nens': 'M', 'boys': 'M',
          'femeni': 'K', 'femenina': 'K', 'femenino': 'K', 'fem': 'K', 'noies': 'K', 'nenes': 'K', 'girls': 'K'}
_LETTERS = {'m': 'M', 'f': 'K', 'k': 'K'}
_ORDER = ['prebenjami', 'benjami', 'alevi', 'infantil', 'cadet', 'juvenil', 'junior', 'senior', 'vetera']


def split_group(name):
    """("Aleví", 'K') from "Aleví F"; (name, '') when it says nothing about the gender."""
    words = str(name or '').replace('·', ' ').split()
    gender, rest = '', []
    for i, word in enumerate(words):
        w = plain(word)
        found = _WORDS.get(w) or (_LETTERS.get(w) if i == len(words) - 1 and i > 0 else None)
        if found and not gender:
            gender = found
        elif w or word not in '-–/':
            rest.append(word)
    if not rest:
        return ' '.join(words), ''
    return ' '.join(rest).strip(' -–/'), gender


def _squeeze(name):
    return plain(name).replace(' ', '')


def match_group(raw, gender, valid):
    """The age group of the club that corresponds to ``raw`` ('' when none does).

    With "Aleví F" and "Aleví M" in the club, "aleví" for a girl gives "Aleví F".
    """
    raw = ' '.join(str(raw or '').split())
    if not raw:
        return ''
    if raw in valid:
        return raw
    base, said = split_group(raw)
    wanted = _squeeze(base)
    if not wanted:
        return ''
    options = []
    for name in valid:
        other, other_gender = split_group(name)
        if other_gender and other_gender != (said or gender):
            continue
        if _squeeze(name) == _squeeze(raw):
            return name
        ratio = SequenceMatcher(None, wanted, _squeeze(other)).ratio()
        if ratio >= 0.88 and len(wanted) > 3 or ratio == 1:
            options.append((ratio, bool(other_gender), name))
    return max(options)[2] if options else ''


def group_order(owner):
    """Sort key for age group names (without gender): the club's order, then the usual one."""
    from .models import DivisionCategory
    club = {}
    for name, order in DivisionCategory.objects.filter(owner=owner).values_list('name', 'sort_order'):
        base = _squeeze(split_group(name)[0])
        club[base] = min(order, club.get(base, order))

    def key(name):
        base = _squeeze(name)
        return (not base, club.get(base, 999), _ORDER.index(base) if base in _ORDER else 99, base)
    return key
