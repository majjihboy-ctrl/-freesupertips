from django.db import models
from django.contrib.auth.models import User
from django.urls import reverse
from django.utils.text import slugify
import secrets

# Avoids visually ambiguous characters (0/O, 1/I) so codes are easy to
# read back over WhatsApp/phone without transcription errors.
_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
_CODE_LENGTH = 10


def _generate_unique_code():
    while True:
        code = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(_CODE_LENGTH))
        if not VIPCode.objects.filter(code=code).exists():
            return code


class VIPCode(models.Model):
    """A single-use code that grants VIP access for a fixed number of days
    when redeemed. Generated in the admin, then handed to a customer
    (e.g. over WhatsApp) after payment is arranged manually -- there's no
    payment processor involved."""

    code = models.CharField(max_length=20, unique=True, blank=True)
    duration_days = models.PositiveIntegerField(
        default=30, help_text="How many days of VIP this code grants when redeemed."
    )
    is_used = models.BooleanField(default=False)
    used_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="redeemed_vip_codes",
    )
    used_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def save(self, *args, **kwargs):
        if not self.code:
            self.code = _generate_unique_code()
        super().save(*args, **kwargs)

    def __str__(self):
        status = "used" if self.is_used else "unused"
        return f"{self.code} ({self.duration_days}d, {status})"


class Profile(models.Model):
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name="profile")
    is_vip = models.BooleanField(default=False)
    vip_expires_at = models.DateTimeField(null=True, blank=True)
    phone = models.CharField(max_length=20, blank=True, default="")

    @property
    def is_vip_active(self):
        from django.utils import timezone
        if not self.is_vip:
            return False
        if self.vip_expires_at and self.vip_expires_at < timezone.now():
            return False
        return True

    def __str__(self):
        return f"{self.user.username} Profile"


class League(models.Model):
    name = models.CharField(max_length=100)
    country = models.CharField(max_length=100)
    external_id = models.CharField(
        max_length=40, unique=True, null=True, blank=True,
        help_text="ID from the external fixtures/predictions API, used to avoid duplicate imports.",
    )

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return f"{self.name} ({self.country})"

    # Women's competitions reuse the club names of the men's sides ("FC Bayern
    # München"), so fixtures from these leagues are labelled on screen.
    WOMENS_MARKERS = ("women", "frauen", "féminine", "feminine", "femenina", "femminile",
                      "wsl", "liga f", "damallsvenskan", "toppserien", "kvinde", "nwsl", "w-league")

    @property
    def is_womens(self):
        name = (self.name or "").lower()
        return any(marker in name for marker in self.WOMENS_MARKERS)


class Team(models.Model):
    name = models.CharField(max_length=100)
    short_name = models.CharField(max_length=10)
    league = models.ForeignKey(League, on_delete=models.CASCADE, related_name="teams")
    crest_color = models.CharField(max_length=7, default="#1a3a5c")
    external_id = models.CharField(
        max_length=40, unique=True, null=True, blank=True,
        help_text="ID from the external fixtures/predictions API, used to avoid duplicate imports.",
    )

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


class Match(models.Model):
    STATUS_CHOICES = [
        ("scheduled", "Scheduled"),
        ("live", "Live"),
        ("finished", "Finished"),
        ("postponed", "Postponed"),
    ]

    league = models.ForeignKey(League, on_delete=models.CASCADE, related_name="matches")
    home_team = models.ForeignKey(Team, on_delete=models.CASCADE, related_name="home_matches")
    away_team = models.ForeignKey(Team, on_delete=models.CASCADE, related_name="away_matches")
    kickoff = models.DateTimeField()
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="scheduled")
    home_score = models.IntegerField(null=True, blank=True)
    away_score = models.IntegerField(null=True, blank=True)
    external_id = models.CharField(
        max_length=40, unique=True, null=True, blank=True,
        help_text="ID from the external fixtures/predictions API, used to avoid duplicate imports.",
    )
    head_to_head = models.JSONField(
        null=True, blank=True,
        help_text="Historical head-to-head record between the two teams, from the API import.",
    )
    weather = models.JSONField(
        null=True, blank=True,
        help_text="Forecast conditions at kickoff, from the API import.",
    )
    round_label = models.CharField(max_length=120, blank=True, default="")
    is_local_derby = models.BooleanField(default=False)
    home_corners = models.PositiveSmallIntegerField(
        null=True, blank=True,
        help_text="Final corner count, from the API's /stats/ (null = not reported).",
    )
    away_corners = models.PositiveSmallIntegerField(null=True, blank=True)
    market_odds = models.JSONField(
        null=True, blank=True,
        help_text="Bookmaker consensus decimal odds (+ fetched_at) from the API, used to price multibet legs.",
    )

    class Meta:
        ordering = ["-kickoff"]
        verbose_name_plural = "matches"

    def __str__(self):
        return f"{self.home_team} vs {self.away_team}"

    @property
    def slug(self):
        """SEO slug, e.g. tottenham-hotspur-vs-fulham-prediction-premier-league-03-12-2026.
        Display-only: the numeric id in the URL is what identifies the match."""
        from django.utils import timezone
        when = timezone.localtime(self.kickoff).strftime("%d-%m-%Y") if self.kickoff else ""
        text = f"{self.home_team} vs {self.away_team} prediction {self.league.name} {when}"
        return slugify(text)[:120].strip("-")

    def get_absolute_url(self):
        return reverse("match_page", args=[self.pk, self.slug])


