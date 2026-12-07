"""V129: real SAT results.

A manager posts a photo of a student's SAT score report to the private Telegram results
chat. The MakonBook bot keeps the photo (private Cloudflare R2), DeepSeek reads the name,
test date and scores, the checks below confirm them, and Hollihop says who taught the
student Math and English on that date. Anything that does not add up is left "incomplete"
for a manager; nothing complete needs a manager at all.
"""
from django.conf import settings
from django.db import models

from apps.base.upload_paths import RandomUploadPath
from apps.sat.storages import PrivateStorage


class SatResultPost(models.Model):
    """One photo from the results chat (or from a Telegram export)."""

    STATUS_PENDING = "pending"
    STATUS_DONE = "done"
    STATUS_UNREADABLE = "unreadable"
    STATUS_RETRY = "retry"
    STATUS_IGNORED = "ignored"
    STATUS_NOT_REPORT = "not_report"  # V138: a meme, a PSAT, an IELTS…: set aside quietly
    STATUS_CHOICES = [
        (STATUS_PENDING, "Waiting"),
        (STATUS_DONE, "Read"),
        (STATUS_UNREADABLE, "Could not read"),
        (STATUS_RETRY, "Reader unavailable, will retry"),
        (STATUS_IGNORED, "Not a photo"),
        (STATUS_NOT_REPORT, "Not an SAT score report"),
    ]

    chat_id = models.BigIntegerField()
    message_id = models.BigIntegerField()
    KIND_SAT = "sat"
    KIND_DTM = "dtm"  # V138: a university admission (DTM topics), read by V139
    KIND_CHOICES = [(KIND_SAT, "SAT score report"), (KIND_DTM, "University admission (DTM)")]

    kind = models.CharField(max_length=8, choices=KIND_CHOICES, default=KIND_SAT, db_index=True)
    topic_id = models.IntegerField(null=True, blank=True, help_text="V138: the forum topic (one per city); 1 = General.")
    content_hash = models.CharField(max_length=64, blank=True, db_index=True, help_text="V138: the same picture is read once.")
    source = models.CharField(max_length=20, default="telegram")  # telegram | export
    caption = models.TextField(blank=True)
    posted_at = models.DateTimeField(null=True, blank=True)
    image = models.FileField(upload_to=RandomUploadPath("sat_results"), storage=PrivateStorage(), blank=True)
    file_unique_id = models.CharField(max_length=120, blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_PENDING, db_index=True)
    extraction = models.JSONField(default=dict, blank=True)  # what the reader returned
    error = models.CharField(max_length=300, blank=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    result = models.ForeignKey("SatResult", null=True, blank=True, on_delete=models.SET_NULL, related_name="posts")
    processed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-posted_at", "-id"]
        constraints = [models.UniqueConstraint(fields=["chat_id", "message_id"], name="uniq_sat_result_post")]

    def __str__(self):
        return f"Post {self.chat_id}/{self.message_id} · {self.get_status_display()}"


class SatResult(models.Model):
    """One SAT sitting of one student: the same student and date is always the same row."""

    STATUS_COMPLETE = "complete"
    STATUS_INCOMPLETE = "incomplete"
    STATUS_CHOICES = [(STATUS_COMPLETE, "Complete"), (STATUS_INCOMPLETE, "Needs a manager")]

    # Issue codes (shown to managers in their language by the results page).
    ISSUE_STUDENT_NOT_FOUND = "student_not_found"
    ISSUE_STUDENT_AMBIGUOUS = "student_ambiguous"
    ISSUE_DATE_UNVERIFIED = "date_unverified"
    ISSUE_SCORES_INVALID = "scores_invalid"
    ISSUE_CAPTION_TEACHER_UNKNOWN = "caption_teacher_unknown"
    ISSUE_TEACHER_MISSING = "teacher_missing"   # V138: a known student, but no Math and no English teacher
    ISSUE_DATE_FUTURE = "date_future"           # V138: a test date after today (a misread year)
    ISSUE_BIG_CHANGE = "big_change"             # V138: +300 or −200 from the previous sitting

    identity_key = models.CharField(max_length=200, help_text="c:<Hollihop client> | u:<user> | n:<name>")
    student = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="sat_results")
    hollihop_client_id = models.BigIntegerField(null=True, blank=True, db_index=True)
    student_name = models.CharField(max_length=255, help_text="As printed on the score report.")
    test_date = models.DateField(db_index=True)
    reading_writing = models.PositiveSmallIntegerField(null=True, blank=True)
    math = models.PositiveSmallIntegerField(null=True, blank=True)
    total = models.PositiveSmallIntegerField(null=True, blank=True)
    math_teacher = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    math_teacher_name = models.CharField(max_length=255, blank=True)
    english_teacher = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    english_teacher_name = models.CharField(max_length=255, blank=True)
    city = models.CharField(max_length=80, blank=True, db_index=True, help_text="V138: from the topic the report was posted in.")
    branch = models.CharField(max_length=120, blank=True, db_index=True,
                              help_text="V138: the branch (Hollihop office) of the student's group on the SAT date.")
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_INCOMPLETE, db_index=True)
    issues = models.JSONField(default=list, blank=True)
    manually_edited = models.BooleanField(default=False, help_text="A manager corrected it: new posts do not overwrite the scores.")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-test_date", "student_name"]
        constraints = [models.UniqueConstraint(fields=["identity_key", "test_date"], name="uniq_sat_result_sitting")]

    def __str__(self):
        return f"{self.student_name} · {self.test_date} · {self.total or '—'}"

    @property
    def is_complete(self):
        return self.status == self.STATUS_COMPLETE


