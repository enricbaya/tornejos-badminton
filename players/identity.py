"""Is this the same player? Names written with or without accents, commas or second surname.

The same boy or girl comes back in every tournament, often with the name written in another
way. ``PlayerIndex.match`` tells apart three cases: the same player, a doubtful one (somebody
has to decide) and a new one.
"""
import re
import unicodedata
from difflib import SequenceMatcher

from .models import Player

SAME, DOUBT, NEW = 'same', 'doubt', 'new'


def plain(text):
    """Lower case, without accents or punctuation: "Núria Gal·la" → "nuria galla"."""
    text = unicodedata.normalize('NFKD', str(text or '')).replace('·', '').casefold()
    text = ''.join(c for c in text if not unicodedata.combining(c))
    return ' '.join(re.findall(r'[^\W_]+', text))


def name_key(name):
    """What two spellings of the same name have in common ("Garcia i Puig, Pau" = "Pau García Puig")."""
    surnames, comma, given = str(name or '').partition(',')
    if comma and given.strip():
        name = f'{given} {surnames}'
    words = plain(name).split()
    return ' '.join(w for i, w in enumerate(words) if not (w == 'i' and 0 < i < len(words) - 1))


def _similar(a, b):
    """Different spellings that are probably the same person (or a brother or sister)."""
    wa, wb = a.split(), b.split()
    if sorted(wa) == sorted(wb):
        return True  # surnames first
    short, long_ = sorted((wa, wb), key=len)
    if len(short) >= 2 and len(short) < len(long_) and short[0] == long_[0]:
        rest = iter(long_)
        return all(w in rest for w in short)  # one surname missing
    if len(wa) != len(wb) or len(wa) < 2:
        return False
    different = [(x, y) for x, y in zip(wa, wb) if x != y]
    if len(different) != 1:
        return False
    x, y = different[0]
    return min(len(x), len(y)) > 2 and SequenceMatcher(None, x, y).ratio() >= (0.85 if len(wa) == 2 else 0.75)


def compare(key_a, a, key_b, b):
    """SAME, DOUBT or None. ``a`` and ``b`` have gender, birth_year and school."""
    if not key_a or not key_b:
        return None
    years = (a.birth_year, b.birth_year)
    if key_a == key_b:
        if a.gender != b.gender or (all(years) and years[0] != years[1]):
            return DOUBT
        if (len(key_a.split()) == 2 and not all(years) and a.school and b.school
                and plain(a.school) != plain(b.school)):
            return DOUBT  # only one surname and another school: it may be somebody else
        return SAME
    if a.gender != b.gender or (all(years) and abs(years[0] - years[1]) > 1):
        return None
    return DOUBT if _similar(key_a, key_b) else None


class PlayerIndex:
    """The players of a club, ready to look people up."""

    def __init__(self, owner):
        self.items = [(name_key(p.name), p) for p in Player.objects.filter(owner=owner).order_by('pk')]

    def add(self, player):
        self.items.append((name_key(player.name), player))

    def match(self, person):
        """(SAME, [player]), (DOUBT, [candidates]) or (NEW, [])."""
        key = name_key(person.name)
        same, doubt = [], []
        for other_key, player in self.items:
            result = compare(key, person, other_key, player)
            if result == SAME:
                same.append(player)
            elif result == DOUBT:
                doubt.append(player)
        if len(same) == 1:
            return SAME, same
        if same or doubt:
            return DOUBT, same + doubt
        return NEW, []


def possible_duplicates(owner):
    """[(player, player, sure)] of the club, the surest first, without the pairs already checked."""
    items = PlayerIndex(owner).items
    checked = set()
    for a, b in Player.not_same_as.through.objects.filter(
            from_player__owner=owner).values_list('from_player_id', 'to_player_id'):
        checked.add(frozenset((a, b)))
    pairs = []
    for i, (key_a, a) in enumerate(items):
        for key_b, b in items[i + 1:]:
            result = compare(key_a, a, key_b, b)
            if result and frozenset((a.pk, b.pk)) not in checked:
                pairs.append((a, b, result == SAME))
    pairs.sort(key=lambda x: (not x[2], x[0].name.lower()))
    return pairs