class PublishedPredictionManager(models.Manager):
    """Default manager: hides tips held back before kickoff (thin market,
    price drifting against the pick, model/market disagreement, too low a
    chance -- see pick_holds.py). Every page, the Results page and the hit
    rate read through it, so a held tip is neither shown nor counted.
    Prediction.all_objects sees everything (importer, calibration, reports)."""

    def get_queryset(self):
        return super().get_queryset().filter(withheld=False)


class Prediction(models.Model):
    """A single client-facing tip: one match, one predicted market, one
    price. Replaces the old Tip/TipLeg pair — no stake, no result tracking,
    no free-text reasoning. Just what to bet on and at what odds."""

    TIP_TYPE = [("free", "Free"), ("vip", "VIP")]
    SOURCE_CHOICES = [("manual", "Manual"), ("bzzoiro", "Bzzoiro API")]

    match = models.ForeignKey(Match, on_delete=models.CASCADE, related_name="predictions")
    tip_type = models.CharField(max_length=10, choices=TIP_TYPE, default="free")
    prediction = models.CharField(
        max_length=100, help_text="e.g. 'Over 2.5 Goals', '1X', 'Home Win'"
    )
    odds = models.DecimalField(max_digits=6, decimal_places=2)
    confidence = models.PositiveSmallIntegerField(
        null=True, blank=True,
        help_text="Model win-probability percentage (0-100), only set for auto-imported picks.",
    )
    source = models.CharField(max_length=10, choices=SOURCE_CHOICES, default="manual")
    market_type = models.CharField(
        max_length=20, blank=True, default="match_result",
        help_text="Which market this pick is from (match_result, btts, over_under, corners, "
                   "draw_no_bet) -- used to grade hit/miss correctly on the Results page.",
    )
    markets = models.JSONField(
        null=True, blank=True,
        help_text="Extra market breakdown (BTTS %, over/under %, correct score, expected goals) "
                   "for auto-imported picks. Not used for manual predictions.",
    )
    # Bookmaker price for THIS pick when it was first quoted after the pick
    # was set (re-stamped if the pick changes before kickoff). Compared with
    # the closing price (Match.market_odds, last synced before kickoff) it
    # tells whether the tips beat the market -- see pick_backtest.roi_report.
    pick_price = models.DecimalField(max_digits=7, decimal_places=2, null=True, blank=True)
    pick_price_label = models.CharField(max_length=100, blank=True, default="", db_default="")
    # Held back before kickoff (pick_holds.evaluate_holds); never changed after.
    # db_default: the columns keep a database default, so an older release
    # still running while a new one migrates can keep inserting rows.
    withheld = models.BooleanField(default=False, db_default=False, db_index=True)
    withheld_reason = models.CharField(max_length=60, blank=True, default="", db_default="")
    # When the match-day decision was made (pick_holds): from then on the tip
    # is neither hidden, released nor rewritten. Nullable, so an older release
    # can keep inserting rows while a new one migrates.
    locked_at = models.DateTimeField(null=True, blank=True)
    # Extra tips by risk level (predictions/bigger_odds.py): "alt" is the other
    # of low / medium, "big" the high-risk one at 2.00+.
    alt_label = models.CharField(max_length=100, blank=True, default="", db_default="")
    alt_market_type = models.CharField(max_length=20, blank=True, default="", db_default="")
    alt_confidence = models.PositiveSmallIntegerField(null=True, blank=True)
    alt_odds = models.DecimalField(max_digits=7, decimal_places=2, null=True, blank=True)
    alt_real = models.BooleanField(default=False, db_default=False)
    big_label = models.CharField(max_length=100, blank=True, default="", db_default="")
    big_market_type = models.CharField(max_length=20, blank=True, default="", db_default="")
    big_confidence = models.PositiveSmallIntegerField(null=True, blank=True)
    big_odds = models.DecimalField(max_digits=7, decimal_places=2, null=True, blank=True)
    big_real = models.BooleanField(default=False, db_default=False)
    # Already added to the permanent CalibrationCell totals.
    calibrated = models.BooleanField(default=False, db_default=False, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)

    objects = PublishedPredictionManager()
    all_objects = models.Manager()

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.match} — {self.prediction} @ {self.odds}"


