from django.conf import settings
from django.db import models
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

# Create your models here.

# Default categories used for seeding and pre-population
DEFAULT_DIVISION_CATEGORIES = ['Prebenjamí', 'Benjamí', 'Aleví', 'Infantil', 'Cadet', 'Juvenil', 'Sènior']


class DivisionCategory(models.Model):
    """Store a user-defined division category (for example U9 or A)."""
    name = models.CharField(max_length=30, verbose_name=_("Name"))
    sort_order = models.IntegerField(default=0, verbose_name=_("Sort order"))
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='division_categories',
        verbose_name=_("Club user"),
    )

    class Meta:
        ordering = ['sort_order', 'name']
        verbose_name = _("Age group")
        verbose_name_plural = _("Age groups")
        constraints = [
            models.UniqueConstraint(fields=['owner', 'name'], name='unique_owner_category'),
        ]

    def __str__(self):
        """Return the category name.

        Returns:
            str: Category name.
        """
        return self.name


# Words that belong to the surname that follows them ("de la Fuente", "El Amrani").
_SURNAME_PARTICLES = {
    'd', 'da', 'das', 'de', 'del', 'dels', 'den', 'der', 'des', 'di', 'do', 'dos',
    'al', 'ait', 'ben', 'bin', 'ibn', 'el', 'els', 'la', 'las', 'les', 'los', 'van', 'von',
}


def _first_surname(words):
    """The first surname of a list of words, with its particles ("de la Fuente")."""
    for i, word in enumerate(words):
        if word.lower().strip("'’") not in _SURNAME_PARTICLES:
            return words[:i + 1]
    return words


def short_name(full_name):
    """First name and first surname: "Pau Garcia Puig" → "Pau Garcia".

    It never shows more than that. With a compound first name ("Anna Maria Vila") the
    result is "Anna Maria": the club can write another one in ``Player.display_name``.
    """
    surnames, comma, given = (full_name or '').partition(',')
    if comma and given.split() and surnames.split():  # "Garcia Puig, Pau"
        return ' '.join(given.split()[:1] + _first_surname(surnames.split()))
    words = (full_name or '').replace(',', ' ').split()
    return ' '.join(words[:1] + _first_surname(words[1:]))


class Player(models.Model):
    """Represent a player participating in tournaments."""

    name = models.CharField(max_length=100, verbose_name=_("Name"))
    display_name = models.CharField(
        max_length=100, blank=True, default='', verbose_name=_("Public name"),
        help_text=_("Name shown on the public pages, the big screen and the court page. "
                    "Leave it empty to show the first name and the first surname only."),
    )
    age = models.IntegerField(verbose_name=_("Age"), blank=True, null=True)
    birth_year = models.PositiveSmallIntegerField(
        verbose_name=_("Year of birth"), blank=True, null=True,
        help_text=_("Only for the club: it is never shown on the public pages."),
    )
    GENDER_CHOICES = [
        ('M', _("Male")),
        ('K', _("Female")),
    ]
    division = models.CharField(max_length=30, blank=True, verbose_name=_("Age group"))
    gender = models.CharField(max_length=1, choices=GENDER_CHOICES, default='M', verbose_name=_("Gender"))
    school = models.CharField(
        max_length=100, blank=True, default='',
        verbose_name=_("School / club"),
        help_text=_("School or club the player represents. Leave empty if they play independently."),
    )
    rest_until = models.DateTimeField(
        null=True, blank=True,
        verbose_name=_("Resting until"),
        help_text=_("The player is resting and cannot start new matches before this time."),
    )
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='players',
        verbose_name=_("Club user"),
    )
    not_same_as = models.ManyToManyField(
        'self', symmetrical=True, blank=True, verbose_name=_("Not the same as"),
        help_text=_("Players with a similar name that have already been checked."),
    )

    @property
    def current_age(self):
        """Age this calendar year, from the year of birth when it is known."""
        if self.birth_year:
            return timezone.localdate().year - self.birth_year
        return self.age

    @property
    def public_name(self):
        """Name for the pages anybody can open: never the second surname (players are minors)."""
        return self.display_name.strip() or short_name(self.name)

    @property
    def school_display(self):
        return self.school or _("Independent")

    class Meta:
        verbose_name = _("Player")
        verbose_name_plural = _("Players")

    def __str__(self):
        """Return a readable player representation.

        Returns:
            str: Player name, gender, and division.
        """
        return f"{self.name} ({self.get_gender_display()}, {self.division})"

class Team(models.Model):
    """Represent a team composed of one or two players."""

    PAIR_TYPE_CHOICES = [
        ('double', _("Doubles")),
        ('mixed', _("Mixed doubles")),
    ]
    player1 = models.ForeignKey(Player, on_delete=models.CASCADE, related_name='team_player1', verbose_name=_("Player 1"))
    player2 = models.ForeignKey(Player, on_delete=models.SET_NULL, related_name='team_player2', null=True, blank=True, verbose_name=_("Player 2"))
    pair_type = models.CharField(
        max_length=10, choices=PAIR_TYPE_CHOICES, null=True, blank=True,
        verbose_name=_("Pair type"),
        help_text=_("Doubles: same gender · Mixed doubles: mixed gender"),
    )
    division = models.CharField(
        max_length=30, blank=True, null=True,
        verbose_name=_("Age group"),
    )
    name = models.CharField(max_length=100, blank=True, null=True, verbose_name=_("Name"))

    class Meta:
        verbose_name = _("Team")
        verbose_name_plural = _("Teams")

    @property
    def is_single(self):
        """Return whether this team represents a single player.

        Returns:
            bool: ``True`` when ``player2`` is missing, else ``False``.
        """
        return self.player2 is None

    @property
    def public_name(self):
        """Name of the team for the public pages (see ``Player.public_name``)."""
        return ' & '.join(p.public_name for p in self.players)

    @property
    def school_label(self):
        """Distinct schools/clubs of the team's players ('' when none is set)."""
        seen = []
        for p in self.players:
            if p.school and p.school not in seen:
                seen.append(p.school)
        return ' / '.join(seen)

    @property
    def players(self):
        """Return the team's non-null players, for iteration in templates.

        Returns:
            list: ``player1`` and ``player2`` (when set), in order.
        """
        return [p for p in (self.player1, self.player2) if p]

    def save(self, *args, **kwargs):
        """Persist the team and auto-generate a name when missing.

        Args:
            *args: Positional arguments passed to ``Model.save``.
            **kwargs: Keyword arguments passed to ``Model.save``.
        """
        if not self.name:
            if self.player2:
                self.name = f"{self.player1.name} & {self.player2.name}"
            else:
                self.name = self.player1.name
        super().save(*args, **kwargs)

    def __str__(self):
        """Return the team name.

        Returns:
            str: Team name.
        """
        return self.name
