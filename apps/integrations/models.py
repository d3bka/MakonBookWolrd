from __future__ import annotations

import uuid

from django.conf import settings
from django.db import models


class HollihopSyncState(models.Model):
    STATUS_IDLE = "idle"
    STATUS_SYNCING = "syncing"
    STATUS_SUCCESS = "success"
    STATUS_PARTIAL = "partial"
    STATUS_ERROR = "error"
    STATUS_DISABLED = "disabled"
    STATUS_CHOICES = [
        (STATUS_IDLE, "Idle"),
        (STATUS_SYNCING, "Syncing"),
        (STATUS_SUCCESS, "Success"),
        (STATUS_PARTIAL, "Partial failure"),
        (STATUS_ERROR, "Error"),
        (STATUS_DISABLED, "Disabled"),
    ]

    provider = models.CharField(max_length=30, default="hollihop", unique=True)
    last_attempt = models.DateTimeField(null=True, blank=True)
    last_successful_sync = models.DateTimeField(null=True, blank=True)
    last_status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_IDLE)
    last_error_safe = models.CharField(max_length=500, blank=True)
    students_synced = models.PositiveIntegerField(default=0)
    teachers_synced = models.PositiveIntegerField(default=0)
    managers_synced = models.PositiveIntegerField(default=0)
    classrooms_synced = models.PositiveIntegerField(default=0)
    memberships_synced = models.PositiveIntegerField(default=0)
    attendance_synced = models.PositiveIntegerField(default=0)
    lock_token = models.UUIDField(null=True, blank=True, editable=False)
    lock_expires_at = models.DateTimeField(null=True, blank=True)
    # V109: the container (host name) whose sync holds the lock; released when that Celery worker stops.
    lock_owner = models.CharField(max_length=200, blank=True, default="")

    # The first full Hollihop import is always explicit. Celery's periodic smart
    # reconciliation is a no-op until this flag is set by a successful manual
    # full synchronization. This makes local testing safe even when Celery Beat
    # is running against the same Hollihop tenant.
    initial_sync_completed = models.BooleanField(default=False)
    initial_sync_completed_at = models.DateTimeField(null=True, blank=True)
    last_incremental_sync = models.DateTimeField(null=True, blank=True)
    # Flexible persistent checkpoints/cursors for API deltas and low-frequency
    # safety sweeps. Stored as ISO timestamps / primitive values only.
    cursor_state = models.JSONField(default=dict, blank=True)

    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"Hollihop sync ({self.last_status})"


class HollihopSyncLog(models.Model):
    EVENT_CHOICES = [
        ("student_created", "Student created"),
        ("student_updated", "Student updated"),
        ("student_deactivated", "Student deactivated"),
        ("student_reactivated", "Student reactivated"),
        ("teacher_created", "Teacher created"),
        ("teacher_updated", "Teacher updated"),
        ("teacher_deactivated", "Teacher deactivated"),
        ("teacher_reactivated", "Teacher reactivated"),
        ("manager_created", "Manager created"),
        ("manager_updated", "Manager updated"),
        ("manager_deactivated", "Manager deactivated"),
        ("manager_reactivated", "Manager reactivated"),
        ("classroom_created", "Classroom created"),
        ("classroom_updated", "Classroom updated"),
        ("membership_added", "Membership added"),
        ("membership_removed", "Membership removed"),
        ("attendance_created", "Attendance created"),
        ("attendance_updated", "Attendance updated"),
        ("credentials_email_sent", "Credentials email sent"),
        ("credentials_sms_sent", "Credentials SMS sent"),
        ("sync_conflict", "Sync conflict"),
        ("sync_error", "Sync error"),
        ("webhook_received", "Webhook received"),
        ("smart_sync", "Smart sync cycle"),
        ("initial_sync_completed", "Initial sync completed"),
    ]
    event_type = models.CharField(max_length=40, choices=EVENT_CHOICES, db_index=True)
    entity_type = models.CharField(max_length=30, blank=True, db_index=True)
    external_id = models.CharField(max_length=100, blank=True, db_index=True)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="hollihop_sync_logs")
    classroom = models.ForeignKey("sat.Classroom", null=True, blank=True, on_delete=models.SET_NULL, related_name="hollihop_sync_logs")
    details = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["event_type", "created_at"], name="holli_log_type_date")]