class MoneyPick(models.Model):
    """One pick on the Money page, saved on its day and never rewritten, so
    the owner's running profit is worked out from what was really shown."""

    match = models.OneToOneField(Match, on_delete=models.CASCADE, related_name="money_pick")
    day = models.DateField(db_index=True)
    label = models.CharField(max_length=100)
    market_type = models.CharField(max_length=20)
    chance = models.PositiveSmallIntegerField()
    odds = models.DecimalField(max_digits=6, decimal_places=2)
    real = models.BooleanField(default=True, help_text="False = no bookmaker price, model price used.")
    beats_tax = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["day", "match__kickoff"]

    def __str__(self):
        return f"{self.day} {self.match}: {self.label} @ {self.odds}"


class CalibrationCell(models.Model):
    """Permanent running totals the pick engine calibrates from: for one kind
    of selection (e.g. "ou:over_1.5"), one 10-point probability band and one
    league (blank = all leagues), how many times the model said it and how
    many times it landed. Finished matches are folded in once and the totals
    outlive the matches themselves, so history keeps growing at almost no
    storage cost (pick_engine.fold_finished)."""

    cls = models.CharField(max_length=20)
    league_key = models.CharField(max_length=20, blank=True, default="")
    bin = models.PositiveSmallIntegerField()
    n = models.PositiveIntegerField(default=0)
    hits = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["cls", "league_key", "bin"], name="calib_cell_unique")]

    def __str__(self):
        return f"{self.cls} {self.league_key or 'all'} {self.bin * 10}s: {self.hits}/{self.n}"


class Multibet(models.Model):
    """One multibet shown on the Multibets page, saved so it can be graded
    against the final scores later and shown in the day-by-day history.

    `source` is "live" when it was saved from the day's own pre-match
    data, or "reconstructed" when it was rebuilt afterwards for a past day
    (same pre-match model data and same rules, built after the games).
    """

    SOURCE_CHOICES = [("live", "Live"), ("reconstructed", "Reconstructed")]

    day = models.DateField(db_index=True)
    tab = models.CharField(max_length=10, default="mix")
    number = models.PositiveSmallIntegerField()
    combined_odds = models.DecimalField(max_digits=6, decimal_places=2)
    combined_probability = models.FloatField(default=0)
    source = models.CharField(max_length=14, choices=SOURCE_CHOICES, default="live")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["day", "tab", "number"]
        constraints = [
            models.UniqueConstraint(fields=["day", "tab", "number"], name="uniq_multibet_day_tab_number"),
        ]

    def __str__(self):
        return f"{self.day} {self.tab} #{self.number} @ {self.combined_odds}"


class MultibetLeg(models.Model):
    multibet = models.ForeignKey(Multibet, on_delete=models.CASCADE, related_name="legs")
    match = models.ForeignKey(Match, on_delete=models.CASCADE, related_name="multibet_legs")
    market_type = models.CharField(max_length=20)
    label = models.CharField(max_length=100)
    probability = models.FloatField()
    odds = models.DecimalField(max_digits=6, decimal_places=2)
    odds_source = models.CharField(
        max_length=8, default="model",
        help_text='"market" = bookmaker consensus price; "model" = implied from model probability.',
    )
    position = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ["position"]

    def __str__(self):
        return f"{self.match} — {self.label}"