class SatResultTopic(models.Model):
    """V138: a topic of the results group — one per city. The bot learns its Telegram name; a manager
    may give the city another label. Results posted in the topic get that city."""

    KIND_SAT = "sat"
    KIND_DTM = "dtm"
    KIND_SKIP = "skip"
    KIND_CHOICES = [(KIND_SAT, "SAT results"), (KIND_DTM, "University admissions (DTM)"), (KIND_SKIP, "Not read")]

    chat_id = models.BigIntegerField()
    topic_id = models.IntegerField()
    name = models.CharField(max_length=128, blank=True, help_text="The topic's name in Telegram.")
    city = models.CharField(max_length=80, blank=True, help_text="The city label; empty = the Telegram name.")
    kind = models.CharField(max_length=8, choices=KIND_CHOICES, blank=True,
                            help_text="Empty = from the name: a name with DTM/ДТМ is admissions, anything else SAT.")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["city", "name", "topic_id"]
        constraints = [models.UniqueConstraint(fields=["chat_id", "topic_id"], name="uniq_sat_result_topic")]

    def __str__(self):
        return self.label or f"Topic {self.topic_id}"

    @property
    def label(self):
        """The city name results get; the General topic is no city. "Online results DTM" → "Online"."""
        if self.city:
            return self.city
        if self.topic_id == 1 or self.name.strip().lower() == "general":
            return ""
        return topic_city(self.name)

    @property
    def effective_kind(self):
        return self.kind or topic_kind(self.name)


_DTM_WORDS = ("dtm", "дтм", "otm", "отм", "universit", "университет", "вуз", "admission", "qabul", "поступ")
_NOISE_WORDS = ("results", "result", "natijalar", "natija", "резалтс", "резалт", "результаты", "результат", "sat",
                "dtm", "дтм", "📊", "🏆", "-", "—", "|", "·")


def topic_kind(name):
    """A topic is about university admissions when its name says so (DTM, ДТМ, OTM…), else SAT."""
    text = str(name or "").lower()
    return SatResultTopic.KIND_DTM if any(word in text for word in _DTM_WORDS) else SatResultTopic.KIND_SAT


def topic_city(name):
    """The city in a topic name: "Tashkent results" → "Tashkent", "Онлайн резалтс ДТМ" → "Онлайн"."""
    words = [w for w in str(name or "").replace("_", " ").split() if w.lower().strip(".,:;!()[]") not in _NOISE_WORDS]
    return " ".join(words).strip(" -—|·")[:80] or str(name or "").strip()[:80]


class SatResultChange(models.Model):
    """V138: who changed which result, and from what to what."""

    result = models.ForeignKey(SatResult, null=True, blank=True, on_delete=models.SET_NULL, related_name="changes")
    student_name = models.CharField(max_length=255, blank=True)
    test_date = models.DateField(null=True, blank=True)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    action = models.CharField(max_length=40)
    before = models.JSONField(default=dict, blank=True)
    after = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-id"]

    def __str__(self):
        return f"{self.action} · {self.student_name} · {self.created_at:%d.%m.%Y}"


class SatResultImport(models.Model):
    """V132: a ZIP of a Telegram Desktop export of the results chat, uploaded by a manager."""

    STATUS_UPLOADED = "uploaded"
    STATUS_RUNNING = "running"
    STATUS_DONE = "done"
    STATUS_FAILED = "failed"
    STATUS_CHOICES = [(STATUS_UPLOADED, "Waiting"), (STATUS_RUNNING, "Importing"), (STATUS_DONE, "Done"), (STATUS_FAILED, "Failed")]

    file = models.FileField(upload_to=RandomUploadPath("sat_results/imports"), storage=PrivateStorage())
    original_name = models.CharField(max_length=255, blank=True)
    uploaded_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_UPLOADED)
    counts = models.JSONField(default=dict, blank=True)
    error = models.CharField(max_length=300, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