class HollihopSyncConflict(models.Model):
    STATUS_PENDING = "pending"
    STATUS_RESOLVED = "resolved"
    STATUS_IGNORED = "ignored"
    STATUS_CHOICES = [(STATUS_PENDING, "Pending"), (STATUS_RESOLVED, "Resolved"), (STATUS_IGNORED, "Ignored")]

    external_type = models.CharField(max_length=30)
    external_id = models.CharField(max_length=100)
    display_name = models.CharField(max_length=255, blank=True)
    normalized_email = models.EmailField(blank=True)
    normalized_phone = models.CharField(max_length=32, blank=True)
    reason = models.CharField(max_length=500)
    candidate_user_ids = models.JSONField(default=list, blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_PENDING, db_index=True)
    resolved_user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="resolved_hollihop_conflicts")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-updated_at"]
        constraints = [models.UniqueConstraint(fields=["external_type", "external_id"], name="uniq_holli_conflict_object")]


class HollihopAttendance(models.Model):
    STATUS_PRESENT = "present"
    STATUS_ABSENT = "absent"
    STATUS_CHOICES = [(STATUS_PRESENT, "Present"), (STATUS_ABSENT, "Absent")]

    student = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="hollihop_attendance")
    classroom = models.ForeignKey("sat.Classroom", on_delete=models.CASCADE, related_name="hollihop_attendance")
    date = models.DateField(db_index=True)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES)
    description = models.CharField(max_length=1000, blank=True)
    accepted = models.BooleanField(null=True, blank=True)
    schedule_key = models.CharField(max_length=200, blank=True)
    external_key = models.CharField(max_length=300, unique=True)
    source = models.CharField(max_length=30, default="hollihop")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-date", "-id"]
        indexes = [
            models.Index(fields=["student", "date"], name="holli_att_student_date"),
            models.Index(fields=["classroom", "date"], name="holli_att_class_date"),
        ]


class HollihopCredentialDelivery(models.Model):
    STATUS_PENDING = "pending"
    STATUS_SENT = "sent"
    STATUS_PARTIAL = "partial"
    STATUS_FAILED = "failed"
    STATUS_NO_CONTACT = "no_contact"
    STATUS_CHOICES = [
        (STATUS_PENDING, "Pending"),
        (STATUS_SENT, "Sent"),
        (STATUS_PARTIAL, "Partially sent"),
        (STATUS_FAILED, "Failed"),
        (STATUS_NO_CONTACT, "No contact"),
    ]
    CHANNEL_CHOICES = [
        ("not_available", "Not available"),
        ("pending", "Pending"),
        ("sent", "Sent"),
        ("failed", "Failed"),
    ]

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="hollihop_credential_deliveries")
    overall_status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_PENDING, db_index=True)
    email_status = models.CharField(max_length=20, choices=CHANNEL_CHOICES, default="not_available")
    sms_status = models.CharField(max_length=20, choices=CHANNEL_CHOICES, default="not_available")
    email_error_safe = models.CharField(max_length=300, blank=True)
    sms_error_safe = models.CharField(max_length=300, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]


class CredentialCampaign(models.Model):
    """V105: one controlled sending of logins to people the Hollihop import created.

    A manager first sends to 1–3 chosen people (test), then starts the campaign. Celery
    sends in small batches; the manager can pause, resume or stop it. Each person gets
    at most one delivery: an atomic pending → sending switch guards against doubles.
    """

    STATUS_DRAFT = "draft"
    STATUS_RUNNING = "running"
    STATUS_PAUSED = "paused"
    STATUS_DONE = "done"
    STATUS_CANCELLED = "cancelled"
    STATUS_CHOICES = [
        (STATUS_DRAFT, "Not started"),
        (STATUS_RUNNING, "Sending"),
        (STATUS_PAUSED, "Paused"),
        (STATUS_DONE, "Finished"),
        (STATUS_CANCELLED, "Stopped"),
    ]

    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_DRAFT, db_index=True)
    roles = models.JSONField(default=list, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="+")
    test_sent_ok = models.PositiveIntegerField(default=0)
    total = models.PositiveIntegerField(default=0)
    sent = models.PositiveIntegerField(default=0)
    partial = models.PositiveIntegerField(default=0)
    failed = models.PositiveIntegerField(default=0)
    no_contact = models.PositiveIntegerField(default=0)
    last_user_id = models.PositiveIntegerField(default=0)
    last_error = models.CharField(max_length=300, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]

    @property
    def processed(self):
        return self.sent + self.partial + self.failed + self.no_contact

    @property
    def percent(self):
        return min(100, round(100 * self.processed / self.total)) if self.total else 0

    @property
    def is_active(self):
        return self.status in {self.STATUS_DRAFT, self.STATUS_RUNNING, self.STATUS_PAUSED}


# ---------------------------------------------------------------------------
# V128: Hollihop history for SAT results.
#
# The regular sync keeps only *current* groups and students in MakonBook. To say
# which teacher taught a student Math or English on the day of an SAT, we also need
# past groups and the students who already left. This archive stores just that:
# groups with their discipline, who taught each group when (schedule items) and
# when each student was in each group. It never creates classrooms or accounts.
# ---------------------------------------------------------------------------
class HollihopGroupHistory(models.Model):
    SUBJECT_MATH = "math"
    SUBJECT_ENGLISH = "english"
    SUBJECT_BOTH = "both"
    SUBJECT_NONE = "none"
    SUBJECT_CHOICES = [
        (SUBJECT_MATH, "Math"),
        (SUBJECT_ENGLISH, "English"),
        (SUBJECT_BOTH, "Math and English"),
        (SUBJECT_NONE, "Not SAT / ignore"),
    ]

    edunit_id = models.BigIntegerField(unique=True)
    name = models.CharField(max_length=255, blank=True)
    discipline = models.CharField(max_length=255, blank=True)
    status = models.CharField(max_length=40, blank=True)
    # Worked out from the discipline (and the name when the discipline is empty).
    subject = models.CharField(max_length=10, choices=SUBJECT_CHOICES, blank=True)
    # A manager's correction wins over the guess.
    subject_override = models.CharField(max_length=10, choices=SUBJECT_CHOICES, blank=True)
    is_sat = models.BooleanField(default=False, help_text="The discipline or the name mentions SAT.")
    office = models.CharField(max_length=120, blank=True, help_text="V138: the branch (Hollihop office) of the group.")
    classroom = models.ForeignKey("sat.Classroom", null=True, blank=True, on_delete=models.SET_NULL, related_name="hollihop_history")
    synced_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["name"]
        verbose_name = "Hollihop group (history)"
        verbose_name_plural = "Hollihop groups (history)"

    def __str__(self):
        return f"{self.name or self.edunit_id} · {self.discipline or '—'}"

    @property
    def effective_subject(self):
        return self.subject_override or self.subject


class HollihopTeacherPeriod(models.Model):
    """Who taught a Hollihop group and when (one row per schedule item and teacher)."""

    group = models.ForeignKey(HollihopGroupHistory, on_delete=models.CASCADE, related_name="teacher_periods")
    hollihop_teacher_id = models.BigIntegerField(db_index=True)
    teacher = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    teacher_name = models.CharField(max_length=255, blank=True)
    begin = models.DateField(null=True, blank=True)
    end = models.DateField(null=True, blank=True)

    class Meta:
        ordering = ["group_id", "begin"]


class HollihopStudyPeriod(models.Model):
    """When a student was in a Hollihop group (also kept after the student left)."""

    group = models.ForeignKey(HollihopGroupHistory, on_delete=models.CASCADE, related_name="study_periods")
    student_client_id = models.BigIntegerField(db_index=True)
    student_name = models.CharField(max_length=255, blank=True)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="hollihop_study_periods")
    status = models.CharField(max_length=40, blank=True)
    begin = models.DateField(null=True, blank=True)
    end = models.DateField(null=True, blank=True)
    synced_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["group_id", "student_client_id"]
        constraints = [
            models.UniqueConstraint(fields=["group", "student_client_id"], name="uniq_hollihop_study_period"),
        ]
