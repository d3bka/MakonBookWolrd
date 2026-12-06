from multiprocessing import context
from urllib import request

from django.shortcuts import render, redirect, get_object_or_404
from .models import *
from django.http import HttpResponse, HttpResponseForbidden, FileResponse, HttpResponseRedirect, Http404, JsonResponse
from apps.base.decorators import allowed_users
from django.contrib.auth.models import Group, User
from django.contrib.auth.decorators import login_required
from django.views.decorators.http import require_POST, require_GET
from django.views.decorators.csrf import ensure_csrf_cookie
from django.middleware.csrf import get_token
from django.conf import settings
from satmakon.settings import BASE_DIR
from .libs import calculator
from .answer_matching import check_english_answer, reference_answer
from .numeric_answer_matching import check_written_answer, normalize_written_value as _normalize_written_value_v5613
from .rich_text import is_makon, question_display, runner_question_fields
from .vocabulary_progress import (
    build_unit_progress_rows,
    get_vocabulary_summary,
    get_weak_words,
    record_word_review,
    sync_vocabulary_review_progress,
    sync_vocabulary_student_progress,
)
from django.utils import dateformat, timezone
from django.utils.translation import gettext
from django.utils.dateparse import parse_datetime
from datetime import timedelta, datetime
from .libs.certificate.certificate import create_certificate
from math import floor, ceil
from django.contrib import messages  # Added for user feedback
from apps.base.models import UserProfile
from django.core.cache import cache
from django.db.models import Q, Avg, Prefetch, Max, Sum
import json
import logging
import random
import re
import string
import uuid
from django.db.models import Count
from django.db.models.deletion import ProtectedError
from django.db import transaction, IntegrityError
from decimal import Decimal
from collections import defaultdict
from django.urls import reverse
from django.templatetags.static import static as static_url
from django.db import close_old_connections
from django.contrib.auth import authenticate, login, logout
from urllib.parse import urlparse, urlencode
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.html import strip_tags
from django.core.exceptions import ValidationError
from django.core.files.images import get_image_dimensions
from django.core.paginator import Paginator
from .support_forms import SupportTeacherSelfAvailabilityForm, SupportTeacherSelfProfileForm
from .student_goal_forms import StudentGoalProfileForm
from .test_icon_service import ensure_default_test_icon
from .student_workspace import student_workspace_context, should_use_student_workspace
from . import attempt_limits
from .attempt_limit_models import SatAttemptUse
from .student_access import (
    classroom_join_codes_enabled, free_practice_test_limit, is_active_satmakon_student, practice_library_url,
)
from apps.gamification.services import gamification_context, ensure_gamification_profile, record_vocabulary_review
from .roles import (
    can_run_exams,
    can_manage_classroom,
    is_manager as role_is_manager,
    is_platform_admin as role_is_platform_admin,
    is_support_teacher,
    is_teacher as role_is_teacher,
    support_teacher_profile as authoritative_support_teacher_profile,
)

logger = logging.getLogger(__name__)


try:
    from apps.apclasses.models import APExamEvent
except Exception:  # keeps SAT views import-safe if AP app is unavailable
    APExamEvent = None



def custom_round(number, base=0.4):
    if number % 1 >= base:
        return ceil(number)
    else:
        return floor(number)

@login_required(login_url='/login/')
@require_POST
def restart(request, pk):
    """Open a retake overview first; create a new attempt only on confirmation."""
    close_old_connections()
    user = request.user
    test = Test.objects.filter(name=pk).first()

    if not test:
        return HttpResponse(f"Test '{pk}' not found")

    classroom = _get_classroom_context_from_id(user, request.POST.get('classroom_id'), test_obj=test)
    if not _test_attempts_open(test, user):
        return _redirect_closed_test(request, test, classroom=classroom)

    if classroom is None and not user_has_test_access(user, test):
        return HttpResponse(f"Test '{pk}' is not assigned to your account.", status=403)

    if request.POST.get('confirm_start') != '1':
        return redirect(_retake_overview_url(test, classroom=classroom, section='full'))

    blocked_stage = None
    stage = None
    response = False
    limit_reached = False
    with transaction.atomic():
        User.objects.select_for_update().filter(pk=user.pk).first()

        active_same = _get_resumable_stage(user, test, classroom=classroom)
        if active_same:
            blocked_stage = active_same
        else:
            active_other = _find_other_resumable_regular_stage(
                user,
                test_obj=test,
                classroom=classroom,
            )
            if active_other:
                blocked_stage = active_other
            elif not attempt_limits.can_start(user, test):
                limit_reached = True
            else:
                # A full retake must be a genuinely new TestStage row. Reusing the
                # completed stage via resolve() can leave stale stage/runtime state
                # attached to the new launch and may bounce the user straight back
                # to the previous results page. Keep historical attempts immutable.
                previous_stage = _latest_regular_test_stage(user, test, classroom=classroom)
                previous_retake_count = int(getattr(previous_stage, 'retake_count', 0) or 0)
                # Generate and persist the UUID explicitly.  This keeps the launch
                # independent from database column defaults and makes the exact attempt
                # authoritative from the first redirect onward.
                fresh_attempt_id = uuid.uuid4()
                stage = TestStage.objects.create(
                    user=user,
                    test=test,
                    classroom=classroom,
                    test_type='regular',
                    stage=1,
                    mode='full_test',
                    retake_count=previous_retake_count + 1,
                    attempt_id=fresh_attempt_id,
                    attempt_started_at=timezone.now(),
                )
                response = True
                attempt_limits.record(user, test, stage.attempt_id, SatAttemptUse.SOURCE_RETAKE)
                _apply_stage_integrity_config(
                    stage,
                    _requested_integrity_config(request, test, classroom),
                    reset_count=True,
                )
                logger.info(
                    'SAT fresh retake created user=%s test=%s stage_id=%s attempt_id=%s mode=%s stage=%s',
                    user.pk, test.pk, stage.pk, stage.attempt_id, stage.mode, stage.stage,
                )

    if blocked_stage:
        messages.warning(
            request,
            f"Finish or resume {blocked_stage.test.name} before starting another test attempt."
        )
        return redirect(_resumable_stage_module_url(blocked_stage))

    if limit_reached:
        return redirect(attempt_limits.limit_url(test))

    if response:
        _bind_active_attempt(request, stage)
        return redirect(_attempt_module_url(test, stage.attempt_id))

    user_group = 'OFFLINE' if user.groups.filter(name='OFFLINE').exists() else 'Standard'
    return render(request, 'sat/retake_limit_exceeded.html', {
        'test_name': pk,
        'section': None,
        'retakes_used': stage.retake_count if stage else 0,
        'max_retakes': stage.get_max_retakes() if stage else None,
        'user_group': user_group,
        'classroom': classroom,
    })



def normalize_written_value(value):
    # V5613: one shared parser for all Math student-produced responses.
    return _normalize_written_value_v5613(value)


def _normalize_written_token(value):
    # Compatibility alias retained for older imports/debug helpers.
    return _normalize_written_value_v5613(value)


def check_written(response, answer):
    return check_written_answer(response, answer)



def is_member(user, names):
    for name in names:
        if user.groups.filter(name__iexact=name).exists():
            return True
    return False


def _normalize_test_section(section):
    return str(section or '').strip().lower()


def _normalize_test_module(module):
    module = str(module or '').strip().lower()
    if module in ['module_1', 'module-1', 'module 1', '1']:
        return 'm1'
    if module in ['module_2', 'module-2', 'module 2', '2']:
        return 'm2'
    return module


def _module_db_name(module):
    module = _normalize_test_module(module)
    if module == 'm1':
        return 'module_1'
    if module == 'm2':
        return 'module_2'
    return module


def _approved_student_memberships(user):
    if not user.is_authenticated:
        return ClassroomMembership.objects.none()
    return ClassroomMembership.objects.filter(
        user=user,
        role='student',
        status='approved',
        classroom__is_active=True,
    ).select_related('classroom').prefetch_related('section_access')


def _first_classroom_membership_for_section(user, section):
    for membership in _approved_student_memberships(user):
        if get_membership_section_access_map(membership).get(section):
            return membership
    return None


def _user_is_restricted_classroom_student(user):
    return _approved_student_memberships(user).exists() and not is_teacher(user)


def _redirect_or_deny_classroom_section(request, section, route_name, denied_message):
    if not _user_is_restricted_classroom_student(request.user):
        return None

    membership = _first_classroom_membership_for_section(request.user, section)
    if not membership:
        return classroom_access_denied(request, message=denied_message)

    return redirect(route_name, classroom_id=membership.classroom_id)


def _normalize_live_test_answer(question, section, value):
    """Bound and normalize live answers before they are persisted.

    Multiple-choice questions accept only A-D (or blank). Open responses keep the
    student's text, but cap it so a forged request cannot store unbounded payloads.
    """
    if value is None:
        return None

    section = _normalize_test_section(section)
    if section == 'english' and getattr(question, 'is_open_text', False):
        text = str(value).replace('\x00', '').strip()
        return text[:4000] or None
    if section == 'math' and bool(getattr(question, 'written', False)):
        text = str(value).replace('\x00', '').strip()
        return text[:120] or None

    choice = str(value).strip().upper()
    return choice if choice in {'A', 'B', 'C', 'D'} else None


def _validate_regular_module_answers(test_obj, section, module, answers):
    section = _normalize_test_section(section)
    module = _normalize_test_module(module)
    module_db = _module_db_name(module)

    if section not in ['english', 'math'] or module not in ['m1', 'm2']:
        return False, 'Invalid section/module.', []

    question_model = English_Question if section == 'english' else Math_Question
    question_map = question_model.objects.filter(
        test=test_obj,
        module=module_db,
    ).in_bulk()
    expected_ids = set(question_map)

    if not expected_ids:
        return False, 'No questions exist for this test module.', []

    if not isinstance(answers, list):
        return False, 'answers must be a list.', []

    submitted_ids = []
    canonical_answers = []
    for item in answers:
        if not isinstance(item, dict):
            return False, 'Every answer must be an object.', []

        question_id = item.get('questionID') or item.get('question_id') or item.get('id')
        if question_id in [None, '']:
            return False, 'Every answer must include questionID.', []

        try:
            question_id = int(question_id)
        except (TypeError, ValueError):
            return False, 'Invalid question ID.', []

        question = question_map.get(question_id)
        if question is None:
            return False, 'One or more answers do not belong to this test module.', []

        try:
            time_spent = max(int(item.get('time_spent', 0) or 0), 0)
        except (TypeError, ValueError):
            time_spent = 0

        submitted_ids.append(question_id)
        canonical_answers.append({
            'questionID': question_id,
            'answer': _normalize_live_test_answer(question, section, item.get('answer')),
            'time_spent': min(time_spent, 24 * 60 * 60),
        })

    if len(submitted_ids) != len(set(submitted_ids)):
        return False, 'Duplicate question IDs are not allowed.', []

    submitted_id_set = set(submitted_ids)
    missing_ids = expected_ids - submitted_id_set
    if missing_ids:
        return False, 'Submitted answers do not cover every question in this test module.', []

    return True, '', canonical_answers


def _validate_makeup_module_answers(makeup_test, section, module, answers):
    """Validate a Makeup module against its explicit question membership."""
    section = _normalize_test_section(section)
    module = _normalize_test_module(module)
    if section not in {'english', 'math'} or module not in {'m1', 'm2'}:
        return False, 'Invalid section/module.', []
    questions = makeup_test.get_module_questions(section, _module_db_name(module))
    question_map = {question.id: question for question in (questions or [])}
    if not question_map:
        return False, 'No questions exist for this makeup module.', []
    if not isinstance(answers, list):
        return False, 'answers must be a list.', []
    seen, canonical = set(), []
    for item in answers:
        if not isinstance(item, dict):
            return False, 'Every answer must be an object.', []
        raw_id = item.get('questionID') or item.get('question_id') or item.get('id')
        try:
            question_id = int(raw_id)
        except (TypeError, ValueError):
            return False, 'Invalid question ID.', []
        question = question_map.get(question_id)
        if question is None:
            return False, 'One or more answers do not belong to this makeup module.', []
        if question_id in seen:
            return False, 'Duplicate question IDs are not allowed.', []
        seen.add(question_id)
        try:
            time_spent = max(int(item.get('time_spent', 0) or 0), 0)
        except (TypeError, ValueError):
            time_spent = 0
        canonical.append({
            'questionID': question_id,
            'answer': _normalize_live_test_answer(question, section, item.get('answer')),
            'time_spent': min(time_spent, 24 * 60 * 60),
        })
    if set(seen) != set(question_map):
        return False, 'Submitted answers do not cover every question in this makeup module.', []
    return True, '', canonical


def _question_model_for_section(section):
    section = _normalize_test_section(section)
    if section == 'english':
        return English_Question
    if section == 'math':
        return Math_Question
    return None


def _module_questions_queryset(test_obj, section, module):
    question_model = _question_model_for_section(section)
    if question_model is None:
        return None
    return question_model.objects.filter(
        test=test_obj,
        module=_module_db_name(module),
    ).order_by('number', 'id')


def _module_duration_seconds(user, section):
    """Return module duration while avoiding repeated group/profile queries.

    Test library cards and the pre-test cover ask for both subjects several
    times. Cache the result on the request-scoped User instance so those calls
    become pure Python after the first lookup.
    """
    section = _normalize_test_section(section)
    default_seconds = 1920 if section == 'english' else 2100
    cache = getattr(user, '_makon_module_duration_cache', None)
    if cache is None:
        cache = {}
        user._makon_module_duration_cache = cache
    if section in cache:
        return cache[section]

    offline = getattr(user, '_makon_offline_group', None)
    if offline is None:
        offline = bool(user.is_authenticated and user.groups.filter(name='OFFLINE').exists())
        user._makon_offline_group = offline

    value = default_seconds
    if offline:
        profile = getattr(user, '_makon_duration_profile', None)
        if profile is None:
            profile, _ = UserProfile.objects.get_or_create(user=user)
            user._makon_duration_profile = profile
        if section == 'english':
            value = max(int(profile.get_english_time_seconds() or default_seconds), 1)
        elif section == 'math':
            value = max(int(profile.get_math_time_seconds() or default_seconds), 1)

    cache[section] = value
    return value


def _safe_json_list(value, expected_length=None, default_factory=list):
    if not isinstance(value, list):
        value = default_factory()
    if expected_length is not None:
        value = list(value[:expected_length])
        while len(value) < expected_length:
            fallback = default_factory()
            value.append(fallback[len(value)] if len(fallback) > len(value) else None)
    return value


def _canonical_partial_module_answers(test_obj, section, module, answers):
    """Validate an autosave payload without requiring every question.

    Final submission still uses ``_validate_regular_module_answers`` and requires
    all question IDs. Drafts may be partial, but may never reference another test
    or module.
    """
    section = _normalize_test_section(section)
    module = _normalize_test_module(module)
    question_model = _question_model_for_section(section)
    if question_model is None or module not in {'m1', 'm2'}:
        return False, 'Invalid section/module.', []

    question_map = question_model.objects.filter(
        test=test_obj,
        module=_module_db_name(module),
    ).in_bulk()
    expected_ids = set(question_map)
    if not expected_ids:
        return False, 'No questions exist for this test module.', []

    if not isinstance(answers, list):
        return False, 'answers must be a list.', []

    seen = set()
    canonical = []
    for item in answers:
        if not isinstance(item, dict):
            return False, 'Every answer must be an object.', []
        question_id = item.get('questionID') or item.get('question_id') or item.get('id')
        if question_id in [None, '']:
            continue
        try:
            question_id = int(question_id)
        except (TypeError, ValueError):
            return False, 'Invalid question ID.', []
        if question_id not in expected_ids:
            return False, 'One or more answers do not belong to this test module.', []
        if question_id in seen:
            return False, 'Duplicate question IDs are not allowed.', []
        seen.add(question_id)
        try:
            time_spent = max(int(item.get('time_spent', 0) or 0), 0)
        except (TypeError, ValueError):
            time_spent = 0
        canonical.append({
            'questionID': question_id,
            'answer': _normalize_live_test_answer(question_map[question_id], section, item.get('answer')),
            'time_spent': min(time_spent, 24 * 60 * 60),
        })
    return True, '', canonical


def _canonical_partial_makeup_answers(makeup_test, section, module, answers):
    section = _normalize_test_section(section)
    module = _normalize_test_module(module)
    if section not in {'english', 'math'} or module not in {'m1', 'm2'}:
        return False, 'Invalid section/module.', []
    questions = makeup_test.get_module_questions(section, _module_db_name(module))
    question_map = {question.id: question for question in (questions or [])}
    if not question_map:
        return False, 'No questions exist for this makeup module.', []
    if not isinstance(answers, list):
        return False, 'answers must be a list.', []
    seen, canonical = set(), []
    for item in answers:
        if not isinstance(item, dict):
            return False, 'Every answer must be an object.', []
        raw_id = item.get('questionID') or item.get('question_id') or item.get('id')
        if raw_id in [None, '']:
            continue
        try:
            question_id = int(raw_id)
        except (TypeError, ValueError):
            return False, 'Invalid question ID.', []
        question = question_map.get(question_id)
        if question is None:
            return False, 'One or more answers do not belong to this makeup module.', []
        if question_id in seen:
            return False, 'Duplicate question IDs are not allowed.', []
        seen.add(question_id)
        try:
            time_spent = max(int(item.get('time_spent', 0) or 0), 0)
        except (TypeError, ValueError):
            time_spent = 0
        canonical.append({
            'questionID': question_id,
            'answer': _normalize_live_test_answer(question, section, item.get('answer')),
            'time_spent': min(time_spent, 24 * 60 * 60),
        })
    return True, '', canonical


def _ensure_makeup_module_draft(stage, section, module):
    duration_seconds = _module_duration_seconds(stage.user, section)
    draft, _ = MakeupTestModuleDraft.objects.get_or_create(
        user=stage.user,
        makeup_test=stage.makeup_test,
        attempt_id=stage.attempt_id,
        section=_normalize_test_section(section),
        module=_normalize_test_module(module),
        defaults={'deadline_at': timezone.now() + timedelta(seconds=duration_seconds)},
    )
    if not draft.deadline_at:
        draft.deadline_at = timezone.now() + timedelta(seconds=duration_seconds)
        draft.save(update_fields=['deadline_at', 'updated_at'])
    return draft


def _complete_makeup_answers_from_draft(makeup_test, section, module, draft):
    questions = list(makeup_test.get_module_questions(section, _module_db_name(module)) or [])
    lookup = {
        int(item.get('questionID')): item
        for item in (draft.answers or [])
        if isinstance(item, dict) and str(item.get('questionID', '')).isdigit()
    }
    return [
        {
            'questionID': question.id,
            'answer': lookup.get(question.id, {}).get('answer'),
            'time_spent': max(int(lookup.get(question.id, {}).get('time_spent', 0) or 0), 0),
        }
        for question in questions
    ]


def _makeup_redirect_url(makeup_test, stage):
    sequence = get_makeup_test_sequence(makeup_test)
    if 1 <= stage.stage <= len(sequence):
        return reverse('makeup_test_module_root', kwargs={'pk': makeup_test.name})
    return reverse('student_dashboard_root')


def _submit_makeup_module_locked(stage, section, module, canonical_answers):
    existing = TestModule.objects.filter(
        user=stage.user,
        makeup_test=stage.makeup_test,
        test_type='makeup',
        section=section,
        module=module,
        attempt_id=stage.attempt_id,
    ).first()
    if existing:
        return existing, False
    module_obj = TestModule.objects.create(
        user=stage.user,
        makeup_test=stage.makeup_test,
        test_type='makeup',
        section=section,
        module=module,
        attempt_id=stage.attempt_id,
        answers=json.dumps({'answers': canonical_answers}),
    )
    MakeupTestModuleDraft.objects.filter(
        user=stage.user,
        makeup_test=stage.makeup_test,
        attempt_id=stage.attempt_id,
        section=section,
        module=module,
    ).delete()
    stage.stage += 1
    stage.save(update_fields=['stage', 'updated_at'])
    return module_obj, True


def _makeup_module_runtime(stage, section, module, questions):
    draft = _ensure_makeup_module_draft(stage, section, module)
    if _draft_remaining_seconds(draft) > 0:
        return {
            'redirect_url': None,
            'context': {
                'attempt_id': stage.attempt_id,
                'time_remaining_seconds': _draft_remaining_seconds(draft),
                'test_session_state': _draft_state_payload(draft, list(questions)),
                'draft_save_url': reverse('save_test_module_draft'),
            },
        }
    with transaction.atomic():
        locked = TestStage.objects.select_for_update().select_related('makeup_test').get(pk=stage.pk)
        sequence = get_makeup_test_sequence(locked.makeup_test)
        current = sequence[locked.stage - 1] if 1 <= locked.stage <= len(sequence) else None
        if locked.attempt_id != stage.attempt_id or current != (section, module):
            return {'redirect_url': _makeup_redirect_url(locked.makeup_test, locked), 'context': {}}
        canonical = _complete_makeup_answers_from_draft(locked.makeup_test, section, module, draft)
        _submit_makeup_module_locked(locked, section, module, canonical)
        redirect_url = _makeup_redirect_url(locked.makeup_test, locked)
    return {'redirect_url': redirect_url, 'context': {}}


def _regular_module_redirect_url(test_obj, stage, classroom=None):
    current_step = get_current_test_step(stage)
    if current_step is None:
        return _results_url_for_test(
            test_obj,
            classroom=classroom,
            attempt_id=getattr(stage, 'attempt_id', None),
        )
    return _attempt_module_url(test_obj, stage.attempt_id)


def _ensure_regular_module_draft(stage, section, module, classroom=None):
    duration_seconds = _module_duration_seconds(stage.user, section)
    draft, created = TestModuleDraft.objects.get_or_create(
        user=stage.user,
        test=stage.test,
        classroom=classroom,
        attempt_id=stage.attempt_id,
        section=_normalize_test_section(section),
        module=_normalize_test_module(module),
        defaults={
            'deadline_at': timezone.now() + timedelta(seconds=duration_seconds),
        },
    )
    if not draft.deadline_at:
        draft.deadline_at = timezone.now() + timedelta(seconds=duration_seconds)
        draft.save(update_fields=['deadline_at', 'updated_at'])
    return draft


SAT_DEADLINE_SUBMIT_GRACE_SECONDS = 30


def _draft_remaining_seconds(draft):
    return max(ceil((draft.deadline_at - timezone.now()).total_seconds()), 0)


# An unfinished attempt the student walked away from without answering a single
# question: its module's time ran out well before they came back, or it hasn't
# been touched for a day. Resuming it would only submit it straight away and
# show a result of 0 (an old attempt from the previous site, typically), so it
# is discarded and a fresh attempt starts. An attempt with any answer is never
# discarded: it continues (or is scored) as before.
SAT_ABANDONED_AFTER_DEADLINE = timedelta(minutes=30)
SAT_ABANDONED_IDLE = timedelta(days=1)


def _has_given_answer(value):
    if isinstance(value, dict):
        value = value.get('answer')
    return value is not None and str(value).strip() != ''


def _abandoned_unanswered_stage(stage, now=None):
    if stage is None or getattr(stage, 'test_type', 'regular') != 'regular':
        return False
    step = get_current_test_step(stage)
    if step is None:
        return False
    now = now or timezone.now()
    drafts = list(TestModuleDraft.objects.filter(user=stage.user, test=stage.test, attempt_id=stage.attempt_id))
    section, module = step
    current = next(
        (
            draft for draft in drafts
            if _normalize_test_section(draft.section) == _normalize_test_section(section)
            and _normalize_test_module(draft.module) == _normalize_test_module(module)
        ),
        None,
    )
    expired_while_away = bool(current and current.deadline_at and current.deadline_at + SAT_ABANDONED_AFTER_DEADLINE <= now)
    last_touched = max(
        [moment for moment in [stage.updated_at, stage.created_at] + [draft.updated_at for draft in drafts] if moment],
        default=None,
    )
    idle = bool(last_touched and last_touched + SAT_ABANDONED_IDLE <= now)
    if not (expired_while_away or idle):
        return False
    if any(_has_given_answer(answer) for draft in drafts for answer in (draft.answers or [])):
        return False
    for submitted in TestModule.objects.filter(user=stage.user, test=stage.test, attempt_id=stage.attempt_id).only('answers'):
        if any(_has_given_answer(answer) for answer in _safe_answers_list(submitted.answers)):
            return False
    return True


def _discard_abandoned_stage(request, stage):
    """Remove an abandoned, unanswered attempt (see _abandoned_unanswered_stage)."""
    attempt_scope = {'user': stage.user, 'test': stage.test, 'attempt_id': stage.attempt_id}
    with transaction.atomic():
        TestModuleDraft.objects.filter(**attempt_scope).delete()
        TestModule.objects.filter(**attempt_scope).delete()
        TestReview.objects.filter(score__isnull=True, **attempt_scope).delete()
        attempt_limits.refund(stage.user, stage.test, stage.attempt_id)
        stage.delete()
    _clear_bound_active_attempt(request, stage.test, stage.attempt_id)


def _deadline_snapshot_recovery_allowed(draft, payload, now=None):
    """Accept only a frozen near-deadline snapshot that arrived slightly late.

    The browser freezes the UI at 0:00 and sends the final snapshot immediately,
    but a slow network can deliver that POST after ``deadline_at``. Without a
    narrow grace window the regular/makeup path discarded answers changed since
    the last autosave. The declared deadline must match the server draft, and the
    request must arrive very shortly after expiry.
    """
    now = now or timezone.now()
    if now > draft.deadline_at + timedelta(seconds=SAT_DEADLINE_SUBMIT_GRACE_SECONDS):
        return False
    try:
        client_deadline = int(payload.get('client_deadline_at') or 0)
        client_submitted = int(payload.get('client_submitted_at') or 0)
    except (TypeError, ValueError):
        return False
    if not client_deadline or not client_submitted:
        return False
    server_deadline = int(draft.deadline_at.timestamp() * 1000)
    if abs(client_deadline - server_deadline) > 5000:
        return False
    # v5603 submits client_submitted_at on the server-anchored monotonic clock.
    # Permit a tiny transport/scheduling tolerance, but not an answer snapshot
    # created well after the deadline.
    return client_submitted <= server_deadline + 2000


def _draft_state_payload(draft, questions):
    question_ids = [question.id for question in questions]
    answer_lookup = {
        int(item.get('questionID')): item
        for item in (draft.answers or [])
        if isinstance(item, dict) and str(item.get('questionID', '')).isdigit()
    }
    answers = []
    time_spent = []
    for question_id in question_ids:
        item = answer_lookup.get(question_id, {})
        answers.append(item.get('answer'))
        try:
            time_spent.append(max(int(item.get('time_spent', 0) or 0), 0))
        except (TypeError, ValueError):
            time_spent.append(0)

    def normalize_nested(value):
        if not isinstance(value, list):
            return [[] for _ in question_ids]
        rows = []
        for item in value[:len(question_ids)]:
            rows.append(item if isinstance(item, list) else [])
        rows.extend([[] for _ in range(len(question_ids) - len(rows))])
        return rows

    def normalize_flags(value):
        if not isinstance(value, list):
            return [False for _ in question_ids]
        flags = [bool(item) for item in value[:len(question_ids)]]
        flags.extend([False for _ in range(len(question_ids) - len(flags))])
        return flags

    return {
        'answers': answers,
        'timeSpent': time_spent,
        'eliminatedChoices': normalize_nested(draft.eliminated_choices),
        'markedForReview': normalize_flags(draft.marked_for_review),
        'currentQuestionIndex': min(
            max(int(draft.current_question_index or 0), 0),
            max(len(question_ids) - 1, 0),
        ),
        'deadlineAt': int(draft.deadline_at.timestamp() * 1000),
        # The browser must never compare the absolute server deadline against its
        # own wall clock directly. Student devices can be several minutes ahead or
        # behind, which used to make modules auto-submit early (or immediately).
        'serverNow': int(timezone.now().timestamp() * 1000),
        'updatedAt': int((draft.updated_at or draft.created_at or timezone.now()).timestamp() * 1000),
    }


def _complete_answers_from_draft(test_obj, section, module, draft):
    questions = list(_module_questions_queryset(test_obj, section, module) or [])
    lookup = {
        int(item.get('questionID')): item
        for item in (draft.answers or [])
        if isinstance(item, dict) and str(item.get('questionID', '')).isdigit()
    }
    completed = []
    for question in questions:
        item = lookup.get(question.id, {})
        completed.append({
            'questionID': question.id,
            'answer': item.get('answer'),
            'time_spent': max(int(item.get('time_spent', 0) or 0), 0),
        })
    return completed



def _regular_module_runtime(stage, section, module, questions, classroom=None):
    """Return render state or a redirect URL when the server timer expired."""
    draft = _ensure_regular_module_draft(stage, section, module, classroom=classroom)
    if _draft_remaining_seconds(draft) > 0:
        return {
            'draft': draft,
            'redirect_url': None,
            'context': {
                'attempt_id': stage.attempt_id,
                'time_remaining_seconds': _draft_remaining_seconds(draft),
                'test_session_state': _draft_state_payload(draft, list(questions)),
                'draft_save_url': reverse('save_test_module_draft'),
            },
        }

    with transaction.atomic():
        locked_stage = TestStage.objects.select_for_update().get(pk=stage.pk)
        if locked_stage.attempt_id != stage.attempt_id or get_current_test_step(locked_stage) != (section, module):
            return {
                'draft': draft,
                'redirect_url': _regular_module_redirect_url(locked_stage.test, locked_stage, classroom),
                'context': {},
            }
        canonical_answers = _complete_answers_from_draft(
            locked_stage.test, section, module, draft
        )
        _submit_regular_module_locked(
            locked_stage,
            locked_stage.test,
            classroom,
            section,
            module,
            canonical_answers,
        )
        redirect_url = _regular_module_redirect_url(locked_stage.test, locked_stage, classroom)

    return {'draft': draft, 'redirect_url': redirect_url, 'context': {}}

def _submit_regular_module_locked(stage, test_obj, classroom, section, module, canonical_answers):
    """Idempotently submit a module while the caller holds a stage row lock."""
    existing = TestModule.objects.filter(
        user=stage.user,
        test=test_obj,
        classroom=classroom,
        test_type='regular',
        section=section,
        module=module,
        attempt_id=stage.attempt_id,
    ).first()
    if existing:
        return existing, False

    module_obj = TestModule.objects.create(
        user=stage.user,
        test=test_obj,
        classroom=classroom,
        test_type='regular',
        section=section,
        module=module,
        attempt_id=stage.attempt_id,
        answers=json.dumps({'answers': canonical_answers}),
    )
    TestModuleDraft.objects.filter(
        user=stage.user,
        test=test_obj,
        attempt_id=stage.attempt_id,
        section=section,
        module=module,
    ).delete()
    finished = advance_test_stage(stage)
    if not finished:
        _maybe_schedule_subject_break(stage, section)
    return module_obj, True


SAT_TEST_RUN_MODES = {
    'full_test',
    'rw_only',
    'math_only',
    'single_english_m1',
    'single_english_m2',
    'single_math_m1',
    'single_math_m2',
}


def _normalize_test_run_mode(value, default='full_test'):
    value = str(value or '').strip().lower()
    return value if value in SAT_TEST_RUN_MODES else default


def _infer_test_run_mode_from_slots(slots):
    """Infer a V54/V55 run mode from submitted module slots.

    Older attempts may no longer have a TestStage row for their historical
    ``attempt_id`` because legacy retakes reused the stage row. TestModule is
    immutable per attempt, so it is the reliable fallback for History.
    """
    normalized = {
        (_normalize_test_section(section), _normalize_test_module(module))
        for section, module in (slots or set())
    }
    normalized.discard(('', ''))

    english = {module for section, module in normalized if section == 'english'}
    math = {module for section, module in normalized if section == 'math'}

    if english and math:
        return 'full_test'
    if english:
        if english == {'m1'}:
            return 'single_english_m1'
        if english == {'m2'}:
            return 'single_english_m2'
        return 'rw_only'
    if math:
        if math == {'m1'}:
            return 'single_math_m1'
        if math == {'m2'}:
            return 'single_math_m2'
        return 'math_only'
    return 'full_test'


def _test_run_mode_label(mode):
    labels = {
        'full_test': 'Full Test',
        'rw_only': 'Reading & Writing',
        'math_only': 'Math',
        'single_english_m1': 'RW Module 1',
        'single_english_m2': 'RW Module 2',
        'single_math_m1': 'Math Module 1',
        'single_math_m2': 'Math Module 2',
    }
    return labels.get(_normalize_test_run_mode(mode), 'Full Test')


def _attempt_run_mode(user, test_obj, attempt_id, classroom=None):
    if not attempt_id:
        return 'full_test'
    stage = (
        TestStage.objects
        .filter(
            user=user,
            test=test_obj,
            attempt_id=attempt_id,
            **_classroom_scope_filter(classroom),
        )
        .order_by('-updated_at', '-id')
        .first()
    )
    if stage:
        return _normalize_test_run_mode(getattr(stage, 'mode', None), 'full_test')

    slots = _attempt_module_slots(
        user,
        test_obj,
        attempt_id,
        classroom=classroom,
    )
    return _infer_test_run_mode_from_slots(slots)


def _snapshot_review_attempt_metadata(review, user, test_obj, attempt_id, classroom=None, *, save=True):
    """Copy mutable TestStage metadata onto the immutable TestReview row."""
    if not review or not attempt_id:
        return []

    stage = (
        TestStage.objects
        .filter(
            user=user,
            test=test_obj,
            attempt_id=attempt_id,
            test_type='regular',
            **_classroom_scope_filter(classroom),
        )
        .order_by('-updated_at', '-id')
        .first()
    )

    run_mode = (
        _normalize_test_run_mode(getattr(stage, 'mode', None), 'full_test')
        if stage
        else _attempt_run_mode(user, test_obj, attempt_id, classroom=classroom)
    )
    integrity_mode = str(getattr(stage, 'integrity_mode', '') or '').strip().lower() if stage else 'unknown'
    if integrity_mode not in {'off', 'standard', 'strict'}:
        integrity_mode = 'unknown'

    values = {
        'run_mode': run_mode,
        'attempt_started_at': (getattr(stage, 'attempt_started_at', None) or getattr(stage, 'created_at', None)) if stage else None,
        'integrity_mode': integrity_mode,
        'integrity_violation_count': int(getattr(stage, 'integrity_violation_count', 0) or 0) if stage else 0,
        'integrity_fullscreen_required': bool(getattr(stage, 'integrity_fullscreen_required', False)) if stage else False,
        'integrity_terminated': bool(getattr(stage, 'integrity_terminated_at', None)) if stage else False,
    }

    changed = []
    for field, value in values.items():
        if getattr(review, field, None) != value:
            setattr(review, field, value)
            changed.append(field)

    if save and changed:
        review.save(update_fields=changed)
    return changed


def _score_mode_for_run_mode(test_obj, run_mode):
    run_mode = _normalize_test_run_mode(run_mode)
    if run_mode in {'rw_only', 'single_english_m1', 'single_english_m2'}:
        return 'ebrw_only'
    if run_mode in {'math_only', 'single_math_m1', 'single_math_m2'}:
        return 'math_only'
    return get_test_mode(test_obj)


def _required_modules_for_test(test_obj, mode='full_test'):
    return get_test_sequence(test_obj, mode=mode)


def _section_submission_status(required_modules, missing_modules):
    """Return completion flags for only the modules a test actually contains.

    Older result views hard-coded m1+m2 for both sections. That marked a legitimate
    one-module test as incomplete even when every required module was submitted.
    """
    required = {
        (_normalize_test_section(section), _normalize_test_module(module))
        for section, module in (required_modules or [])
    }
    missing = {
        tuple(str(item).split('_', 1))
        for item in (missing_modules or [])
        if '_' in str(item)
    }

    def complete(section):
        slots = {slot for slot in required if slot[0] == section}
        return bool(slots) and not any(slot in missing for slot in slots)

    return {
        'english': complete('english'),
        'math': complete('math'),
        'total': bool(required) and not missing,
    }


def _module_totals_for_run(test_obj, required_modules):
    """Question counts per module, only for the modules this attempt actually ran.

    Modules outside the run (e.g. M2 in a single-module practice) count as
    absent, so the calculator projects the section from what was taken instead
    of scoring the missing module as 0 correct.
    """
    from .guest_views import get_event_question_totals

    totals = get_event_question_totals(test_obj)
    taken = {(section, module) for section, module in required_modules}
    for section in ('english', 'math'):
        for module in ('m1', 'm2'):
            if (section, module) not in taken:
                totals[section][module] = 0
    return totals


def _score_from_counts(test_mode, correct_counts, totals=None):
    """One SAT scoring engine for practice, homework, events and placement.

    With ``totals`` the counts are normalised to the calculator's 27/27/22/22
    module sizes exactly like Guest/Event attempts, so the same answers always
    give the same score. Standard 27/22 tests are unchanged by normalisation.
    """
    if totals is not None:
        from .guest_views import regular_score_from_counts

        return regular_score_from_counts(test_mode, correct_counts, totals)
    if test_mode == 'full':
        return calculator.get_total(
            correct_counts['english']['m1'],
            correct_counts['english']['m2'],
            correct_counts['math']['m1'],
            correct_counts['math']['m2']
        )

    if test_mode == 'ebrw_only':
        english_score, english_range = calculator.get_english(
            correct_counts['english']['m1'],
            correct_counts['english']['m2']
        )
        return {
            'total': english_score,
            'range_total': english_range,
            'sections': {
                'english': {'score': english_score, 'range': english_range},
                'math': None,
            }
        }

    if test_mode == 'math_only':
        math_score, math_range = calculator.get_math(
            correct_counts['math']['m1'],
            correct_counts['math']['m2']
        )
        return {
            'total': math_score,
            'range_total': math_range,
            'sections': {
                'english': None,
                'math': {'score': math_score, 'range': math_range},
            }
        }

    return {
        'total': 0,
        'range_total': {'lower': 0, 'upper': 0},
        'sections': {
            'english': None,
            'math': None,
        }
    }


# Removed shadowed legacy definition: user_has_test_access (clean v5604)





def _test_attempts_open(test_obj, user=None):
    """Return whether an authenticated user may run the test.

    ``Test.is_available`` gates the normal authenticated SAT portal, including
    classroom teachers and support teachers. Guest Mode is controlled by its
    GlobalEvent window and remains independent. Only explicit platform QA/admin
    roles (superuser/staff/Admin/Tester/Manager) may bypass a closed test.
    """
    if not test_obj:
        return False
    if getattr(test_obj, 'is_available', True):
        return True
    if not user or not getattr(user, 'is_authenticated', False):
        return False
    return bool(
        getattr(user, 'is_superuser', False)
        or getattr(user, 'is_staff', False)
        or is_member(user, ['Admin', 'Tester'])
        or is_manager(user)
    )


def _test_closed_redirect_url(classroom=None):
    return reverse('practice_tests_root')


def _closed_test_json(test_obj, *, classroom=None):
    return JsonResponse({
        'ok': False,
        'error': f"{test_obj.name} is currently closed by an administrator.",
        'test_closed': True,
        'redirect_url': _test_closed_redirect_url(classroom),
    }, status=423)


def _redirect_closed_test(request, test_obj, *, classroom=None):
    messages.warning(
        request,
        f"{test_obj.name} is currently closed. Your existing progress is preserved and can be resumed if the test is reopened.",
    )
    return redirect(_test_closed_redirect_url(classroom))

def _classroom_id_value(classroom):
    if not classroom:
        return None
    if hasattr(classroom, 'id'):
        return classroom.id
    try:
        return int(classroom)
    except (TypeError, ValueError):
        return None


def _classroom_scope_filter(classroom):
    """Always scope SAT attempts.

    classroom=None means regular/non-classroom attempts only. A concrete
    classroom means attempts for that classroom only. This prevents a test solved
    in one teacher's classroom from blocking the same test in another classroom.
    """
    return {'classroom_id': _classroom_id_value(classroom)}


def _get_or_create_attempt_review(user, test_obj, attempt_id, classroom):
    """Return (review, created) for one attempt, safe under concurrent requests.

    The DB enforces one TestReview per (user, test, attempt_id, classroom scope)
    (migration 0065). When two requests race, the loser's insert fails inside a
    savepoint and it reuses the winner's row instead of creating a duplicate.
    """
    lookup = dict(user=user, test=test_obj, attempt_id=attempt_id, **_classroom_scope_filter(classroom))
    review = TestReview.objects.filter(**lookup).order_by('created_at', 'pk').first()
    if review:
        return review, False
    try:
        with transaction.atomic():
            # Set the share key on insert: ``key`` is unique, so two concurrent
            # inserts with the default '' would collide even across users.
            review = TestReview.objects.create(
                user=user, test=test_obj, classroom=classroom, attempt_id=attempt_id,
                key=''.join(random.choices(string.ascii_letters, k=100)),
            )
    except IntegrityError:
        review = TestReview.objects.filter(**lookup).order_by('created_at', 'pk').first()
        if review is None:
            raise
        return review, False
    return review, True


def _get_classroom_context_from_id(user, classroom_id, test_obj=None):
    if not classroom_id:
        return None

    try:
        classroom_id = int(classroom_id)
    except (TypeError, ValueError):
        raise Http404("Invalid classroom id.")

    classroom = get_object_or_404(Classroom, id=classroom_id, is_active=True)

    if user.is_superuser or user.is_staff or is_member(user, ['Admin', 'Tester']) or can_manage_classroom(user, classroom):
        return classroom

    membership = ClassroomMembership.objects.filter(
        classroom=classroom,
        user=user,
        role='student',
        status='approved',
    ).first()

    if not membership:
        raise Http404("Classroom access was not found.")

    if not get_membership_section_access_map(membership).get('practice_tests'):
        raise Http404("Practice Tests access was not granted for this classroom.")

    if test_obj is not None:
        allowed = StudentPracticeTestAccess.objects.filter(
            membership=membership,
            test=test_obj,
            has_access=True,
        ).exists()
        if not allowed:
            raise Http404("This test is not assigned in this classroom.")

    return classroom


def _results_url_for_test(test_obj, classroom=None, review_key=None, attempt_id=None):
    """Return the one canonical student results URL.

    ``classroom`` is accepted for backwards-compatible callers but is no longer
    serialized into student SAT URLs.
    """
    base_url = reverse('practice_test_results_root', kwargs={'test': test_obj.name})
    params = []
    if review_key:
        params.append(f"review_key={review_key}")
    if attempt_id:
        params.append(f"attempt_id={attempt_id}")
    return f"{base_url}?{'&'.join(params)}" if params else base_url

def _safe_answers_list(raw_answers):
    try:
        payload = json.loads(raw_answers or '{}')
    except Exception:
        return []

    answers = payload.get('answers', [])
    return answers if isinstance(answers, list) else []



def _review_results_url(review, classroom=None, student=None):
    if not review or not review.test:
        return ''

    if classroom is not None and student is not None:
        base_url = reverse(
            'teacher_classroom_student_review_root',
            args=[classroom.id, student.id, review.test.name]
        )
        return f"{base_url}?review_key={review.key}"

    return _results_url_for_test(review.test, classroom=classroom or review.classroom, review_key=review.key)


def _module_contains_question(module_obj, question_id):
    target_id = str(question_id)
    for item in _safe_answers_list(module_obj.answers):
        if str(item.get('questionID', '')) == target_id:
            return True
    return False


def _review_question_url(review, section, module, question_id, classroom=None, student=None):
    if not review:
        return ''

    module_obj = TestModule.objects.filter(
        test=review.test,
        user=review.user,
        section=section,
        module=module,
        attempt_id=review.attempt_id,
        classroom_id=review.classroom_id,
    ).first()

    if not module_obj or not _module_contains_question(module_obj, question_id):
        return _review_results_url(review, classroom=classroom, student=student)

    if classroom is not None and student is not None:
        return reverse(
            'teacher_classroom_student_review_question_root',
            args=[classroom.id, student.id, review.key, section, module, question_id]
        )

    return reverse('practice_test_review_question_root', args=[review.key, section, module, question_id])


def _build_review_attempt_options(attempts, selected_review=None, *, section=None, module=None, question_id=None, classroom=None, student=None):
    total = len(attempts)
    options = []

    for index, attempt in enumerate(attempts):
        attempt_number = total - index
        created_at = timezone.localtime(attempt.created_at).strftime('%Y-%m-%d %H:%M') if attempt.created_at else ''
        score = attempt.score if attempt.score is not None else '—'
        label = f"Attempt {attempt_number} · {created_at} · Score: {score}"

        if section and module and question_id:
            url = _review_question_url(
                attempt,
                section,
                module,
                question_id,
                classroom=classroom,
                student=student,
            )
        else:
            url = _review_results_url(attempt, classroom=classroom, student=student)

        options.append({
            'key': attempt.key,
            'label': label,
            'url': url,
            'selected': bool(selected_review and attempt.key == selected_review.key),
        })

    return options

def _resolve_attempt_id(user, test_obj, selected_review=None, classroom=None):
    if selected_review and selected_review.attempt_id:
        return selected_review.attempt_id

    latest_stage = _latest_regular_test_stage(user, test_obj, classroom=classroom)
    if latest_stage and latest_stage.attempt_id:
        return latest_stage.attempt_id

    latest_scored_review = TestReview.objects.filter(
        user=user,
        test=test_obj,
        score__isnull=False,
        **_classroom_scope_filter(classroom),
    ).order_by('-created_at').first()
    if latest_scored_review and latest_scored_review.attempt_id:
        return latest_scored_review.attempt_id

    latest_module = TestModule.objects.filter(user=user, test=test_obj, **_classroom_scope_filter(classroom)).order_by('-created_at').first()
    if latest_module and latest_module.attempt_id:
        return latest_module.attempt_id

    return None


def _load_latest_modules(user, test_obj, attempt_id=None, classroom=None):
    latest_modules = {}
    queryset = TestModule.objects.filter(user=user, test=test_obj, **_classroom_scope_filter(classroom))

    if attempt_id:
        queryset = queryset.filter(attempt_id=attempt_id)

    for module in queryset.order_by('-created_at'):
        section = _normalize_test_section(module.section)
        module_name = _normalize_test_module(module.module)
        key = f"{section}_{module_name}"
        if key not in latest_modules:
            latest_modules[key] = module

    if latest_modules or attempt_id:
        return latest_modules

    for module in TestModule.objects.filter(user=user, test=test_obj, **_classroom_scope_filter(classroom)).order_by('-created_at'):
        section = _normalize_test_section(module.section)
        module_name = _normalize_test_module(module.module)
        key = f"{section}_{module_name}"
        if key not in latest_modules:
            latest_modules[key] = module

    return latest_modules


def _build_question_maps(modules_to_process):
    english_ids = set()
    math_ids = set()

    for module in modules_to_process:
        for answer in _safe_answers_list(module.answers):
            question_id = answer.get('questionID')
            if question_id in [None, '']:
                continue
            try:
                parsed_id = int(question_id)
            except (TypeError, ValueError):
                continue

            if module.section == 'english':
                english_ids.add(parsed_id)
            elif module.section == 'math':
                math_ids.add(parsed_id)

    english_map = English_Question.objects.in_bulk(english_ids) if english_ids else {}
    math_map = Math_Question.objects.in_bulk(math_ids) if math_ids else {}
    return english_map, math_map


def _calculate_attempt_score(user, test_obj, attempt_id, classroom=None):
    if not attempt_id:
        return None

    mode = _attempt_run_mode(user, test_obj, attempt_id, classroom=classroom)
    required_modules = _required_modules_for_test(test_obj, mode=mode)
    if not required_modules:
        return None

    latest_modules = _load_latest_modules(user, test_obj, attempt_id=attempt_id, classroom=classroom)
    modules_to_process = []
    for section, module in required_modules:
        module_obj = latest_modules.get(f"{section}_{module}")
        if not module_obj:
            return None
        modules_to_process.append(module_obj)

    correct_counts = {
        'english': {'m1': 0, 'm2': 0},
        'math': {'m1': 0, 'm2': 0},
    }
    english_question_map, math_question_map = _build_question_maps(modules_to_process)

    for module_obj in modules_to_process:
        sec = _normalize_test_section(module_obj.section)
        mod = _normalize_test_module(module_obj.module)
        if sec not in ['english', 'math'] or mod not in ['m1', 'm2']:
            continue

        for answer in _safe_answers_list(module_obj.answers):
            try:
                question_id = int(answer['questionID'])
            except (KeyError, TypeError, ValueError):
                continue

            if sec == 'english':
                question = english_question_map.get(question_id)
                is_correct = bool(question and check_english_answer(question, answer.get('answer')))
            else:
                question = math_question_map.get(question_id)
                raw_answer = answer.get('answer')
                is_correct = bool(question and raw_answer is not None and check_written(raw_answer, question.answer))

            if is_correct:
                correct_counts[sec][mod] += 1

    return _score_from_counts(
        _score_mode_for_run_mode(test_obj, mode), correct_counts,
        _module_totals_for_run(test_obj, required_modules),
    )


def _completed_attempt_ids_from_modules(user, test_obj, classroom=None):
    modules = TestModule.objects.filter(
        user=user,
        test=test_obj,
        test_type='regular',
        attempt_id__isnull=False,
        **_classroom_scope_filter(classroom),
    ).only('attempt_id', 'section', 'module', 'created_at', 'created')

    slots_by_attempt = defaultdict(set)
    latest_time_by_attempt = {}

    for module_obj in modules:
        attempt_id = module_obj.attempt_id
        if not attempt_id:
            continue
        slot = (
            _normalize_test_section(module_obj.section),
            _normalize_test_module(module_obj.module),
        )
        slots_by_attempt[attempt_id].add(slot)
        module_time = module_obj.created_at or module_obj.created
        if module_time and (
            attempt_id not in latest_time_by_attempt or
            module_time > latest_time_by_attempt[attempt_id]
        ):
            latest_time_by_attempt[attempt_id] = module_time

    if not slots_by_attempt:
        return []

    stages = TestStage.objects.filter(
        user=user,
        test=test_obj,
        attempt_id__in=slots_by_attempt.keys(),
        **_classroom_scope_filter(classroom),
    )
    mode_by_attempt = {stage.attempt_id: _normalize_test_run_mode(stage.mode) for stage in stages}

    fallback_time = timezone.now() - timedelta(days=36500)
    completed_attempt_ids = []
    for attempt_id, slots in slots_by_attempt.items():
        required_modules = _required_modules_for_test(
            test_obj,
            mode=mode_by_attempt.get(attempt_id, 'full_test'),
        )
        required_slots = {
            (_normalize_test_section(section), _normalize_test_module(module))
            for section, module in required_modules
        }
        if required_slots and required_slots.issubset(slots):
            completed_attempt_ids.append(attempt_id)

    completed_attempt_ids.sort(
        key=lambda attempt_id: latest_time_by_attempt.get(attempt_id) or fallback_time,
        reverse=True,
    )
    return completed_attempt_ids

def _ensure_scored_review_for_attempt(user, test_obj, attempt_id, classroom=None):
    if not attempt_id:
        return None

    existing_scored = TestReview.objects.filter(
        user=user,
        test=test_obj,
        attempt_id=attempt_id,
        score__isnull=False,
        **_classroom_scope_filter(classroom),
    ).order_by('-created_at').first()
    if existing_scored:
        if not existing_scored.key:
            existing_scored.update_key()
        _snapshot_review_attempt_metadata(
            existing_scored,
            user,
            test_obj,
            attempt_id,
            classroom=classroom,
        )
        return existing_scored

    score = _calculate_attempt_score(user, test_obj, attempt_id, classroom=classroom)
    if not score:
        return None

    review, _created = _get_or_create_attempt_review(user, test_obj, attempt_id, classroom)
    if not review.key:
        review.update_key()

    latest_module = TestModule.objects.filter(
        user=user,
        test=test_obj,
        test_type='regular',
        attempt_id=attempt_id,
        **_classroom_scope_filter(classroom),
    ).order_by('-created_at', '-created').first()
    latest_module_time = None
    if latest_module:
        latest_module_time = latest_module.created_at or latest_module.created

    review.score = score.get('total', 0) if isinstance(score, dict) else 0
    update_fields = ['score']

    if latest_module_time:
        review.created_at = latest_module_time
        update_fields.append('created_at')

    if user.groups.filter(name='OFFLINE').exists():
        review.duration = timedelta(days=3)
        update_fields.append('duration')

    review.save(update_fields=update_fields)
    _snapshot_review_attempt_metadata(
        review,
        user,
        test_obj,
        attempt_id,
        classroom=classroom,
    )
    return review


def _backfill_completed_attempt_reviews(user, test_obj, classroom=None):
    """Create missing TestReview rows for completed attempts saved as modules.

    This repairs attempts completed while the old results view kept selecting the
    previous review. Without this, a student could retake a test, finish all
    modules, and still see only Attempt 1 in the dropdown.
    """
    for attempt_id in _completed_attempt_ids_from_modules(user, test_obj, classroom=classroom):
        _ensure_scored_review_for_attempt(user, test_obj, attempt_id, classroom=classroom)


def _latest_by_test_id(queryset, require_scored=False):
    latest = {}
    for obj in queryset:
        test_id = getattr(obj, 'test_id', None)
        if not test_id or test_id in latest:
            continue
        if require_scored and getattr(obj, 'score', None) is None:
            continue
        latest[test_id] = obj
    return latest


SAT_ACTIVE_ATTEMPT_SESSION_KEY = 'sat_active_attempts_v5548'


def _active_attempt_session_map(request):
    raw = request.session.get(SAT_ACTIVE_ATTEMPT_SESSION_KEY, {})
    return dict(raw) if isinstance(raw, dict) else {}


def _bind_active_attempt(request, stage):
    """Bind this browser session to one exact SAT attempt UUID.

    This is deliberately application/session state, not a database column. Historical
    TestStage rows stay immutable and production needs no schema migration.
    """
    if not request or not stage or not getattr(stage, 'test_id', None) or not getattr(stage, 'attempt_id', None):
        return
    mapping = _active_attempt_session_map(request)
    mapping[str(stage.test_id)] = str(stage.attempt_id)
    request.session[SAT_ACTIVE_ATTEMPT_SESSION_KEY] = mapping
    request.session.modified = True


def _bound_active_attempt_id(request, test_obj):
    if not request or not test_obj:
        return None
    raw = _active_attempt_session_map(request).get(str(test_obj.pk))
    if not raw:
        return None
    try:
        return uuid.UUID(str(raw))
    except (TypeError, ValueError, AttributeError):
        return None


def _bound_resumable_stage(request, user, test_obj):
    """Return the exact unfinished stage bound to this browser session.

    v5550 deliberately checks the bound UUID before any latest-row/history
    heuristic.  This is the recovery path when an intermediate redirect lands on
    /start/ after a fresh retake has already been created.  Old scored reviews for
    the same test must never steal that launch.
    """
    attempt_id = _bound_active_attempt_id(request, test_obj)
    if not attempt_id:
        return None

    stage = _exact_regular_test_stage(user, test_obj, attempt_id, classroom=None)
    if not stage:
        _clear_bound_active_attempt(request, test_obj, attempt_id)
        return None

    if _attempt_has_scored_review(user, test_obj, stage.attempt_id, classroom=None):
        _clear_bound_active_attempt(request, test_obj, stage.attempt_id)
        return None

    # For a path/session-bound launch, stage position is the canonical completion
    # signal.  Do not let historical TestModule rows or updated_at ordering decide
    # whether this exact attempt is active.
    if get_current_test_step(stage) is None:
        _clear_bound_active_attempt(request, test_obj, stage.attempt_id)
        return None

    return stage


def _clear_bound_active_attempt(request, test_obj, attempt_id=None):
    if not request or not test_obj:
        return
    mapping = _active_attempt_session_map(request)
    key = str(test_obj.pk)
    current = mapping.get(key)
    if current is None:
        return
    if attempt_id is not None and str(current) != str(attempt_id):
        return
    mapping.pop(key, None)
    request.session[SAT_ACTIVE_ATTEMPT_SESSION_KEY] = mapping
    request.session.modified = True


def _exact_regular_test_stage(user, test_obj, attempt_id, classroom=None):
    if not attempt_id:
        return None
    try:
        attempt_uuid = uuid.UUID(str(attempt_id))
    except (TypeError, ValueError, AttributeError):
        return None
    return (
        TestStage.objects
        .filter(
            user=user,
            test=test_obj,
            test_type='regular',
            attempt_id=attempt_uuid,
            **_classroom_scope_filter(classroom),
        )
        .select_related('test', 'classroom')
        .order_by('-created_at', '-id')
        .first()
    )


def _attempt_module_url(test_obj, attempt_id):
    return reverse(
        'practice_test_attempt_module_root',
        kwargs={'pk': test_obj.name, 'attempt_id': attempt_id},
    )


def _latest_regular_test_stage(user, test_obj, classroom=None):
    return TestStage.objects.filter(
        user=user,
        test=test_obj,
        test_type='regular',
        **_classroom_scope_filter(classroom),
    ).order_by('-updated_at', '-created_at', '-id').first()


def _get_or_create_regular_test_stage(user, test_obj, *, stage=1, classroom=None, mode='full_test'):
    # Never recycle a completed historical TestStage. A scored/completed row is
    # history, even if another results flow touched updated_at after completion.
    existing_stage = _get_resumable_stage(user, test_obj, classroom=classroom)
    if existing_stage:
        if not getattr(existing_stage, 'attempt_started_at', None):
            existing_stage.attempt_started_at = existing_stage.created_at or timezone.now()
            existing_stage.save(update_fields=['attempt_started_at', 'updated_at'])
        return existing_stage, False

    return TestStage.objects.create(
        user=user,
        test=test_obj,
        classroom=classroom,
        test_type='regular',
        stage=stage,
        mode=_normalize_test_run_mode(mode),
        attempt_started_at=timezone.now(),
    ), True


def _attempt_module_slots(user, test_obj, attempt_id, classroom=None):
    if not attempt_id:
        return set()

    slots = set()
    for section, module in TestModule.objects.filter(
        user=user,
        test=test_obj,
        test_type='regular',
        attempt_id=attempt_id,
        **_classroom_scope_filter(classroom),
    ).values_list('section', 'module'):
        slots.add((
            _normalize_test_section(section),
            _normalize_test_module(module),
        ))
    return slots


def _attempt_has_scored_review(user, test_obj, attempt_id, classroom=None):
    if not attempt_id:
        return False

    return TestReview.objects.filter(
        user=user,
        test=test_obj,
        attempt_id=attempt_id,
        score__isnull=False,
        **_classroom_scope_filter(classroom),
    ).exists()


def _stage_attempt_is_complete(stage):
    if not stage or not stage.test_id:
        return False

    sequence = get_test_sequence(stage.test, mode=getattr(stage, 'mode', 'full_test'))
    if not sequence:
        return False

    if stage.stage > len(sequence):
        return True

    required_slots = {
        (_normalize_test_section(section), _normalize_test_module(module))
        for section, module in sequence
    }
    submitted_slots = _attempt_module_slots(stage.user, stage.test, stage.attempt_id, classroom=stage.classroom)

    return bool(required_slots and required_slots.issubset(submitted_slots))


def _get_resumable_stage(user, test_obj, classroom=None):
    # V55.4.6: do not assume the most recently *updated* TestStage is the
    # active attempt. Older completed rows can be touched later by result/history
    # flows and then sort ahead of a freshly-created retake. Scan newest attempts
    # and return the first genuinely unfinished one instead.
    stages = (
        TestStage.objects
        .filter(
            user=user,
            test=test_obj,
            test_type='regular',
            **_classroom_scope_filter(classroom),
        )
        .select_related('test', 'classroom')
        .order_by('-attempt_started_at', '-created_at', '-id')
    )

    for stage in stages:
        if _attempt_has_scored_review(user, test_obj, stage.attempt_id, classroom=classroom):
            continue
        if _stage_attempt_is_complete(stage):
            continue
        return stage

    return None


def _has_resumable_test_attempt(user, test_obj, classroom=None):
    return _get_resumable_stage(user, test_obj, classroom=classroom) is not None


def _v550_adopt_legacy_classroom_attempt(user, test_obj):
    """Move one unfinished legacy classroom attempt into the unified runner.

    Completed history stays untouched for Stage 2. Only an unfinished attempt is
    adopted so a student does not lose progress when old classroom URLs disappear.
    The user row lock prevents two tabs from adopting/creating competing attempts.
    """
    with transaction.atomic():
        User.objects.select_for_update().filter(pk=user.pk).first()

        if _get_resumable_stage(user, test_obj, classroom=None):
            return None

        legacy_stages = (
            TestStage.objects
            .select_for_update()
            .filter(
                user=user,
                test=test_obj,
                test_type='regular',
                classroom__isnull=False,
            )
            .select_related('classroom')
            .order_by('-updated_at', '-created_at', '-id')
        )

        candidate = None
        for stage in legacy_stages:
            if _attempt_has_scored_review(user, test_obj, stage.attempt_id, classroom=stage.classroom):
                continue
            if _stage_attempt_is_complete(stage):
                continue
            candidate = stage
            break

        if candidate is None:
            return None

        legacy_classroom_id = candidate.classroom_id
        attempt_id = candidate.attempt_id

        TestModule.objects.filter(
            user=user,
            test=test_obj,
            attempt_id=attempt_id,
            classroom_id=legacy_classroom_id,
            test_type='regular',
        ).update(classroom=None)
        TestModuleDraft.objects.filter(
            user=user,
            test=test_obj,
            attempt_id=attempt_id,
            classroom_id=legacy_classroom_id,
        ).update(classroom=None)
        TestReview.objects.filter(
            user=user,
            test=test_obj,
            attempt_id=attempt_id,
            classroom_id=legacy_classroom_id,
            test_type='regular',
        ).update(classroom=None)
        ExamIntegrityViolation.objects.filter(
            stage=candidate,
            user=user,
            test=test_obj,
            attempt_id=attempt_id,
            classroom_id=legacy_classroom_id,
        ).update(classroom=None)

        candidate.classroom = None
        candidate.save(update_fields=['classroom', 'updated_at'])
        return candidate


def _resumable_stage_module_url(stage):
    if stage and getattr(stage, 'attempt_id', None):
        return _attempt_module_url(stage.test, stage.attempt_id)
    return reverse('practice_test_module_root', kwargs={'pk': stage.test.name})


def _find_other_resumable_regular_stage(user, *, test_obj, classroom=None):
    """Return another unfinished regular SAT attempt for this user."""
    target_classroom_id = getattr(classroom, 'id', None)
    stages = (
        TestStage.objects
        .filter(user=user, test_type='regular', test__isnull=False)
        .select_related('test', 'classroom')
        .order_by('-updated_at', '-created_at', '-id')
    )

    for stage in stages:
        if stage.test_id == test_obj.pk and stage.classroom_id == target_classroom_id:
            continue
        if not get_test_sequence(stage.test, mode=getattr(stage, 'mode', 'full_test')):
            continue
        if _attempt_has_scored_review(stage.user, stage.test, stage.attempt_id, classroom=stage.classroom):
            continue
        if _stage_attempt_is_complete(stage):
            continue
        return stage
    return None


def _claim_regular_test_stage(user, test_obj, *, classroom=None, mode='full_test', attempt_id=None):
    """Atomically keep one unfinished regular SAT attempt per user.

    ``attempt_id`` is used by the explicit retake redirect so the first module
    opens the exact stage that was just created instead of relying on ordering.
    """
    with transaction.atomic():
        User.objects.select_for_update().filter(pk=user.pk).first()

        requested_attempt_id = None
        if attempt_id:
            try:
                requested_attempt_id = uuid.UUID(str(attempt_id))
            except (TypeError, ValueError, AttributeError):
                requested_attempt_id = None

        if requested_attempt_id:
            exact = (
                TestStage.objects
                .filter(
                    user=user,
                    test=test_obj,
                    test_type='regular',
                    attempt_id=requested_attempt_id,
                    **_classroom_scope_filter(classroom),
                )
                .first()
            )
            if exact and not _attempt_has_scored_review(user, test_obj, exact.attempt_id, classroom=classroom) and not _stage_attempt_is_complete(exact):
                return exact, None, False

        current = _get_resumable_stage(user, test_obj, classroom=classroom)
        if current:
            return current, None, False

        blocked = _find_other_resumable_regular_stage(
            user,
            test_obj=test_obj,
            classroom=classroom,
        )
        if blocked:
            return None, blocked, False

        if not attempt_limits.can_start(user, test_obj):
            raise AttemptLimitReached()

        stage, created = _get_or_create_regular_test_stage(
            user,
            test_obj,
            stage=1,
            classroom=classroom,
            mode=mode,
        )
        if created:
            attempt_limits.record(user, test_obj, stage.attempt_id, SatAttemptUse.SOURCE_START)
        return stage, None, created


class AttemptLimitReached(Exception):
    """V93: the student has used every attempt at this SAT practice test."""



SAT_SUBJECT_BREAK_SECONDS = 10 * 60
SAT_INTEGRITY_MODES = {'off', 'standard', 'strict'}
SAT_INTEGRITY_STANDARD_EVENTS = ['tab_hidden', 'window_blur', 'fullscreen_exit', 'inactivity']
SAT_INTEGRITY_STRICT_EVENTS = SAT_INTEGRITY_STANDARD_EVENTS + ['copy', 'paste', 'contextmenu', 'restricted_shortcut', 'leave_attempt']
SAT_INTEGRITY_EVENT_LABELS = {
    'tab_hidden': 'Tab switch',
    'window_blur': 'Window / app switch',
    'fullscreen_exit': 'Fullscreen exit',
    'inactivity': 'Inactivity',
    'copy': 'Copy',
    'paste': 'Paste',
    'contextmenu': 'Right-click',
    'restricted_shortcut': 'Restricted shortcut',
    'leave_attempt': 'Refresh / leave page',
}


def _default_integrity_events(mode):
    mode = _normalize_integrity_mode(mode, 'standard')
    if mode == 'off':
        return []
    if mode == 'strict':
        return list(SAT_INTEGRITY_STRICT_EVENTS)
    return list(SAT_INTEGRITY_STANDARD_EVENTS)


def _normalize_integrity_mode(value, default='standard'):
    value = str(value or '').strip().lower()
    return value if value in SAT_INTEGRITY_MODES else default


def _classroom_integrity_config(test_obj, classroom):
    if not classroom:
        return None
    policy = ClassroomPracticeTestIntegrityPolicy.objects.filter(
        classroom=classroom,
        test=test_obj,
    ).first()
    if policy:
        return {
            'mode': _normalize_integrity_mode(policy.mode),
            'max_violations': max(1, min(int(policy.max_violations or 3), 10)),
            'fullscreen_required': bool(policy.fullscreen_required),
            'monitored_events': list(policy.monitored_events or _default_integrity_events(policy.mode)),
            'locked': True,
        }
    return {
        'mode': 'standard',
        'max_violations': 3,
        'fullscreen_required': True,
        'monitored_events': _default_integrity_events('standard'),
        'locked': True,
    }


def _requested_integrity_config(request, test_obj, classroom=None):
    classroom_config = _classroom_integrity_config(test_obj, classroom)
    if classroom_config:
        return classroom_config

    source = request.POST if request.method == 'POST' else request.GET
    mode = _normalize_integrity_mode(source.get('integrity_mode'), 'standard')
    try:
        max_violations = int(source.get('integrity_max_violations') or 3)
    except (TypeError, ValueError):
        max_violations = 3
    max_violations = max(1, min(max_violations, 10))

    raw_fullscreen = str(source.get('integrity_fullscreen_required') or '').strip().lower()
    if raw_fullscreen in {'0', 'false', 'off', 'no'}:
        fullscreen_required = False
    elif raw_fullscreen in {'1', 'true', 'on', 'yes'}:
        fullscreen_required = True
    else:
        fullscreen_required = mode != 'off'

    return {
        'mode': mode,
        'max_violations': max_violations,
        'fullscreen_required': fullscreen_required,
        'monitored_events': _default_integrity_events(mode),
        'locked': False,
    }


def _integrity_overview_context(request, test_obj, classroom=None):
    config = _requested_integrity_config(request, test_obj, classroom)
    return {
        'integrity_mode': config['mode'],
        'integrity_max_violations': config['max_violations'],
        'integrity_fullscreen_required': config['fullscreen_required'],
        'integrity_monitored_events': config['monitored_events'],
        'integrity_monitored_events_json': json.dumps(config['monitored_events']),
        'integrity_locked': config['locked'],
        # v5552: test_modules.html renders the compact Exam Integrity status card
        # from the selected_* keys. Retake overviews historically used the
        # integrity_* keys only, so the protection was correctly carried into
        # the POST but the visible anti-cheat card disappeared. Keep both names
        # bound to the exact same config so normal starts and retakes render
        # identically and cannot drift.
        'selected_integrity_mode': config['mode'],
        'selected_integrity_locked': bool(config['locked']),
        'selected_integrity_max_violations': config['max_violations'],
        'selected_integrity_fullscreen_required': config['fullscreen_required'],
        'integrity_options': (
            ('off', 'Off', 'No integrity monitoring.'),
            ('standard', 'Standard', 'Monitors tab/app switching, inactivity and fullscreen exit.'),
            ('strict', 'Strict', 'Adds copy/paste, right-click and restricted shortcut protection.'),
        ),
    }


def _apply_stage_integrity_config(stage, config, *, reset_count=False):
    if not stage:
        return
    stage.integrity_mode = _normalize_integrity_mode(config.get('mode'), 'standard')
    stage.integrity_max_violations = max(1, min(int(config.get('max_violations') or 3), 10))
    stage.integrity_fullscreen_required = bool(config.get('fullscreen_required'))
    stage.integrity_monitored_events = list(config.get('monitored_events') or _default_integrity_events(stage.integrity_mode))
    fields = ['integrity_mode', 'integrity_max_violations', 'integrity_fullscreen_required', 'integrity_monitored_events', 'updated_at']
    if reset_count:
        stage.integrity_violation_count = 0
        stage.integrity_terminated_at = None
        stage.integrity_retake_locked = False
        stage.scheduled_break_started_at = None
        stage.scheduled_break_until = None
        fields.extend([
            'integrity_violation_count', 'integrity_terminated_at', 'integrity_retake_locked',
            'scheduled_break_started_at', 'scheduled_break_until',
        ])
    stage.save(update_fields=fields)


def _integrity_module_context(stage):
    if not stage:
        return {
            'integrity_mode': 'off',
            'integrity_max_violations': 3,
            'integrity_violation_count': 0,
            'integrity_fullscreen_required': False,
            'integrity_monitored_events_json': '[]',
        }
    return {
        'integrity_mode': stage.integrity_mode,
        'integrity_max_violations': stage.integrity_max_violations,
        'integrity_violation_count': stage.integrity_violation_count,
        'integrity_fullscreen_required': stage.integrity_fullscreen_required,
        'integrity_monitored_events_json': json.dumps(stage.integrity_monitored_events or _default_integrity_events(stage.integrity_mode)),
    }


def _maybe_schedule_subject_break(stage, completed_section):
    current = get_current_test_step(stage)
    if not current or current[0] == completed_section:
        return
    next_section, next_module = current
    if TestModule.objects.filter(
        user=stage.user,
        test=stage.test,
        classroom_id=stage.classroom_id,
        attempt_id=stage.attempt_id,
        section=next_section,
        module=next_module,
        test_type='regular',
    ).exists():
        return
    now = timezone.now()
    stage.scheduled_break_started_at = now
    stage.scheduled_break_until = now + timedelta(seconds=SAT_SUBJECT_BREAK_SECONDS)
    stage.save(update_fields=['scheduled_break_started_at', 'scheduled_break_until', 'updated_at'])


def _scheduled_break_response(request, stage):
    if not stage or not stage.scheduled_break_until:
        return None

    continue_url = _resumable_stage_module_url(stage)
    wants_skip = str(request.GET.get('skip_break') or '').strip().lower() in {'1', 'true', 'yes', 'skip'}
    if wants_skip:
        stage.scheduled_break_started_at = None
        stage.scheduled_break_until = None
        stage.save(update_fields=['scheduled_break_started_at', 'scheduled_break_until', 'updated_at'])
        return redirect(continue_url)

    now = timezone.now()
    if stage.scheduled_break_until <= now:
        stage.scheduled_break_started_at = None
        stage.scheduled_break_until = None
        stage.save(update_fields=['scheduled_break_started_at', 'scheduled_break_until', 'updated_at'])
        return None

    current = get_current_test_step(stage)
    if not current:
        return None
    remaining = max(ceil((stage.scheduled_break_until - now).total_seconds()), 0)
    return render(request, 'test/scheduled_break.html', {
        'test': stage.test,
        'classroom': stage.classroom,
        'break_remaining_seconds': remaining,
        'continue_url': continue_url,
        'skip_break_url': f"{continue_url}{'&' if '?' in continue_url else '?'}skip_break=1",
        'next_section_label': 'Mathematics' if current[0] == 'math' else 'Reading and Writing',
    })


def _blank_answers_for_module(test_obj, section, module):
    queryset = _module_questions_queryset(test_obj, section, module)
    if queryset is None:
        return []
    return [
        {'questionID': question.id, 'answer': None, 'time_spent': 0}
        for question in queryset
    ]


def _finalize_integrity_terminated_attempt(stage):
    """Freeze the attempt and submit all remaining questions as unanswered."""
    safety = 0
    while safety < 8:
        safety += 1
        current = get_current_test_step(stage)
        if current is None:
            break
        section, module = current
        existing = TestModule.objects.filter(
            user=stage.user,
            test=stage.test,
            classroom_id=stage.classroom_id,
            attempt_id=stage.attempt_id,
            section=section,
            module=module,
            test_type='regular',
        ).first()
        if existing:
            advance_test_stage(stage)
            continue

        draft = TestModuleDraft.objects.filter(
            user=stage.user,
            test=stage.test,
            classroom_id=stage.classroom_id,
            attempt_id=stage.attempt_id,
            section=section,
            module=module,
        ).first()
        canonical = (
            _complete_answers_from_draft(stage.test, section, module, draft)
            if draft else _blank_answers_for_module(stage.test, section, module)
        )
        TestModule.objects.create(
            user=stage.user,
            test=stage.test,
            classroom=stage.classroom,
            test_type='regular',
            section=section,
            module=module,
            attempt_id=stage.attempt_id,
            answers=json.dumps({'answers': canonical}),
        )
        if draft:
            draft.delete()
        advance_test_stage(stage)

    stage.integrity_terminated_at = timezone.now()
    stage.integrity_retake_locked = bool(stage.classroom_id)
    stage.scheduled_break_started_at = None
    stage.scheduled_break_until = None
    stage.save(update_fields=[
        'integrity_terminated_at', 'integrity_retake_locked',
        'scheduled_break_started_at',
        'scheduled_break_until',
        'updated_at',
    ])


@login_required(login_url='/login/')
@require_POST
def exam_integrity_violation(request):
    try:
        payload = json.loads(request.body.decode('utf-8') or '{}')
    except (TypeError, ValueError, UnicodeDecodeError):
        return JsonResponse({'ok': False, 'error': 'Invalid JSON.'}, status=400)

    try:
        attempt_id = uuid.UUID(str(payload.get('attempt_id') or ''))
    except (TypeError, ValueError, AttributeError):
        return JsonResponse({'ok': False, 'error': 'Invalid attempt_id.'}, status=400)

    event_type = str(payload.get('event_type') or '').strip().lower()
    allowed_events = {choice[0] for choice in ExamIntegrityViolation.EVENT_CHOICES}
    if event_type not in allowed_events:
        return JsonResponse({'ok': False, 'error': 'Unknown integrity event.'}, status=400)

    try:
        event_id = uuid.UUID(str(payload.get('event_id') or uuid.uuid4()))
    except (TypeError, ValueError, AttributeError):
        event_id = uuid.uuid4()

    with transaction.atomic():
        # Lock only the TestStage row itself. PostgreSQL rejects FOR UPDATE
        # when select_related() introduces an outer join to nullable test/classroom
        # relations ("FOR UPDATE cannot be applied to the nullable side of an outer join").
        # Related objects are read lazily after the row lock is acquired.
        stage = (
            TestStage.objects
            .select_for_update()
            .filter(
                user=request.user,
                attempt_id=attempt_id,
                test_type='regular',
                test__isnull=False,
            )
            .order_by('-updated_at', '-id')
            .first()
        )
        if not stage:
            return JsonResponse({'ok': False, 'error': 'Active attempt not found.'}, status=404)

        if stage.integrity_mode == 'off':
            return JsonResponse({
                'ok': True,
                'ignored': True,
                'strike': stage.integrity_violation_count,
                'max_violations': stage.integrity_max_violations,
                'terminated': bool(stage.integrity_terminated_at),
            })

        monitored_events = set(stage.integrity_monitored_events or _default_integrity_events(stage.integrity_mode))
        if event_type not in monitored_events:
            return JsonResponse({
                'ok': True,
                'ignored': True,
                'strike': stage.integrity_violation_count,
                'max_violations': stage.integrity_max_violations,
                'terminated': bool(stage.integrity_terminated_at),
            })

        if stage.integrity_terminated_at:
            return JsonResponse({
                'ok': True,
                'ignored': True,
                'strike': stage.integrity_violation_count,
                'max_violations': stage.integrity_max_violations,
                'terminated': True,
                'results_url': _results_url_for_test(stage.test, classroom=stage.classroom),
            })

        # Submissions can finish while keepalive violation requests are still in
        # flight. A saved module or fully completed attempt is not an active exam:
        # do not punish the student for the browser's automatic navigation.
        current_step = get_current_test_step(stage)
        already_submitted = current_step is not None and TestModule.objects.filter(
            user=stage.user,
            test=stage.test,
            classroom_id=stage.classroom_id,
            attempt_id=stage.attempt_id,
            test_type='regular',
            section=current_step[0],
            module=current_step[1],
        ).exists()
        if current_step is None or already_submitted or _stage_attempt_is_complete(stage):
            return JsonResponse({
                'ok': True,
                'ignored': True,
                'reason': 'module_already_finished',
                'strike': stage.integrity_violation_count,
                'max_violations': stage.integrity_max_violations,
                'terminated': False,
            })

        existing = ExamIntegrityViolation.objects.filter(event_id=event_id).first()
        if existing:
            return JsonResponse({
                'ok': True,
                'duplicate': True,
                'strike': existing.strike_number,
                'max_violations': stage.integrity_max_violations,
                'terminated': bool(stage.integrity_terminated_at),
                'results_url': _results_url_for_test(stage.test, classroom=stage.classroom),
            })


        # A single app switch may generate hidden + blur + fullscreen callbacks.
        # Treat the cluster as one event rather than three strikes within seconds.
        environment_events = {'tab_hidden', 'window_blur', 'fullscreen_exit', 'leave_attempt'}
        if event_type in environment_events:
            recent_episode = ExamIntegrityViolation.objects.filter(
                stage=stage,
                event_type__in=environment_events,
                created_at__gte=timezone.now() - timedelta(seconds=3),
            ).order_by('-created_at', '-pk').first()
            if recent_episode and recent_episode.event_type != event_type:
                return JsonResponse({
                    'ok': True,
                    'ignored': True,
                    'reason': 'same_environment_episode',
                    'strike': stage.integrity_violation_count,
                    'max_violations': stage.integrity_max_violations,
                    'terminated': False,
                })
        next_strike = min(stage.integrity_violation_count + 1, stage.integrity_max_violations)
        client_ts = parse_datetime(str(payload.get('client_occurred_at') or ''))
        ExamIntegrityViolation.objects.create(
            event_id=event_id,
            stage=stage,
            user=request.user,
            test=stage.test,
            classroom=stage.classroom,
            attempt_id=stage.attempt_id,
            event_type=event_type,
            strike_number=next_strike,
            client_occurred_at=client_ts,
            detail=payload.get('detail') if isinstance(payload.get('detail'), dict) else {},
        )
        stage.integrity_violation_count = next_strike
        stage.save(update_fields=['integrity_violation_count', 'updated_at'])

        terminated = next_strike >= stage.integrity_max_violations
        if terminated and not stage.integrity_terminated_at:
            _finalize_integrity_terminated_attempt(stage)

        return JsonResponse({
            'ok': True,
            'strike': next_strike,
            'max_violations': stage.integrity_max_violations,
            'terminated': terminated,
            'results_url': _results_url_for_test(stage.test, classroom=stage.classroom),
        })


@login_required(login_url='/login/')
def classroom_student_integrity_history(request, classroom_id, student_id, test_name):
    classroom = get_object_or_404(Classroom, id=classroom_id)
    if not can_manage_classroom(request.user, classroom):
        return HttpResponseForbidden("You cannot view this classroom.")

    membership = _get_classroom_student_membership_or_404(classroom, student_id)
    test_obj = get_object_or_404(Test, name=test_name)
    events = (
        ExamIntegrityViolation.objects
        .filter(user=membership.user, test=test_obj).filter(Q(classroom=classroom) | Q(classroom__isnull=True))
        .select_related('stage')
        .order_by('-created_at', '-id')
    )
    latest_stage = (
        TestStage.objects
        .filter(user=membership.user, test=test_obj, test_type='regular').filter(Q(classroom=classroom) | Q(classroom__isnull=True))
        .order_by('-updated_at', '-id')
        .first()
    )
    return render(request, 'sat/classroom_student_integrity_history.html', {
        'classroom': classroom,
        'student_obj': membership.user,
        'test_obj': test_obj,
        'events': events,
        'latest_stage': latest_stage,
    })


def _retake_overview_url(test_obj, *, classroom=None, section='full'):
    section = str(section or 'full').lower()
    if section not in {'full', 'english', 'math'}:
        section = 'full'

    base = reverse('practice_test_start_root', kwargs={'pk': test_obj.name})
    return f"{base}?{urlencode({'retake': section})}"


def _split_tests_by_user_progress(user, tests, classroom=None, *, unified=False):
    """Return decorated active/past practice-test lists without per-card queries.

    The old implementation performed several database queries for every test card.
    Besides being slow, it could not explain whether a card represented a fresh
    start, a resumable attempt, or a completed attempt waiting for its result.
    This version batches reviews, stages, submitted modules, and question counts,
    then attaches template-only metadata to every ``Test`` object.
    """
    tests = list(tests)
    if not tests:
        return [], []

    test_ids = [test.pk for test in tests]
    scope_filter = {} if unified else _classroom_scope_filter(classroom)

    reviews = TestReview.objects.filter(
        user=user,
        test_id__in=test_ids,
        score__isnull=False,
        **scope_filter,
    ).order_by('test_id', '-created_at', '-id')
    latest_reviews = _latest_by_test_id(reviews)

    stages = TestStage.objects.filter(
        user=user,
        test_id__in=test_ids,
        test_type='regular',
        **scope_filter,
    ).order_by('test_id', '-updated_at', '-created_at', '-id')
    latest_stages = _latest_by_test_id(stages)

    english_rows = list(
        English_Question.objects.filter(test_id__in=test_ids)
        .values('test_id', 'module')
        .annotate(total=Count('id'))
    )
    math_rows = list(
        Math_Question.objects.filter(test_id__in=test_ids)
        .values('test_id', 'module')
        .annotate(total=Count('id'))
    )

    question_counts = defaultdict(lambda: {'english': 0, 'math': 0})
    required_slots = defaultdict(set)

    module_inventory = defaultdict(dict)

    for row in english_rows:
        test_id = row['test_id']
        count = int(row['total'] or 0)
        slot = ('english', _normalize_test_module(row['module']))
        question_counts[test_id]['english'] += count
        required_slots[test_id].add(slot)
        module_inventory[test_id][slot] = count

    for row in math_rows:
        test_id = row['test_id']
        count = int(row['total'] or 0)
        slot = ('math', _normalize_test_module(row['module']))
        question_counts[test_id]['math'] += count
        required_slots[test_id].add(slot)
        module_inventory[test_id][slot] = count

    stage_attempt_ids = [
        stage.attempt_id for stage in latest_stages.values() if stage and stage.attempt_id
    ]
    reviewed_attempt_ids = set()
    submitted_slots = defaultdict(set)

    if stage_attempt_ids:
        reviewed_attempt_ids = set(
            TestReview.objects.filter(
                user=user,
                attempt_id__in=stage_attempt_ids,
                score__isnull=False,
                **scope_filter,
            ).values_list('attempt_id', flat=True)
        )

        for test_id, attempt_id, section, module in TestModule.objects.filter(
            user=user,
            test_id__in=test_ids,
            attempt_id__in=stage_attempt_ids,
            test_type='regular',
            **scope_filter,
        ).values_list('test_id', 'attempt_id', 'section', 'module'):
            submitted_slots[(test_id, attempt_id)].add((
                _normalize_test_section(section),
                _normalize_test_module(module),
            ))

    active_tests = []
    past_tests = []

    for test in tests:
        # V55.4.1: retain the already-batched per-module counts on the Test
        # object so the pre-test card decorator can reuse them instead of
        # repeating two grouped question queries.
        test._makon_module_inventory = dict(module_inventory.get(test.pk, {}))

        review = latest_reviews.get(test.pk)
        stage = latest_stages.get(test.pk)
        required = required_slots.get(test.pk, set())
        submitted = submitted_slots.get((test.pk, getattr(stage, 'attempt_id', None)), set())
        total_modules = len(required)
        completed_modules = len(required.intersection(submitted)) if required else 0

        stage_complete = False
        if stage and required:
            stage_complete = (
                stage.stage > total_modules
                or required.issubset(submitted)
            )

        stage_has_review = bool(
            stage and stage.attempt_id in reviewed_attempt_ids
        )
        has_resumable_attempt = bool(
            stage and required and not stage_has_review and not stage_complete
        )

        # A stage may already have advanced even when a legacy module row is
        # missing. Use the larger value only for visual progress, never for
        # completion decisions.
        if stage and total_modules:
            completed_modules = max(
                completed_modules,
                min(max(stage.stage - 1, 0), total_modules),
            )

        english_total = question_counts[test.pk]['english']
        math_total = question_counts[test.pk]['math']
        question_total = english_total + math_total

        if english_total and math_total:
            mode_label = 'Full SAT'
        elif english_total:
            mode_label = 'Reading & Writing'
        elif math_total:
            mode_label = 'Math'
        else:
            mode_label = 'No questions'

        progress_percent = (
            round((completed_modules / total_modules) * 100)
            if total_modules else 0
        )

        # Dynamic attributes are intentionally consumed only by templates.
        test.latest_review = review
        test.latest_review_key = review.key if review and review.key else ''
        test.latest_score = review.score if review else None
        test.latest_review_date = review.created_at if review else None
        test.has_completed_attempt = bool(review)
        test.has_active_attempt = has_resumable_attempt
        test.stage_complete_without_review = bool(stage and stage_complete and not stage_has_review)
        test.current_attempt_id = getattr(stage, 'attempt_id', None) if stage else None
        test.current_attempt_mode = _normalize_test_run_mode(getattr(stage, 'mode', None), 'full_test') if stage else ''
        test.current_attempt_mode_label = _test_run_mode_label(test.current_attempt_mode) if stage else ''
        test.current_integrity_mode = getattr(stage, 'integrity_mode', '') if stage else ''
        test.question_count = question_total
        test.english_question_count = english_total
        test.math_question_count = math_total
        test.module_count = total_modules
        test.completed_modules = completed_modules
        test.progress_percent = progress_percent
        test.mode_label = mode_label
        test.card_image = _resolve_test_card_image(test)
        test.current_module_number = (
            min(max(stage.stage, 1), total_modules) if stage and total_modules else None
        )

        if not _test_attempts_open(test, user):
            test.card_state = 'closed'
            test.action_label = 'Closed'
            test.status_label = 'Closed'
        elif not question_total:
            test.card_state = 'unavailable'
            test.action_label = 'Unavailable'
            test.status_label = 'No questions'
        elif has_resumable_attempt:
            test.card_state = 'continue'
            test.action_label = 'Continue test'
            test.status_label = 'In progress'
        elif stage and stage_complete and not review:
            test.card_state = 'finalizing'
            test.action_label = 'Open result'
            test.status_label = 'Finishing'
        else:
            test.card_state = 'start'
            test.action_label = 'Start new attempt' if review else 'Start test'
            test.status_label = 'Available'

        test.current_result_url = (
            _results_url_for_test(test, attempt_id=test.current_attempt_id)
            if test.stage_complete_without_review and test.current_attempt_id
            else ''
        )

        if review:
            past_tests.append(test)

        if not review or has_resumable_attempt:
            active_tests.append(test)

    return active_tests, past_tests


DEFAULT_TEST_CARD_IMAGE = 'assets/img/tests/default.png'


def _resolve_test_card_image(test):
    """Pick the numbered card image for a test, falling back to the default.

    Under ManifestStaticFilesStorage an unknown path raises ValueError, so the
    lookup has to happen here rather than in the template.
    """
    if getattr(test, 'icon', None):
        try:
            return test.icon.url
        except ValueError:
            pass

    name = str(test.name or '')
    for token in ('Day', 'DAY', 'day', ' '):
        name = name.replace(token, '')

    if name.isdigit() and len(name) <= 2:
        try:
            return static_url('assets/img/tests/%s.png' % name)
        except ValueError:
            pass

    # Existing tests created before automatic icons were introduced are
    # backfilled lazily the first time their card is rendered. A storage
    # outage must never break the tests page, so keep a branded static fallback.
    try:
        if ensure_default_test_icon(test):
            test.refresh_from_db(fields=["icon"])
        if test.icon:
            return test.icon.url
    except Exception:
        pass

    return static_url(DEFAULT_TEST_CARD_IMAGE)


# Create your views here.


def _sort_vocabulary_decks(decks):
    """Keep official cloned units in syllabus order, then custom decks by title.

    V50.1 previously used ``-updated_at`` which made Unit 4/5/6 jump ahead of
    Unit 1/2/3 whenever a deck was studied or cloned later. That is useful for
    an activity feed, but wrong for a study shelf and deck picker.
    """
    def key(deck):
        unit = getattr(deck, 'source_unit', None)
        if unit is not None:
            return (
                0,
                int(getattr(unit, 'order', 0) or 0),
                int(getattr(unit, 'id', 0) or 0),
                str(deck.title or '').casefold(),
                int(deck.id or 0),
            )
        return (1, 0, 0, str(deck.title or '').casefold(), int(deck.id or 0))

    return sorted(decks, key=key)


def _student_hub_decks(user, limit=3):
    decks = list(
        VocabularyDeck.objects.filter(owner=user)
        .select_related('source_unit')
        .annotate(word_count=Count('words'))
    )
    decks = _sort_vocabulary_decks(decks)
    _decorate_vocabulary_decks(user, decks)
    return decks[:limit]


@login_required(login_url='/login/')
def _legacy_v501_vocabulary_practice_hub(request):
    """Deprecated V50.1 vocabulary-centric Practice screen kept for rollback only.

    The active ``student_practice`` view lives with the V50.2 workspace routes
    below and uses assigned SAT questions instead of duplicating Vocabulary.
    """
    decks = _student_hub_decks(request.user, limit=4)
    context = student_workspace_context(request.user, active='practice')
    context.update({
        'practice_decks': decks,
        'practice_due_total': sum(deck.due_count for deck in decks),
        'has_vocabulary_units': VocabularyUnit.objects.filter(is_active=True, words__is_active=True).exists(),
    })
    return render(request, 'sat/student_practice.html', context)


# Removed shadowed legacy definition: practice_tests (clean v5604)

@login_required(login_url='/login/')
@require_POST
def save_test_module_draft(request):
    try:
        payload = json.loads(request.body.decode('utf-8')) if request.body else {}
    except (TypeError, ValueError, json.JSONDecodeError):
        return JsonResponse({'ok': False, 'error': 'Invalid JSON payload.'}, status=400)
    if not isinstance(payload, dict):  # V73
        return JsonResponse({'ok': False, 'error': 'Invalid JSON payload.'}, status=400)

    test_name = payload.get('test')
    section = _normalize_test_section(payload.get('section'))
    module = _normalize_test_module(payload.get('module'))
    attempt_id = payload.get('attempt_id') or payload.get('attemptId')
    if not test_name or section not in {'english', 'math'} or module not in {'m1', 'm2'} or not attempt_id:
        return JsonResponse({'ok': False, 'error': 'test, attempt_id, section, and module are required.'}, status=400)

    try:
        attempt_id = uuid.UUID(str(attempt_id))
    except (TypeError, ValueError, AttributeError):
        return JsonResponse({'ok': False, 'error': 'Invalid attempt_id.'}, status=400)

    test_type = payload.get('test_type') or payload.get('testType') or 'regular'
    if test_type == 'makeup':
        makeup_test = get_object_or_404(MakeupTest, name=test_name)
        if not makeup_test.groups.filter(id__in=request.user.groups.values_list('id', flat=True)).exists():
            return JsonResponse({'ok': False, 'error': 'You do not have access to this makeup test.'}, status=403)
        with transaction.atomic():
            stage = TestStage.objects.select_for_update().filter(
                user=request.user,
                makeup_test=makeup_test,
                test_type='makeup',
            ).order_by('-updated_at', '-created_at', '-id').first()
            if not stage or stage.attempt_id != attempt_id:
                return JsonResponse({
                    'ok': False,
                    'error': 'This makeup-test tab belongs to an old attempt.',
                    'redirect_url': reverse('makeup_test_module_root', kwargs={'pk': makeup_test.name}),
                }, status=409)
            sequence = get_makeup_test_sequence(makeup_test)
            current_step = sequence[stage.stage - 1] if 1 <= stage.stage <= len(sequence) else None
            if current_step != (section, module):
                return JsonResponse({
                    'ok': False,
                    'error': 'This makeup module is no longer active.',
                    'redirect_url': _makeup_redirect_url(makeup_test, stage),
                }, status=409)
            is_valid, error, canonical_answers = _canonical_partial_makeup_answers(
                makeup_test, section, module, payload.get('answers') or []
            )
            if not is_valid:
                return JsonResponse({'ok': False, 'error': error}, status=400)
            draft = _ensure_makeup_module_draft(stage, section, module)
            if _draft_remaining_seconds(draft) <= 0:
                return JsonResponse({'ok': False, 'error': 'Time is over for this module.', 'time_over': True}, status=409)
            questions = list(makeup_test.get_module_questions(section, _module_db_name(module)) or [])
            expected_count = len(questions)
            eliminated = payload.get('eliminated_choices', payload.get('eliminatedChoices'))
            if not isinstance(eliminated, list):
                eliminated = [[] for _ in range(expected_count)]
            eliminated = [
                [str(choice).upper() for choice in row if str(choice).upper() in {'A', 'B', 'C', 'D'}]
                if isinstance(row, list) else []
                for row in eliminated[:expected_count]
            ]
            eliminated.extend([[] for _ in range(expected_count - len(eliminated))])
            marked = payload.get('marked_for_review', payload.get('markedForReview'))
            marked = [bool(item) for item in marked[:expected_count]] if isinstance(marked, list) else []
            marked.extend([False for _ in range(expected_count - len(marked))])
            try:
                current_index = int(payload.get('current_question_index', payload.get('currentQuestionIndex', 0)) or 0)
            except (TypeError, ValueError):
                current_index = 0
            draft.answers = canonical_answers
            draft.time_spent = [max(int(item.get('time_spent', 0) or 0), 0) for item in canonical_answers]
            draft.eliminated_choices = eliminated
            draft.marked_for_review = marked
            draft.current_question_index = min(max(current_index, 0), max(expected_count - 1, 0))
            draft.save(update_fields=[
                'answers', 'time_spent', 'eliminated_choices', 'marked_for_review',
                'current_question_index', 'updated_at',
            ])
        return JsonResponse({
            'ok': True,
            'saved': True,
            'remaining_seconds': _draft_remaining_seconds(draft),
            'deadline_at': int(draft.deadline_at.timestamp() * 1000),
            'server_now': int(timezone.now().timestamp() * 1000),
            'saved_at': int((draft.updated_at or timezone.now()).timestamp() * 1000),
        })

    test_obj = get_object_or_404(Test, name=test_name)
    classroom = _get_classroom_context_from_id(
        request.user,
        payload.get('classroom_id') or payload.get('classroomId'),
        test_obj=test_obj,
    )
    if not _test_attempts_open(test_obj, request.user):
        return _closed_test_json(test_obj, classroom=classroom)
    if classroom is None and not user_has_test_access(request.user, test_obj):
        return JsonResponse({'ok': False, 'error': 'You do not have access to this test.'}, status=403)

    with transaction.atomic():
        stage = TestStage.objects.select_for_update().filter(
            user=request.user,
            test=test_obj,
            classroom=classroom,
            test_type='regular',
        ).order_by('-updated_at', '-created_at', '-id').first()
        if not stage or stage.attempt_id != attempt_id:
            return JsonResponse({
                'ok': False,
                'error': 'This test tab belongs to an old attempt.',
                'redirect_url': _regular_module_redirect_url(test_obj, stage, classroom) if stage else _results_url_for_test(test_obj, classroom=classroom),
            }, status=409)

        current_step = get_current_test_step(stage)
        if current_step != (section, module):
            return JsonResponse({
                'ok': False,
                'error': 'This module is no longer active.',
                'redirect_url': _regular_module_redirect_url(test_obj, stage, classroom),
            }, status=409)

        is_valid, error, canonical_answers = _canonical_partial_module_answers(
            test_obj, section, module, payload.get('answers') or []
        )
        if not is_valid:
            return JsonResponse({'ok': False, 'error': error}, status=400)

        draft = _ensure_regular_module_draft(stage, section, module, classroom=classroom)
        if _draft_remaining_seconds(draft) <= 0:
            return JsonResponse({
                'ok': False,
                'error': 'Time is over for this module.',
                'time_over': True,
            }, status=409)

        question_queryset = _module_questions_queryset(test_obj, section, module)
        expected_count = question_queryset.count() if question_queryset is not None else 0

        def bounded_list(value, fallback, nested=False):
            if not isinstance(value, list):
                return fallback
            result = value[:expected_count]
            while len(result) < expected_count:
                result.append([] if nested else False)
            return result

        try:
            current_index = int(payload.get('current_question_index', payload.get('currentQuestionIndex', 0)) or 0)
        except (TypeError, ValueError):
            current_index = 0

        draft.answers = canonical_answers
        draft.time_spent = [
            max(int(item.get('time_spent', 0) or 0), 0)
            for item in canonical_answers
        ]
        draft.eliminated_choices = bounded_list(
            payload.get('eliminated_choices', payload.get('eliminatedChoices')),
            [[] for _ in range(expected_count)],
            nested=True,
        )
        draft.marked_for_review = bounded_list(
            payload.get('marked_for_review', payload.get('markedForReview')),
            [False for _ in range(expected_count)],
        )
        draft.current_question_index = min(max(current_index, 0), max(expected_count - 1, 0))
        draft.save(update_fields=[
            'answers', 'time_spent', 'eliminated_choices', 'marked_for_review',
            'current_question_index', 'updated_at',
        ])

    return JsonResponse({
        'ok': True,
        'saved': True,
        'remaining_seconds': _draft_remaining_seconds(draft),
        'deadline_at': int(draft.deadline_at.timestamp() * 1000),
        'server_now': int(timezone.now().timestamp() * 1000),
        'saved_at': int((draft.updated_at or timezone.now()).timestamp() * 1000),
    })


@login_required(login_url='/login/')
def check_the_answers(request):
    if request.method != 'POST':
        return JsonResponse({'ok': False, 'error': 'POST method required.'}, status=405)

    payload = {}

    raw_body = request.body.decode('utf-8', errors='ignore').strip()
    if raw_body:
        try:
            payload = json.loads(raw_body)
        except json.JSONDecodeError:
            payload = {}

    if not payload:
        payload = request.POST.dict()

    if not payload:
        return JsonResponse({'ok': False, 'error': 'Empty request payload.'}, status=400)

    # ---------- CASE 1: full module submit ----------
    if 'answers' in payload:
        answers = payload.get('answers') or []
        section = payload.get('section')
        test_name = payload.get('test')
        module = payload.get('module')

        if not test_name or not section or not module:
            return JsonResponse({'ok': False, 'error': 'test, section, and module are required.'}, status=400)

        if not isinstance(answers, list):
            return JsonResponse({'ok': False, 'error': 'answers must be a list.'}, status=400)

        test_type = payload.get('test_type') or payload.get('testType') or 'regular'
        answers_payload = json.dumps({'answers': answers})

        if test_type == 'makeup':
            makeup_test_obj = MakeupTest.objects.filter(name=test_name).first()
            if not makeup_test_obj:
                return JsonResponse({'ok': False, 'error': 'Makeup test not found.'}, status=404)
            if not makeup_test_obj.groups.filter(id__in=request.user.groups.values_list('id', flat=True)).exists():
                return JsonResponse({'ok': False, 'error': 'You do not have access to this makeup test.'}, status=403)

            section = _normalize_test_section(section)
            module = _normalize_test_module(module)
            payload_attempt_id = payload.get('attempt_id') or payload.get('attemptId')
            try:
                payload_attempt_id = uuid.UUID(str(payload_attempt_id))
            except (TypeError, ValueError, AttributeError):
                return JsonResponse({'ok': False, 'error': 'Valid attempt_id is required.'}, status=400)

            is_valid, validation_error, canonical_answers = _validate_makeup_module_answers(
                makeup_test_obj, section, module, answers
            )
            if not is_valid:
                return JsonResponse({'ok': False, 'error': validation_error}, status=400)

            with transaction.atomic():
                test_stage = TestStage.objects.select_for_update().filter(
                    user=request.user,
                    makeup_test=makeup_test_obj,
                    test_type='makeup',
                ).order_by('-updated_at', '-created_at', '-id').first()
                if not test_stage or test_stage.attempt_id != payload_attempt_id:
                    return JsonResponse({
                        'ok': False,
                        'error': 'This makeup-test tab belongs to an old attempt.',
                        'redirect_url': reverse('makeup_test_module_root', kwargs={'pk': makeup_test_obj.name}),
                    }, status=409)

                sequence = get_makeup_test_sequence(makeup_test_obj)
                current_step = (
                    sequence[test_stage.stage - 1]
                    if 1 <= test_stage.stage <= len(sequence)
                    else None
                )
                existing_module = TestModule.objects.filter(
                    user=request.user,
                    makeup_test=makeup_test_obj,
                    test_type='makeup',
                    section=section,
                    module=module,
                    attempt_id=test_stage.attempt_id,
                ).first()
                if existing_module:
                    redirect_url = (
                        reverse('makeup_test_module_root', kwargs={'pk': makeup_test_obj.name})
                        if current_step is not None
                        else reverse('student_dashboard_root')
                    )
                    return JsonResponse({
                        'ok': True,
                        'saved': True,
                        'already_submitted': True,
                        'redirect_url': redirect_url,
                    })

                if current_step != (section, module):
                    return JsonResponse({
                        'ok': False,
                        'error': 'This makeup module is no longer active.',
                        'redirect_url': reverse('makeup_test_module_root', kwargs={'pk': makeup_test_obj.name}),
                    }, status=409)

                active_draft = MakeupTestModuleDraft.objects.select_for_update().filter(
                    user=request.user,
                    makeup_test=makeup_test_obj,
                    attempt_id=test_stage.attempt_id,
                    section=section,
                    module=module,
                ).first()
                if not active_draft:
                    return JsonResponse({
                        'ok': False,
                        'error': 'Open the active makeup module before submitting it.',
                        'redirect_url': reverse('makeup_test_module_root', kwargs={'pk': makeup_test_obj.name}),
                    }, status=409)
                # Defense in depth for a bad client clock. A browser that believes
                # the deadline has passed may only force-submit when the server agrees.
                # This prevents a device clock that is +5/+40 minutes ahead from
                # instantly finishing every module.
                server_remaining = _draft_remaining_seconds(active_draft)
                if bool(payload.get('deadline_reached')) and server_remaining > 0:
                    return JsonResponse({
                        'ok': False,
                        'error': 'Timer was resynchronised with the server.',
                        'timer_not_expired': True,
                        'remaining_seconds': server_remaining,
                        'deadline_at': int(active_draft.deadline_at.timestamp() * 1000),
                        'server_now': int(timezone.now().timestamp() * 1000),
                    }, status=409)

                submitted_after_deadline = active_draft.deadline_at <= timezone.now()
                recovered_deadline_snapshot = False
                if submitted_after_deadline:
                    if _deadline_snapshot_recovery_allowed(active_draft, payload):
                        recovered_deadline_snapshot = True
                    else:
                        canonical_answers = _complete_makeup_answers_from_draft(
                            makeup_test_obj, section, module, active_draft
                        )
                _submit_makeup_module_locked(
                    test_stage, section, module, canonical_answers
                )
                redirect_url = _makeup_redirect_url(makeup_test_obj, test_stage)

            return JsonResponse({
                'ok': True,
                'saved': True,
                'section': section,
                'module': module,
                'test': test_name,
                'test_type': 'makeup',
                'redirect_url': redirect_url,
                'submitted_after_deadline': submitted_after_deadline,
                'recovered_deadline_snapshot': recovered_deadline_snapshot,
            })

        try:
            test_obj = Test.objects.get(name=test_name)
        except Test.DoesNotExist:
            return JsonResponse({'ok': False, 'error': 'Test not found.'}, status=404)

        classroom = _get_classroom_context_from_id(
            request.user,
            payload.get('classroom_id') or payload.get('classroomId'),
            test_obj=test_obj,
        )
        if not _test_attempts_open(test_obj, request.user):
            return _closed_test_json(test_obj, classroom=classroom)

        if classroom is None and not user_has_test_access(request.user, test_obj):
            return JsonResponse({'ok': False, 'error': 'You do not have access to this test.'}, status=403)

        section = _normalize_test_section(section)
        module = _normalize_test_module(module)
        payload_attempt_id = payload.get('attempt_id') or payload.get('attemptId')
        if not payload_attempt_id:
            return JsonResponse({
                'ok': False,
                'error': 'attempt_id is required for a timed module submission.',
            }, status=400)
        try:
            payload_attempt_id = uuid.UUID(str(payload_attempt_id))
        except (TypeError, ValueError, AttributeError):
            return JsonResponse({'ok': False, 'error': 'Invalid attempt_id.'}, status=400)

        is_valid, validation_error, canonical_answers = _validate_regular_module_answers(test_obj, section, module, answers)
        if not is_valid:
            return JsonResponse({'ok': False, 'error': validation_error}, status=400)

        with transaction.atomic():
            test_stage = TestStage.objects.select_for_update().filter(
                user=request.user,
                test=test_obj,
                classroom=classroom,
                test_type='regular',
            ).order_by('-updated_at', '-created_at', '-id').first()
            if not test_stage:
                test_stage = TestStage.objects.create(
                    user=request.user,
                    test=test_obj,
                    classroom=classroom,
                    test_type='regular',
                    stage=1,
                    attempt_started_at=timezone.now(),
                )

            if payload_attempt_id and test_stage.attempt_id != payload_attempt_id:
                return JsonResponse({
                    'ok': False,
                    'error': 'This test tab belongs to an old attempt.',
                    'redirect_url': _regular_module_redirect_url(test_obj, test_stage, classroom),
                }, status=409)

            current_step = get_current_test_step(test_stage)
            existing_module = TestModule.objects.filter(
                user=request.user,
                test=test_obj,
                classroom=classroom,
                test_type='regular',
                section=section,
                module=module,
                attempt_id=test_stage.attempt_id,
            ).first()

            # Idempotency: a retry after a successful submit must never advance twice.
            if existing_module:
                redirect_url = _regular_module_redirect_url(test_obj, test_stage, classroom)
                return JsonResponse({
                    'ok': True,
                    'saved': True,
                    'already_submitted': True,
                    'redirect_url': redirect_url,
                })

            if current_step != (section, module):
                expected = f"{current_step[0]} / {current_step[1]}" if current_step else 'finished'
                return JsonResponse({
                    'ok': False,
                    'error': f'Invalid module order. Expected {expected}.',
                    'redirect_url': _regular_module_redirect_url(test_obj, test_stage, classroom),
                }, status=409)

            # A regular timed module must have been opened/saved first so the
            # server has an authoritative start time. Without this check a forged
            # direct POST could submit a module without ever starting its timer.
            active_draft = TestModuleDraft.objects.filter(
                user=request.user,
                test=test_obj,
                classroom=classroom,
                attempt_id=test_stage.attempt_id,
                section=section,
                module=module,
            ).first()
            if not active_draft:
                return JsonResponse({
                    'ok': False,
                    'error': 'Open the active module before submitting it.',
                    'redirect_url': _regular_module_redirect_url(test_obj, test_stage, classroom),
                }, status=409)

            # The deadline is server-authoritative. A browser may only claim
            # deadline_reached when the server clock agrees. This is critical because
            # student device clocks can be several minutes ahead and previously caused
            # early/immediate module completion.
            server_remaining = _draft_remaining_seconds(active_draft)
            if bool(payload.get('deadline_reached')) and server_remaining > 0:
                return JsonResponse({
                    'ok': False,
                    'error': 'Timer was resynchronised with the server.',
                    'timer_not_expired': True,
                    'remaining_seconds': server_remaining,
                    'deadline_at': int(active_draft.deadline_at.timestamp() * 1000),
                    'server_now': int(timezone.now().timestamp() * 1000),
                }, status=409)

            # A forged or delayed request may not change answers after time expires;
            # in that case submit the last server draft exactly as it stood at 0:00.
            submitted_after_deadline = active_draft.deadline_at <= timezone.now()
            recovered_deadline_snapshot = False
            if submitted_after_deadline:
                if _deadline_snapshot_recovery_allowed(active_draft, payload):
                    recovered_deadline_snapshot = True
                else:
                    canonical_answers = _complete_answers_from_draft(
                        test_obj, section, module, active_draft
                    )

            _submit_regular_module_locked(
                test_stage,
                test_obj,
                classroom,
                section,
                module,
                canonical_answers,
            )
            redirect_url = _regular_module_redirect_url(test_obj, test_stage, classroom)

        return JsonResponse({
            'ok': True,
            'saved': True,
            'section': section,
            'module': module,
            'test': test_name,
            'test_type': 'regular',
            'classroom_id': classroom.id if classroom else None,
            'redirect_url': redirect_url,
            'submitted_after_deadline': submitted_after_deadline,
            'recovered_deadline_snapshot': recovered_deadline_snapshot,
        })

    # ---------- CASE 2: single answer check ----------
    # Never reveal correctness during a live SAT attempt. The old endpoint made it
    # possible to script-check every option before submitting a module.
    if not (request.user.is_staff or request.user.is_superuser or is_member(request.user, ['Admin', 'Tester'])):
        return JsonResponse({
            'ok': False,
            'error': 'Single-answer checking is disabled during SAT tests.',
        }, status=403)

    question_id = payload.get('questionID') or payload.get('question_id') or payload.get('id')
    answer = payload.get('answer')

    if question_id in [None, '']:
        return JsonResponse({'ok': False, 'error': 'questionID is required.'}, status=400)

    try:
        question_id = int(question_id)
    except (TypeError, ValueError):
        return JsonResponse({'ok': False, 'error': 'Invalid questionID.'}, status=400)

    question = English_Question.objects.filter(id=question_id).first()
    section = 'english'

    if not question:
        question = Math_Question.objects.filter(id=question_id).first()
        section = 'math'

    if not question:
        return JsonResponse({'ok': False, 'error': 'Question not found.'}, status=404)

    if question.test and not _test_attempts_open(question.test, request.user):
        return _closed_test_json(question.test)
    if question.test and not user_has_test_access(request.user, question.test):
        return JsonResponse({'ok': False, 'error': 'You do not have access to this question.'}, status=403)

    if section == 'english':
        is_correct = check_english_answer(question, answer)
    else:
        is_correct = check_written(answer, question.answer)

    return JsonResponse({
        'ok': True,
        'questionID': question_id,
        'is_correct': is_correct,
        'correct_answer': None,
        'your_answer': answer,
        'section': section,
    })

@login_required(login_url='login')
@require_POST  # V73 security: a GET that writes could be fired cross-site (<img src>) to flag any student
def punishment(request, pk):
    user = request.user
    # Remove redundant .save() call - create() already saves the object
    Punishment.objects.create(user=user, name=pk)
    return HttpResponse('You tried to cheat! Admins will be notified about this!')


@login_required(login_url='login')
def results(request, test):
    user = request.user
    test_obj = get_object_or_404(Test, name=test)
    # V55 Unified Tests: the URL/UI is always canonical and classroom-free.
    # A selected historical review may still point at legacy classroom-scoped
    # TestModule rows; that scope is internal only and never appears in the URL.
    classroom = None
    attempt_scope_classroom = None

    _backfill_completed_attempt_reviews(user, test_obj, classroom=None)

    review_key = request.GET.get('review_key')
    attempts = list(TestReview.objects.filter(
        user=user,
        test=test_obj,
        score__isnull=False,
    ).select_related('classroom').order_by('-created_at'))
    selected_review = None

    # Do not automatically select the latest review when review_key is absent.
    # A fresh retake finishes by opening /results/<test> without review_key;
    # in that case we must score the current scoped TestStage.attempt_id.
    if review_key:
        selected_review = next((rev for rev in attempts if rev.key == review_key), None)
        if not selected_review:
            return HttpResponse("Selected attempt was not found.", status=404)
        attempt_scope_classroom = selected_review.classroom

    attempt_id = None
    requested_attempt_id = request.GET.get('attempt_id')
    if requested_attempt_id and not selected_review:
        try:
            requested_attempt_uuid = uuid.UUID(str(requested_attempt_id))
        except (TypeError, ValueError, AttributeError):
            return HttpResponse("Invalid attempt identifier.", status=400)

        stage_matches = TestStage.objects.filter(
            user=user,
            test=test_obj,
            attempt_id=requested_attempt_uuid,
            test_type='regular',
            **_classroom_scope_filter(attempt_scope_classroom),
        ).exists()
        module_matches = TestModule.objects.filter(
            user=user,
            test=test_obj,
            attempt_id=requested_attempt_uuid,
            test_type='regular',
            **_classroom_scope_filter(attempt_scope_classroom),
        ).exists()
        if not stage_matches and not module_matches:
            return HttpResponse("Selected attempt was not found.", status=404)
        attempt_id = requested_attempt_uuid

    if attempt_id is None:
        attempt_id = _resolve_attempt_id(
            user,
            test_obj,
            selected_review=selected_review,
            classroom=attempt_scope_classroom,
        )

    attempt_mode = _attempt_run_mode(user, test_obj, attempt_id, classroom=attempt_scope_classroom)
    test_mode = _score_mode_for_run_mode(test_obj, attempt_mode)
    has_english = test_mode in ['full', 'ebrw_only']
    has_math = test_mode in ['full', 'math_only']

    required_modules = _required_modules_for_test(test_obj, mode=attempt_mode)
    if not required_modules:
        return HttpResponse("Questions are not found", status=404)

    latest_modules = _load_latest_modules(user, test_obj, attempt_id=attempt_id, classroom=attempt_scope_classroom)

    missing_modules = []
    for section, module in required_modules:
        key = f"{section}_{module}"
        if key not in latest_modules:
            missing_modules.append(key)

    if missing_modules:
        messages.warning(request, "Finish the active module before opening results.")
        stage = _get_resumable_stage(user, test_obj, classroom=attempt_scope_classroom)
        if stage:
            return redirect('practice_test_module_root', pk=test_obj.name)
        return HttpResponse("The attempt is incomplete and cannot be scored yet.", status=409)

    questions = {
        'english': {'m1': [], 'm2': []},
        'math': {'m1': [], 'm2': []}
    }

    correct_counts = {
        'english': {'m1': 0, 'm2': 0},
        'math': {'m1': 0, 'm2': 0}
    }
    time_spent_totals = {
        'english': {'m1': 0, 'm2': 0},
        'math': {'m1': 0, 'm2': 0}
    }

    modules_to_process = []
    for section, module in required_modules:
        key = f"{section}_{module}"
        module_obj = latest_modules.get(key)
        if module_obj:
            modules_to_process.append(module_obj)

    english_question_map, math_question_map = _build_question_maps(modules_to_process)

    for module in modules_to_process:
        answers_list = _safe_answers_list(module.answers)

        sec = module.section
        mod = module.module

        if sec not in ['english', 'math'] or mod not in ['m1', 'm2']:
            continue

        for answer in answers_list:
            try:
                time_spent = int(answer.get('time_spent', 0) or 0)
                time_spent_totals[sec][mod] += time_spent

                question_id = int(answer['questionID'])
                if sec == 'english':
                    q_obj = english_question_map.get(question_id)
                    is_correct = bool(q_obj and check_english_answer(q_obj, answer.get('answer')))
                else:
                    q_obj = math_question_map.get(question_id)
                    raw_answer = answer.get('answer')
                    is_correct = bool(q_obj and raw_answer is not None and check_written(raw_answer, q_obj.answer))

                if not q_obj:
                    continue

                if is_correct:
                    correct_counts[sec][mod] += 1

                questions[sec][mod].append({
                    'id': answer['questionID'],
                    'status': 'correct' if is_correct else 'incorrect',
                    'answer': answer.get('answer'),
                    'number': q_obj.number,
                    'time_spent': time_spent
                })
            except Exception:
                continue

    score = _score_from_counts(test_mode, correct_counts, _module_totals_for_run(test_obj, required_modules))

    current_stage = _latest_regular_test_stage(user, test_obj, classroom=attempt_scope_classroom)
    current_attempt_id = attempt_id or (current_stage.attempt_id if current_stage else None)

    if selected_review and selected_review.attempt_id:
        testreview = selected_review
    else:
        testreview, created = _get_or_create_attempt_review(
            user, test_obj, current_attempt_id or uuid.uuid4(), attempt_scope_classroom,
        )
        if created:
            if user.groups.filter(name='OFFLINE').exists():
                testreview.duration = timedelta(days=3)
                testreview.save(update_fields=['duration'])
        elif not testreview.key:
            testreview.update_key()

    if not review_key:
        # A stored score is history: set it once. Re-scoring on every view let a
        # later answer-key edit silently rewrite past results. Deliberate
        # re-scoring goes through `manage.py rescore_sat_reviews`.
        if testreview.score is None:
            testreview.score = score['total'] if isinstance(score, dict) else 0
            testreview.save(update_fields=['score'])
        _snapshot_review_attempt_metadata(
            testreview,
            user,
            test_obj,
            current_attempt_id,
            classroom=attempt_scope_classroom,
        )

    homework_sync = _sync_homework_from_scored_review(user, testreview)

    key = testreview.key
    selected_review = testreview

    attempts = list(TestReview.objects.filter(
        user=user,
        test=test_obj,
        score__isnull=False,
    ).select_related('classroom').order_by('-created_at'))
    if selected_review:
        selected_review = next((attempt for attempt in attempts if attempt.key == selected_review.key), selected_review)

    english_total_correct = correct_counts['english']['m1'] + correct_counts['english']['m2']
    math_total_correct = correct_counts['math']['m1'] + correct_counts['math']['m2']

    english_total_time = time_spent_totals['english']['m1'] + time_spent_totals['english']['m2']
    math_total_time = time_spent_totals['math']['m1'] + time_spent_totals['math']['m2']

    total_correct = english_total_correct + math_total_correct
    total_time = english_total_time + math_total_time

    stats = {
        'total': total_correct,
        'test': test_obj.name,
        'time_spent': total_time,
        'english_time': english_total_time,
        'math_time': math_total_time,
    }

    status = {
        'english': has_english,
        'math': has_math,
        'total': True
    }

    return render(request, 'test/results.html', {
        **student_workspace_context(user, active='tests', enabled=True),
        'results_base_template': 'sat/student_workspace.html',
        "status": status,
        'score': score,
        'stats': stats,
        'key': key,
        'questions': questions,
        'domains': testreview.domains,
        'test_mode': test_mode,
        'has_english': has_english,
        'has_math': has_math,
        'attempts': attempts,
        'attempt_options': _build_review_attempt_options(attempts, selected_review, classroom=None),
        'selected_review_key': selected_review.key if selected_review else '',
        'selected_review': selected_review,
        'review_key': review_key,
        'homework_submit_candidates': homework_sync.get('candidates', []),
        'homework_auto_submitted': homework_sync.get('auto_submitted', []),
        'classroom': classroom,
        'available_slots': {f'{section}_{module}' for section, module in required_modules},
        'has_english_m1': ('english', 'm1') in required_modules,
        'has_english_m2': ('english', 'm2') in required_modules,
        'has_math_m1': ('math', 'm1') in required_modules,
        'has_math_m2': ('math', 'm2') in required_modules,
    })

def _test_module_inventory(test_ids):
    """Batch SAT question counts for test cards/covers in exactly two queries."""
    ids = [str(value) for value in test_ids if value]
    inventory = defaultdict(dict)
    if not ids:
        return inventory

    for row in (
        English_Question.objects
        .filter(test_id__in=ids, module__in=['module_1', 'module_2'])
        .values('test_id', 'module')
        .annotate(total=Count('id'))
    ):
        inventory[row['test_id']][('english', _normalize_test_module(row['module']))] = int(row['total'] or 0)

    for row in (
        Math_Question.objects
        .filter(test_id__in=ids, module__in=['module_1', 'module_2'])
        .values('test_id', 'module')
        .annotate(total=Count('id'))
    ):
        inventory[row['test_id']][('math', _normalize_test_module(row['module']))] = int(row['total'] or 0)

    return inventory


def _test_sequence_from_inventory(module_counts, mode='full_test'):
    mode = _normalize_test_run_mode(mode, 'full_test')
    wanted = {
        'full_test': [('english', 'm1'), ('english', 'm2'), ('math', 'm1'), ('math', 'm2')],
        'rw_only': [('english', 'm1'), ('english', 'm2')],
        'math_only': [('math', 'm1'), ('math', 'm2')],
        'single_english_m1': [('english', 'm1')],
        'single_english_m2': [('english', 'm2')],
        'single_math_m1': [('math', 'm1')],
        'single_math_m2': [('math', 'm2')],
    }.get(mode, [])
    return [slot for slot in wanted if int(module_counts.get(slot, 0) or 0) > 0]


def _build_test_start_overview_from_inventory(module_counts, user, mode='full_test', durations=None):
    durations = durations or {
        'english': _module_duration_seconds(user, 'english'),
        'math': _module_duration_seconds(user, 'math'),
    }

    def stats_for(run_mode):
        rows = []
        total_questions = 0
        total_seconds = 0
        for section, module in _test_sequence_from_inventory(module_counts, run_mode):
            question_count = int(module_counts.get((section, module), 0) or 0)
            duration_seconds = int(durations.get(section) or (1920 if section == 'english' else 2100))
            total_questions += question_count
            total_seconds += duration_seconds
            rows.append({
                'section': section,
                'section_label': 'Reading and Writing' if section == 'english' else 'Mathematics',
                'module': module,
                'module_number': 1 if module == 'm1' else 2,
                'question_count': question_count,
                'duration_minutes': max(round(duration_seconds / 60), 1),
            })
        return {
            'mode': run_mode,
            'module_rows': rows,
            'question_count': total_questions,
            'module_count': len(rows),
            'duration_minutes': max(round(total_seconds / 60), 1) if rows else 0,
        }

    full = stats_for('full_test')
    main_options = []
    for option_mode, label, description, icon in (
        ('full_test', 'Full Test', 'Reading & Writing + Math', 'fa-bullseye'),
        ('rw_only', 'Reading & Writing', 'Both Reading & Writing modules', 'fa-book'),
        ('math_only', 'Math', 'Both Math modules', 'fa-calculator'),
    ):
        stats = stats_for(option_mode)
        if stats['module_count']:
            stats.update({'label': label, 'description': description, 'icon': icon})
            main_options.append(stats)

    single_options = []
    for option_mode, label in (
        ('single_english_m1', 'RW Module 1'),
        ('single_english_m2', 'RW Module 2'),
        ('single_math_m1', 'Math Module 1'),
        ('single_math_m2', 'Math Module 2'),
    ):
        stats = stats_for(option_mode)
        if stats['module_count']:
            stats.update({'label': label})
            single_options.append(stats)

    selected_mode = _normalize_test_run_mode(mode, 'full_test')
    selected = stats_for(selected_mode)
    if not selected['module_count']:
        selected_mode = 'full_test'
        selected = full

    return {
        'module_rows': selected['module_rows'],
        'total_questions': selected['question_count'],
        'total_modules': selected['module_count'],
        'total_duration_minutes': selected['duration_minutes'],
        'test_mode_options': main_options,
        'single_module_options': single_options,
        'selected_test_mode': selected_mode,
    }


def _build_test_start_overview(test_obj, user, mode='full_test'):
    """Fast start overview: two grouped question queries instead of dozens."""
    inventory = _test_module_inventory([test_obj.pk])
    return _build_test_start_overview_from_inventory(
        inventory.get(test_obj.pk, {}),
        user,
        mode=mode,
    )


def _configured_test_cover_context(request, test_obj, *, classroom=None, homework_assignment=None):
    """Build the clean post-configuration cover.

    Practice Tests keep student-controlled configuration. Homework overrides both
    test mode and integrity with teacher-selected locked requirements.
    """
    if homework_assignment:
        selected_mode = _normalize_test_run_mode(
            homework_assignment.required_test_mode,
            'full_test',
        )
        integrity = _homework_integrity_config(homework_assignment)
    else:
        selected_mode = _normalize_test_run_mode(request.GET.get('test_mode'), 'full_test')
        integrity = _requested_integrity_config(request, test_obj, classroom)

    start_params = {
        'test_mode': selected_mode,
        'integrity_mode': integrity['mode'],
        'integrity_max_violations': integrity['max_violations'],
        'integrity_fullscreen_required': '1' if integrity['fullscreen_required'] else '0',
    }
    if homework_assignment:
        start_params['homework'] = homework_assignment.pk

    if classroom:
        start_base = reverse(
            'student_classroom_test_module_root',
            kwargs={'classroom_id': classroom.id, 'pk': test_obj.name},
        )
    else:
        start_base = reverse('practice_test_module_root', kwargs={'pk': test_obj.name})

    overview = _build_test_start_overview(test_obj, request.user, mode=selected_mode)
    return {
        **overview,
        'selected_test_mode': selected_mode,
        'selected_integrity_mode': integrity['mode'],
        'selected_integrity_locked': bool(integrity.get('locked')) or bool(homework_assignment),
        'selected_integrity_max_violations': integrity['max_violations'],
        'selected_integrity_fullscreen_required': integrity['fullscreen_required'],
        'homework_assignment': homework_assignment,
        'homework_due_ms': _homework_countdown_payload(homework_assignment),
        'start_url': f"{start_base}?{urlencode(start_params)}",
    }


@login_required(login_url='/login/')
def start_Practise(request, pk):
    user = request.user
    test = Test.objects.filter(name=pk).first()

    if not test:
        return HttpResponse(f"Test '{pk}' does not exist.", status=404)

    # v5563: only an explicitly Event-only Test is blocked from the normal runner.
    # Merely linking a Regular / Practice Test to GlobalEvent must NOT remove it
    # from Practice. Example: DAY 60 can power a mock Event and still be available
    # later as a normal practice test for students who missed the mock.
    if getattr(test, 'test_type', Test.TYPE_REGULAR) == Test.TYPE_EVENT and not _test_library_privileged(user):
        messages.info(request, 'This test is configured as Event-only. Open it from Events when the event is available.')
        return redirect('events')
    if getattr(test, 'test_type', Test.TYPE_REGULAR) == Test.TYPE_EXAM and not can_run_exams(user):
        # V133: an exam variant is opened only by the Exam Coordinator and the owner — not by teachers.
        return HttpResponse("This test is a Mid/Final exam variant.", status=403)

    if not _test_attempts_open(test, user):
        return _redirect_closed_test(request, test)

    if not user_has_test_access(user, test) and not _lesson_test_any_session_authorized(request, test):
        if (
            getattr(test, 'test_type', Test.TYPE_REGULAR) == Test.TYPE_REGULAR
            and should_use_student_workspace(user)
            and not is_active_satmakon_student(user)
        ):
            messages.info(request, f'{test.name} is available only to current SATMakon students.')
            return redirect('practice_tests_root')
        return HttpResponse(f"Test '{pk}' is not assigned to your account.", status=403)

    homework_assignment = _homework_assignment_for_test_request(request, test)
    if request.GET.get('homework') and not homework_assignment:
        return HttpResponse('Homework assignment was not found for this test.', status=404)
    if homework_assignment and not _homework_assignment_is_open(homework_assignment):
        messages.error(request, 'This homework deadline has passed. You can still practise the test from Tests, but it can no longer be submitted as this homework.')
        return redirect('student_homework_root')

    retake_mode = str(request.GET.get('retake') or '').strip().lower()
    if retake_mode not in {'full', 'english', 'math'}:
        retake_mode = ''

    # v5550: a fresh retake is bound to its exact UUID in the browser session.
    # If any redirect/middleware sends the browser back through /start/, resume
    # that exact attempt BEFORE the historical completed-review redirect below.
    # Keep ?retake=... as an explicit request to show the retake overview.
    if not homework_assignment and not retake_mode:
        bound_stage = _bound_resumable_stage(request, user, test)
        if bound_stage:
            logger.info(
                'SAT start rescued bound attempt user=%s test=%s stage_id=%s attempt_id=%s',
                user.pk, test.pk, bound_stage.pk, bound_stage.attempt_id,
            )
            return redirect(_attempt_module_url(test, bound_stage.attempt_id))

    _v550_adopt_legacy_classroom_attempt(user, test)
    resumable_stage = _get_resumable_stage(user, test)

    # Homework launch: either bind a compatible unfinished canonical attempt, or
    # show the locked homework cover for a fresh attempt. A conflicting active
    # attempt must be finished first; we never mutate it behind the student's back.
    if homework_assignment:
        submission = _homework_submission_for_student(homework_assignment, user, create=True)
        if submission.status == ClassroomHomeworkSubmission.STATUS_SUBMITTED and submission.test_review_id:
            return redirect(_results_url_for_test(test, review_key=submission.test_review.key))
        if submission.status == ClassroomHomeworkSubmission.STATUS_COMPLETED and submission.test_review_id:
            return redirect(_results_url_for_test(test, review_key=submission.test_review.key))

        if resumable_stage:
            if _homework_stage_matches_assignment(resumable_stage, homework_assignment):
                submission.mark_in_progress(
                    source=ClassroomHomeworkSubmission.SOURCE_HOMEWORK,
                    attempt_id=resumable_stage.attempt_id,
                )
                _bind_active_attempt(request, resumable_stage)
                return redirect(_resumable_stage_module_url(resumable_stage))
            messages.warning(
                request,
                f'You already have an unfinished {test.name} attempt with different homework settings. Finish it before starting this assignment.',
            )
            _bind_active_attempt(request, resumable_stage)
            return redirect(_resumable_stage_module_url(resumable_stage))

        other_active = _find_other_resumable_regular_stage(user, test_obj=test, classroom=None)
        if other_active:
            messages.warning(
                request,
                f'Finish or resume {other_active.test.name} before starting this homework attempt.',
            )
            return redirect(_resumable_stage_module_url(other_active))

        submission.mark_in_progress(source=ClassroomHomeworkSubmission.SOURCE_HOMEWORK)
        return render(request, 'test/test_modules.html', {
            'test': test,
            'has_active_attempt': False,
            **_configured_test_cover_context(
                request,
                test,
                classroom=None,
                homework_assignment=homework_assignment,
            ),
        })

    attempt_info = attempt_limits.state(user, test)
    if attempt_info['exhausted'] and not resumable_stage and (retake_mode or str(request.GET.get('configured') or '').strip().lower() in {'1', 'true', 'yes'}):
        return redirect(attempt_limits.limit_url(test))

    if retake_mode:
        blocked_stage = resumable_stage or _find_other_resumable_regular_stage(
            user, test_obj=test, classroom=None,
        )
        action_name = (
            'practice_test_restart_root'
            if retake_mode == 'full'
            else 'practice_test_restart_section_root'
        )
        action_kwargs = {'pk': test.name}
        if retake_mode != 'full':
            action_kwargs['section'] = retake_mode

        return render(request, 'test/test_modules.html', {
            'test': test,
            'has_active_attempt': bool(resumable_stage),
            'retake_mode': retake_mode,
            'retake_action_url': reverse(action_name, kwargs=action_kwargs),
            'attempt_info': attempt_info,
            'blocked_active_attempt': blocked_stage,
            'blocked_active_url': _resumable_stage_module_url(blocked_stage) if blocked_stage else '',
            'start_url': '',
            **_build_test_start_overview(test, user),
            **_integrity_overview_context(request, test, None),
        })

    if resumable_stage:
        _bind_active_attempt(request, resumable_stage)
        return redirect(_resumable_stage_module_url(resumable_stage))

    other_active = _find_other_resumable_regular_stage(user, test_obj=test, classroom=None)
    if other_active:
        return render(request, 'test/test_modules.html', {
            'test': test,
            'has_active_attempt': False,
            'blocked_active_attempt': other_active,
            'blocked_active_url': _resumable_stage_module_url(other_active),
            'start_url': '',
            **_build_test_start_overview(test, user),
            **_integrity_overview_context(request, test, None),
        })

    completed_review = TestReview.objects.filter(
        user=user,
        test=test,
        score__isnull=False,
        **_classroom_scope_filter(None),
    ).order_by('-created_at').first()

    configured = str(request.GET.get('configured') or '').strip().lower() in {'1', 'true', 'yes'}
    if configured:
        # v5551: the Tests/Dashboard configuration flow is also the entry point
        # for a completed practice test.  Previously this request was intercepted
        # by the historical-review redirect above, producing the exact production
        # symptom:
        #   GET /tests/DAY1/start/?configured=1&... -> 302 /results/
        # A configured launch after a scored attempt must become a retake overview
        # instead.  No TestStage is created until the student confirms Start.
        if completed_review:
            logger.info(
                'SAT configured completed test bridged to retake overview user=%s test=%s review=%s',
                user.pk, test.pk, completed_review.pk,
            )
            selected_mode = _normalize_test_run_mode(request.GET.get('test_mode'), 'full_test')
            return render(request, 'test/test_modules.html', {
                'test': test,
                'has_active_attempt': False,
                'retake_mode': 'full',
                'retake_action_url': reverse('practice_test_restart_root', kwargs={'pk': test.name}),
                'attempt_info': attempt_info,
                'blocked_active_attempt': None,
                'blocked_active_url': '',
                'start_url': '',
                **_build_test_start_overview(test, user, mode=selected_mode),
                **_integrity_overview_context(request, test, None),
            })

        return render(request, 'test/test_modules.html', {
            'test': test,
            'has_active_attempt': False,
            **_configured_test_cover_context(request, test, classroom=None),
        })

    if completed_review:
        return redirect(_results_url_for_test(test, review_key=completed_review.key))

    # Non-JS/direct-link fallback. Normal fresh starts are intercepted on
    # Practice Tests and configured before this page is opened.
    return render(request, 'test/test_modules.html', {
        'test': test,
        'has_active_attempt': False,
        'start_url': reverse('practice_test_module_root', kwargs={'pk': test.name}),
        **_build_test_start_overview(test, user),
        **_integrity_overview_context(request, test, None),
    })



def _normalize_review_choice_letter(value):
    raw = str(value or '').strip().upper()
    if not raw:
        return ''
    if raw in {'A', 'B', 'C', 'D'}:
        return raw
    prefixed = re.match(r'^([ABCD])(?:\s|[\.)\-:：])', raw)
    if prefixed:
        return prefixed.group(1)
    any_letter = re.search(r'[ABCD]', raw)
    return any_letter.group(0) if any_letter else ''


def _strip_review_choice_prefix(value, letter):
    if value is None:
        return ''
    text = str(value).strip()
    if not text:
        return ''
    if text.startswith('IMAGE:'):
        return text

    target = str(letter or '').strip().upper()
    if target not in {'A', 'B', 'C', 'D'}:
        return text

    patterns = [
        rf'^{target}\s+{target}\s*[\.\)\-:]?\s*',
        rf'^{target}{target}\s*[\.\)\-:]?\s*',
        rf'^{target}\s*[\.\)\-:]\s*',
        rf'^{target}\s+',
    ]
    for pattern in patterns:
        text = re.sub(pattern, '', text, flags=re.IGNORECASE).strip()
    return text


def _review_question_payload(question, section):
    """Serialize a review question safely and keep cleaned choices server-side.

    Review pages must not depend on JS to show the question body. If JS fails,
    the template still renders passage, question text and answer choices.
    """
    if not question:
        return {}

    if is_makon(question):
        # MakonBook-format text (synced from makonbook-api), rendered to safe HTML.
        written = bool(getattr(question, 'written', False)) if section == 'math' else (
            bool(getattr(question, 'is_open_text', False))
        )
        payload = {
            'id': question.id,
            'rich': True,
            'passage': question_display(question, 'passage'),
            'number': question.number or 0,
            'question': question_display(question, 'question'),
            'a': question_display(question, 'a', inline=True),
            'b': question_display(question, 'b', inline=True),
            'c': question_display(question, 'c', inline=True),
            'd': question_display(question, 'd', inline=True),
            'explanation': question_display(question, 'explained'),
            'graph': '',
            'written': written,
        }
        if section == 'math':
            payload['type'] = written
        else:
            payload['response_type'] = getattr(question, 'response_type', 'multiple_choice')
            payload['reference_answer'] = reference_answer(question)
        return payload

    if section == 'math':
        return {
            'id': question.id,
            'passage': question.passage or '',
            'number': question.number or 0,
            'question': question.question or '',
            'a': _strip_review_choice_prefix(question.get_a() or '', 'A'),
            'b': _strip_review_choice_prefix(question.get_b() or '', 'B'),
            'c': _strip_review_choice_prefix(question.get_c() or '', 'C'),
            'd': _strip_review_choice_prefix(question.get_d() or '', 'D'),
            'type': bool(getattr(question, 'written', False)),
            'written': bool(getattr(question, 'written', False)),
            'graph': question.get_graph() or '',
        }

    return {
        'id': question.id,
        'passage': question.passage or '',
        'number': question.number or 0,
        'question': question.question or '',
        'a': _strip_review_choice_prefix(question.a or '', 'A'),
        'b': _strip_review_choice_prefix(question.b or '', 'B'),
        'c': _strip_review_choice_prefix(question.c or '', 'C'),
        'd': _strip_review_choice_prefix(question.d or '', 'D'),
        'graph': question.graph_url() or '',
        'response_type': getattr(question, 'response_type', 'multiple_choice'),
        'written': bool(getattr(question, 'is_open_text', False)),
        'reference_answer': reference_answer(question),
    }


def _review_choices_payload(question, section):
    payload = _review_question_payload(question, section)
    choices = []
    for letter in ('A', 'B', 'C', 'D'):
        content = payload.get(letter.lower(), '') or ''
        is_image = isinstance(content, str) and content.startswith('IMAGE:')
        choices.append({
            'letter': letter,
            'rich': bool(payload.get('rich')),
            'content': '' if is_image else content,
            'is_image': is_image,
            'image_url': content[6:] if is_image else '',
        })
    return choices

def _review_prev_answer_next(module_obj, question_model, question_id):
    """Return prev id, user's answer, next id using the real module question order.

    The old code used TestModule.find_answer(), which depends on the raw order of
    submitted answers. If that payload order is stale or shuffled, Review navigation
    jumps from Q1 to the last question and Next can become disabled. This function
    sorts by the actual question numbers while still reading the user's answer from
    the submitted payload.
    """
    previous, current_answer, future = '', '', ''
    target_id = str(question_id)

    try:
        payload = json.loads(module_obj.answers or '{"answers": []}')
        answer_items = payload.get('answers', []) or []
    except Exception:
        answer_items = []

    answer_lookup = {}
    raw_ids = []
    for item in answer_items:
        item_id = item.get('questionID') or item.get('question_id') or item.get('id')
        if item_id is None:
            continue
        item_id = str(item_id)
        if item_id not in raw_ids:
            raw_ids.append(item_id)
        raw_answer = item.get('answer')
        answer_lookup[item_id] = '' if raw_answer is None else str(raw_answer)

    current_answer = answer_lookup.get(target_id, '')

    ordered_ids = []
    if raw_ids:
        questions = question_model.objects.filter(id__in=raw_ids).only('id', 'number')
        number_map = {str(q.id): (q.number if q.number is not None else 10_000, q.id) for q in questions}
        ordered_ids = sorted(
            [qid for qid in raw_ids if qid in number_map],
            key=lambda qid: (number_map[qid][0], raw_ids.index(qid)),
        )

    if target_id not in ordered_ids:
        module_map = {'m1': 'module_1', 'm2': 'module_2', 'module_1': 'module_1', 'module_2': 'module_2'}
        module_name = module_map.get(getattr(module_obj, 'module', ''), getattr(module_obj, 'module', ''))
        qs = question_model.objects.all()
        if getattr(module_obj, 'test_id', None):
            qs = qs.filter(test=module_obj.test)
        if module_name:
            qs = qs.filter(module=module_name)
        ordered_ids = [str(q.id) for q in qs.order_by('number', 'id').only('id', 'number')]

    if target_id in ordered_ids:
        idx = ordered_ids.index(target_id)
        previous = ordered_ids[idx - 1] if idx > 0 else ''
        future = ordered_ids[idx + 1] if idx < len(ordered_ids) - 1 else ''

    return previous, current_answer, future


@login_required(login_url='/login/')
def question(request, key, section, module, id):
    group, _ = Group.objects.get_or_create(name='OFFLINE')

    review = TestReview.objects.filter(key=key).select_related('user', 'test', 'makeup_test').first()
    if not review:
        return HttpResponse('This review is no longer available. A new retake may already be in progress.')

    # Owner/admin/offline check
    if request.user != review.user and not request.user.groups.filter(name='Admin').exists():
        return HttpResponseForbidden("You do not have permission to view this review.")

    if not review.is_active():
        if not (group in request.user.groups.all() or request.user.groups.filter(name='Admin').exists()):
            review_started = review.created_at.strftime('%B %d, %Y at %I:%M %p')
            review_duration = str(review.duration)
            expired_time = (review.created_at + review.duration).strftime('%B %d, %Y at %I:%M %p')

            return render(request, 'sat/review_time_over.html', {
                'test_name': review.test.name if review.test else (review.makeup_test.name if review.makeup_test else 'Unknown'),
                'review_started': review_started,
                'review_duration': review_duration,
                'expired_time': expired_time
            })

    # Review exists, but was invalidated because retake has started
    if review.score is None:
        if request.user == review.user and review.test:
            return redirect('practice_test_module_root', pk=review.test.name)
        return HttpResponse('Review is unavailable because a retake is currently in progress.')

    module_obj = TestModule.objects.filter(
        test=review.test,
        user=review.user,
        section=section,
        module=module,
        attempt_id=review.attempt_id,
        classroom_id=review.classroom_id,
    ).first()

    if not module_obj:
        if request.user == review.user and review.test:
            return redirect('practice_test_module_root', pk=review.test.name)
        return HttpResponse('Review for this section is unavailable because a retake is currently in progress.')
    if not _module_contains_question(module_obj, id):
        raise Http404('This question is not part of the selected attempt module.')

    review_question_model = English_Question if section == 'english' else Math_Question if section == 'math' else None
    if review_question_model:
        prev, answer, new = _review_prev_answer_next(module_obj, review_question_model, id)
    else:
        prev, answer, new = module_obj.find_answer(question_id=id)
    prev = reverse('practice_test_review_question_root', args=[key, section, module, prev]) if prev else ''
    new = reverse('practice_test_review_question_root', args=[key, section, module, new]) if new else ''

    attempts = list(TestReview.objects.filter(
        user=review.user,
        test=review.test,
        score__isnull=False,
        classroom_id=review.classroom_id,
    ).order_by('-created_at'))
    results_url = _review_results_url(review, classroom=review.classroom)
    attempt_options = _build_review_attempt_options(
        attempts,
        review,
        section=section,
        module=module,
        question_id=id,
        classroom=review.classroom,
    )

    if section == 'english':
        question = English_Question.objects.filter(id=id).first()
        if not question:
            return HttpResponse('Question is not found!')
        return render(request, 'test/review/test_eng.html', {
            'question': question,
            'question_payload': _review_question_payload(question, section),
            'review_choices': _review_choices_payload(question, section),
            'answered_choice': '' if question.is_open_text else _normalize_review_choice_letter(answer),
            'correct_choice': '' if question.is_open_text else _normalize_review_choice_letter(question.answer),
            'answered': answer,
            'answer_is_correct': check_english_answer(question, answer),
            'prev': prev,
            'next': new,
            'test': review.test,
            'review': review,
            'results_url': results_url,
            'attempts': attempts,
            'attempt_options': attempt_options,
            'selected_review_key': review.key,
        })

    if section == 'math':
        question = Math_Question.objects.filter(id=id).first()
        if not question:
            return HttpResponse('Question is not found!')
        return render(request, 'test/review/test_math.html', {
            'question': question,
            'question_payload': _review_question_payload(question, section),
            'review_choices': _review_choices_payload(question, section),
            'answered_choice': _normalize_review_choice_letter(answer),
            'correct_choice': _normalize_review_choice_letter(question.answer),
            'answered': answer,
            'answer_is_correct': check_written(answer, question.answer),
            'prev': prev,
            'next': new,
            'test': review.test,
            'review': review,
            'results_url': results_url,
            'attempts': attempts,
            'attempt_options': attempt_options,
            'selected_review_key': review.key,
        })

    return HttpResponse('Invalid section')


def clear(request, module, test, section):
    return render(request, 'clearing.html', {'module': module, 'test': test, 'section': section})


#
# Make UP tests goes here 
#

@login_required(login_url='/login/')
def start_makeup_test(request, pk):
    user = request.user
    user_groups = user.groups.all()

    try:
        makeup_test = MakeupTest.objects.filter(name=pk, groups__in=user_groups).distinct()[0]
    except Exception:
        return HttpResponse('Makeup Test Not Found or Permission Denied')

    test_stage = TestStage.objects.filter(user=user, makeup_test=makeup_test, test_type='makeup')
    if test_stage.exists():
        return redirect('makeup_test_module_root', pk=makeup_test.name)

    classroom = None
    approved_membership = ClassroomMembership.objects.filter(
        user=user,
        role='student',
        status='approved'
    ).select_related('classroom').first()

    if approved_membership and approved_membership.classroom:
        classroom = approved_membership.classroom

    return render(request, 'test/makeup_test_start.html', {
        'makeup_test': makeup_test,
        'classroom': classroom,
    })

@login_required(login_url='/login/')
def makeup_test_module(request, pk):
    user = request.user
    user_groups = user.groups.all()

    makeup_test = MakeupTest.objects.filter(name=pk, groups__in=user_groups).distinct().first()
    if not makeup_test:
        return HttpResponse('Permission Error', status=403)

    test_stage, created = TestStage.objects.get_or_create(
        user=user,
        makeup_test=makeup_test,
        test_type='makeup',
        defaults={'stage': 1}
    )

    sequence = get_makeup_test_sequence(makeup_test)
    if not sequence:
        return HttpResponse('No questions available for this module')

    if test_stage.stage < 1:
        test_stage.stage = 1
        test_stage.save(update_fields=['stage', 'updated_at'])

    if test_stage.stage > len(sequence):
        return redirect('student_dashboard_root')

    section, module = sequence[test_stage.stage - 1]

    existing_module = TestModule.objects.filter(
        makeup_test=makeup_test,
        section=section,
        module=module,
        user=user,
        test_type='makeup',
        attempt_id=test_stage.attempt_id
    )

    if existing_module.exists():
        if test_stage.stage >= len(sequence):
            return redirect('student_dashboard_root')
        test_stage.stage += 1
        test_stage.save(update_fields=['stage', 'updated_at'])
        return redirect('makeup_test_module_root', pk=makeup_test.name)

    module_name = f'module_{module[1]}'

    if section == 'english':
        questions = makeup_test.get_module_questions(section, module_name)
        if questions.exists():
            runtime = _makeup_module_runtime(test_stage, section, module, questions)
            if runtime['redirect_url']:
                return redirect(runtime['redirect_url'])
            context = {
                'questions': questions,
                'module': module,
                'test': makeup_test,
                'section': section,
                'is_makeup': True,
            }
            context.update(runtime['context'])
            return render(request, 'test/makeup_eng.html', context)

    if section == 'math':
        questions = makeup_test.get_module_questions(section, module_name)
        if questions.exists():
            runtime = _makeup_module_runtime(test_stage, section, module, questions)
            if runtime['redirect_url']:
                return redirect(runtime['redirect_url'])
            questions_data = []
            for q in questions:
                questions_data.append({
                    'id': q.id,
                    **runner_question_fields(q),
                    'number': q.number,
                    'type': str(q.written),
                    'graph': q.get_graph() if hasattr(q, 'get_graph') else '',
                })
            context = {
                'questions': questions,
                'questions_data': questions_data,
                'module': module,
                'test': makeup_test,
                'section': section,
                'is_makeup': True,
            }
            context.update(runtime['context'])
            return render(request, 'test/test_math.html', context)

    return HttpResponse('No questions available for this module')

@login_required(login_url='/login/')
def module_test(request, pk, attempt_id=None):

    user = request.user

    # получаем тест БЕЗ жесткой фильтрации по группам
    test = Test.objects.filter(name=pk).first()

    if not test:
        return HttpResponse("Test not found")

    if not _test_attempts_open(test, user):
        return _redirect_closed_test(request, test)

    if not user_has_test_access(user, test) and not _lesson_test_any_session_authorized(request, test):
        return HttpResponse("Permission Error", status=403)

    requested_mode = _normalize_test_run_mode(request.GET.get('test_mode'), 'full_test')
    homework_assignment = _homework_assignment_for_test_request(request, test)
    if request.GET.get('homework') and not homework_assignment:
        return HttpResponse('Homework assignment was not found for this test.', status=404)
    if homework_assignment and not _homework_assignment_is_open(homework_assignment):
        messages.error(request, 'This homework deadline has passed. The assignment can no longer start a new attempt.')
        return redirect('student_homework_root')

    # Resolve an explicit attempt route before touching legacy classroom state.
    # A fresh retake URL is authoritative and must not be replaced by adoption or
    # latest-row heuristics.
    explicit_route_attempt = attempt_id or request.GET.get('attempt_id')
    if not explicit_route_attempt:
        _v550_adopt_legacy_classroom_attempt(user, test)

    # The mode/integrity are frozen when the attempt is first created. Homework
    # uses teacher-selected locked settings; ordinary /tests/ stays student-controlled.
    if homework_assignment:
        requested_mode = _normalize_test_run_mode(homework_assignment.required_test_mode, 'full_test')
        test_stage, blocked_stage, created = _claim_homework_test_stage(
            user, test, homework_assignment,
        )
    else:
        # V55.4.8: an explicit retake URL or the session binding wins over all
        # ordering heuristics. This makes old completed TestStage rows harmless.
        explicit_raw = explicit_route_attempt
        session_raw = _bound_active_attempt_id(request, test)
        requested_attempt = explicit_raw or session_raw
        test_stage = _exact_regular_test_stage(user, test, requested_attempt, classroom=None) if requested_attempt else None
        blocked_stage = None
        created = False

        if test_stage and _attempt_has_scored_review(
            user, test, test_stage.attempt_id, classroom=None
        ):
            _clear_bound_active_attempt(request, test, test_stage.attempt_id)
            test_stage = None
        elif test_stage and not explicit_raw and _stage_attempt_is_complete(test_stage):
            # Generic/session resumes may use the completion heuristic.  A path-bound
            # UUID does not: its stage position below decides whether it is finished.
            _clear_bound_active_attempt(request, test, test_stage.attempt_id)
            test_stage = None

        # A path-bound attempt is authoritative. Never silently swap it for an
        # unrelated historical row; a missing path UUID is a stale/bad link.
        if explicit_raw and test_stage is None:
            try:
                explicit_uuid = uuid.UUID(str(explicit_raw))
            except (TypeError, ValueError, AttributeError):
                explicit_uuid = None
            if explicit_uuid:
                completed_review = TestReview.objects.filter(
                    user=user, test=test, attempt_id=explicit_uuid, score__isnull=False,
                    **_classroom_scope_filter(None),
                ).order_by('-created_at').first()
                if completed_review:
                    return redirect(_results_url_for_test(test, review_key=completed_review.key, attempt_id=explicit_uuid))
            return HttpResponse('This SAT attempt is no longer active.', status=409)

        if test_stage is None:
            try:
                test_stage, blocked_stage, created = _claim_regular_test_stage(
                    user,
                    test,
                    classroom=None,
                    mode=requested_mode,
                )
            except AttemptLimitReached:
                return redirect(attempt_limits.limit_url(test))

        # Coming back to an attempt abandoned without a single answer (this test's,
        # or another test's that would block starting this one): discard it and
        # start this test afresh instead of showing a result of 0.
        stale = blocked_stage if blocked_stage is not None else (None if created else test_stage)
        if stale is not None and _abandoned_unanswered_stage(stale):
            _discard_abandoned_stage(request, stale)
            fresh_url = reverse('practice_test_module_root', kwargs={'pk': test.name})
            query = request.GET.urlencode()
            return redirect(f"{fresh_url}?{query}" if query else fresh_url)

    sequence = get_test_sequence(test, mode=getattr(test_stage, 'mode', requested_mode)) if test_stage else []

    if not sequence and not blocked_stage:
        return HttpResponse("Questions are not found")

    if test_stage and homework_assignment:
        _apply_stage_integrity_config(
            test_stage,
            _homework_integrity_config(homework_assignment),
            reset_count=bool(created),
        )
        submission = _homework_submission_for_student(homework_assignment, user, create=True)
        submission.mark_in_progress(
            source=ClassroomHomeworkSubmission.SOURCE_HOMEWORK,
            attempt_id=test_stage.attempt_id,
        )
    elif created:
        _apply_stage_integrity_config(
            test_stage,
            _requested_integrity_config(request, test, None),
            reset_count=True,
        )

    if test_stage:
        _bind_active_attempt(request, test_stage)

    if blocked_stage:
        _bind_active_attempt(request, blocked_stage)
        messages.warning(
            request,
            f"Finish or resume {blocked_stage.test.name} before starting another test."
        )
        return redirect(_resumable_stage_module_url(blocked_stage))

    # определяем текущий шаг
    current_step = get_current_test_step(test_stage)

    if current_step is None:
        _clear_bound_active_attempt(request, test, test_stage.attempt_id)
        return redirect(_results_url_for_test(test, attempt_id=test_stage.attempt_id))

    break_response = _scheduled_break_response(request, test_stage)
    if break_response:
        return break_response

    section, module = current_step

    # проверяем существует ли уже завершённый модуль для текущей попытки
    existing_module = TestModule.objects.filter(
        test=test,
        section=section,
        module=module,
        user=user,
        attempt_id=test_stage.attempt_id,
        **_classroom_scope_filter(None),
    )

    if existing_module.exists():

        finished = advance_test_stage(test_stage)
        if not finished:
            _maybe_schedule_subject_break(test_stage, section)

        if finished:
            _clear_bound_active_attempt(request, test, test_stage.attempt_id)
            return redirect(_results_url_for_test(test, attempt_id=test_stage.attempt_id))

        return redirect(_resumable_stage_module_url(test_stage))

    # кастомное время для OFFLINE режима
    custom_time_seconds = None

    if user.groups.filter(name='OFFLINE').exists():

        profile, created = UserProfile.objects.get_or_create(user=user)

        if section == 'english':
            custom_time_seconds = profile.get_english_time_seconds()

        elif section == 'math':
            custom_time_seconds = profile.get_math_time_seconds()

    # ENGLISH
    if section == 'english':

        questions = English_Question.objects.filter(
            test=test,
            module=f'module_{module[1]}'
        ).order_by('number')

        if not questions.exists():

            finished = advance_test_stage(test_stage)

            if finished:
                _clear_bound_active_attempt(request, test, test_stage.attempt_id)
                return redirect(_results_url_for_test(test, attempt_id=test_stage.attempt_id))

            return redirect(_resumable_stage_module_url(test_stage))

        runtime = _regular_module_runtime(test_stage, section, module, questions, classroom=None)
        if runtime['redirect_url']:
            return redirect(runtime['redirect_url'])
        context = {
            'questions': questions,
            'module': module,
            'test': test,
            'section': section,
            'custom_time_seconds': custom_time_seconds,
        }
        context.update(runtime['context'])
        context.update(_integrity_module_context(test_stage))
        return render(request, 'test/test_eng.html', context)

    # MATH
    if section == 'math':

        questions = Math_Question.objects.filter(
            test=test,
            module=f'module_{module[1]}'
        ).order_by('number')

        if not questions.exists():

            finished = advance_test_stage(test_stage)

            if finished:
                _clear_bound_active_attempt(request, test, test_stage.attempt_id)
                return redirect(_results_url_for_test(test, attempt_id=test_stage.attempt_id))

            return redirect(_resumable_stage_module_url(test_stage))

        runtime = _regular_module_runtime(test_stage, section, module, questions, classroom=None)
        if runtime['redirect_url']:
            return redirect(runtime['redirect_url'])

        questions_data = []

        for q in questions:

            questions_data.append({

                "id": q.id,
                **runner_question_fields(q),
                "number": q.number,

                "type": str(q.written),

                "graph": q.get_graph() if hasattr(q, "get_graph") else "",
            })

        context = {
            'questions': questions,
            'questions_data': questions_data,
            'module': module,
            'test': test,
            'section': section,
            'custom_time_seconds': custom_time_seconds,
        }
        context.update(runtime['context'])
        context.update(_integrity_module_context(test_stage))
        return render(request, 'test/test_math.html', context)

    return HttpResponse("You dont have permission")

@login_required(login_url='login')
def rankings(request, pk):
    # Student names and SAT scores are not public data. V74: this was open to any
    # signed-in student; it is an admin/manager report (linked from the admin panel).
    if not (role_is_platform_admin(request.user) or role_is_manager(request.user)):
        return HttpResponseForbidden('Rankings are available to admins and managers only.')
    test_obj = get_object_or_404(Test, name=pk)
    results = (
        TestReview.objects.filter(test=test_obj, score__isnull=False)
        .select_related('user')
        .order_by('-score', 'user')[:50]
    )
    return render(request, 'test/features/rankings.html', {
        'results': results,
        'test': test_obj,
        'page_title': f'Rankings · {test_obj.name}',
        'active_page': 'tests',
    })


@allowed_users(['Admin'])
def results_by_user(request, test, username):
    test_obj = get_object_or_404(Test, name=test)
    user = get_object_or_404(User, username=username)
    classroom = None

    review_key = request.GET.get('review_key')
    attempts = list(TestReview.objects.filter(
        user=user,
        test=test_obj,
        score__isnull=False,
        **_classroom_scope_filter(classroom),
    ).order_by('-created_at'))
    selected_review = None

    if review_key:
        selected_review = next((rev for rev in attempts if rev.key == review_key), None)

    if not selected_review:
        selected_review = attempts[0] if attempts else None

    questions = {
        'english': {'m1': [], 'm2': []},
        'math': {'m1': [], 'm2': []}
    }

    correct_counts = {
        'english': {'m1': 0, 'm2': 0},
        'math': {'m1': 0, 'm2': 0}
    }

    time_spent_totals = {
        'english': {'m1': 0, 'm2': 0},
        'math': {'m1': 0, 'm2': 0}
    }

    status = {
        'english': False,
        'math': False,
        'total': False
    }

    attempt_id = _resolve_attempt_id(user, test_obj, selected_review=selected_review, classroom=classroom)
    attempt_mode = _attempt_run_mode(user, test_obj, attempt_id, classroom=classroom)
    test_mode = _score_mode_for_run_mode(test_obj, attempt_mode)
    has_english = test_mode in ['full', 'ebrw_only']
    has_math = test_mode in ['full', 'math_only']
    required_modules = _required_modules_for_test(test_obj, mode=attempt_mode)
    if not required_modules:
        return HttpResponse("Questions are not found", status=404)

    latest_modules = _load_latest_modules(user, test_obj, attempt_id=attempt_id, classroom=classroom)

    missing_modules = []
    for section, module in required_modules:
        key = f"{section}_{module}"
        if key not in latest_modules:
            missing_modules.append(key)

    status.update(_section_submission_status(required_modules, missing_modules))

    if missing_modules:
        return HttpResponse('You need to finish all required modules')

    modules_to_process = []
    for section, module in required_modules:
        key = f"{section}_{module}"
        module_obj = latest_modules.get(key)
        if module_obj:
            modules_to_process.append(module_obj)

    english_question_map, math_question_map = _build_question_maps(modules_to_process)

    for module in modules_to_process:
        answers_list = _safe_answers_list(module.answers)

        sec = module.section
        mod = module.module

        if sec not in ['english', 'math'] or mod not in ['m1', 'm2']:
            continue

        for answer in answers_list:
            try:
                time_spent = int(answer.get('time_spent', 0) or 0)
                time_spent_totals[sec][mod] += time_spent

                question_id = int(answer['questionID'])
                if sec == 'english':
                    q_obj = english_question_map.get(question_id)
                    is_correct = bool(q_obj and check_english_answer(q_obj, answer.get('answer')))
                    display_answer = answer.get('answer')
                else:
                    q_obj = math_question_map.get(question_id)
                    raw_answer = answer.get('answer')
                    is_correct = bool(q_obj and raw_answer is not None and check_written(raw_answer, q_obj.answer))
                    display_answer = raw_answer.replace('/', '-') if raw_answer else raw_answer

                if not q_obj:
                    continue

                if is_correct:
                    correct_counts[sec][mod] += 1

                questions[sec][mod].append({
                    'id': answer['questionID'],
                    'status': 'correct' if is_correct else 'incorrect',
                    'answer': display_answer,
                    'number': q_obj.number,
                    'time_spent': time_spent
                })
            except Exception:
                continue

    score = _score_from_counts(test_mode, correct_counts, _module_totals_for_run(test_obj, required_modules))

    english_total_correct = correct_counts['english']['m1'] + correct_counts['english']['m2']
    math_total_correct = correct_counts['math']['m1'] + correct_counts['math']['m2']

    english_total_time = time_spent_totals['english']['m1'] + time_spent_totals['english']['m2']
    math_total_time = time_spent_totals['math']['m1'] + time_spent_totals['math']['m2']

    total_correct = english_total_correct + math_total_correct

    stats = {
        'total': total_correct,
        'test': test_obj.name,
        'english_time': english_total_time,
        'math_time': math_total_time,
        'time_spent': english_total_time + math_total_time,
    }

    return render(request, 'test/results.html', {
        'results_base_template': 'sat/staff_workspace.html',
        'staff_workspace_mode': 'teacher',
        'staff_workspace_active': 'progress',
        'user': user,
        'status': status,
        'score': score,
        'stats': stats,
        'key': selected_review.key if selected_review else '',
        'questions': questions,
        'test_mode': test_mode,
        'has_english': has_english,
        'has_math': has_math,
        'attempts': attempts,
        'attempt_options': _build_review_attempt_options(attempts, selected_review, classroom=classroom),
        'selected_review_key': selected_review.key if selected_review else '',
        'selected_review': selected_review,
        'review_key': review_key,
        'domains': selected_review.domains if selected_review else False,
    })


def _generate_certificate_response(user, test_obj, testreview):
    attempt_mode = _attempt_run_mode(user, test_obj, testreview.attempt_id, classroom=testreview.classroom)
    test_mode = _score_mode_for_run_mode(test_obj, attempt_mode)
    required_modules = _required_modules_for_test(test_obj, mode=attempt_mode)
    if not required_modules:
        return HttpResponse("No valid questions found for certificate", status=400)

    response = testreview.check_and_update_domains()
    if response is not True or not testreview.domains:
        return HttpResponse('Domains are not entered to this practise questions')

    if testreview.certificate != '':
        try:
            if testreview.certificate.startswith('certificates/'):
                from apps.sat.storages import PrivateStorage
                storage = PrivateStorage()
                return HttpResponseRedirect(storage.url(testreview.certificate))
            return FileResponse(open(testreview.certificate, 'rb'), content_type='application/pdf')
        except Exception:
            pass

    domain_names = [
        "Information and Ideas",
        "Craft and Structure",
        "Expression of Ideas",
        "Standard English Conventions",
        "Algebra",
        "Advanced Math",
        "Problem-Solving and Data Analysis",
        "Geometry and Trigonometry",
    ]
    questions = {
        'wrongs': {name: 0 for name in domain_names},
        'total': {name: 0 for name in domain_names},
    }

    # V70: a classroom attempt stores its modules under that classroom; without
    # the scope the lookup only saw non-classroom rows and every classroom
    # student got "attempt is incomplete".
    latest_modules = _load_latest_modules(
        user, test_obj, attempt_id=testreview.attempt_id, classroom=testreview.classroom,
    )
    modules_to_process = []
    for section, module in required_modules:
        module_obj = latest_modules.get(f"{section}_{module}")
        if not module_obj:
            return HttpResponse("Certificate cannot be generated because this attempt is incomplete.", status=400)
        modules_to_process.append(module_obj)

    english_question_map, math_question_map = _build_question_maps(modules_to_process)
    correct_counts = {
        'english': {'m1': 0, 'm2': 0},
        'math': {'m1': 0, 'm2': 0},
    }

    for module_obj in modules_to_process:
        sec = module_obj.section
        mod = module_obj.module
        if sec not in ['english', 'math'] or mod not in ['m1', 'm2']:
            continue

        for answer in _safe_answers_list(module_obj.answers):
            try:
                question_id = int(answer['questionID'])
                if sec == 'english':
                    db_question = english_question_map.get(question_id)
                    is_correct = bool(db_question and check_english_answer(db_question, answer.get('answer')))
                else:
                    db_question = math_question_map.get(question_id)
                    raw_answer = answer.get('answer')
                    is_correct = bool(db_question and raw_answer is not None and check_written(raw_answer, db_question.answer))

                if not db_question or not db_question.domain:
                    continue

                domain_name = db_question.domain.name
                if domain_name not in questions['total']:
                    questions['total'][domain_name] = 0
                    questions['wrongs'][domain_name] = 0

                questions['total'][domain_name] += 1
                if is_correct:
                    correct_counts[sec][mod] += 1
                else:
                    questions['wrongs'][domain_name] += 1
            except Exception:
                continue

    score = _score_from_counts(test_mode, correct_counts, _module_totals_for_run(test_obj, required_modules))

    counts = [7, 7, 7, 7, 7, 7, 7, 7]
    wrongs = [questions['wrongs'].get(name, 0) for name in domain_names]
    totals = [questions['total'].get(name, 0) for name in domain_names]

    for i in range(4):
        factor = wrongs[i] // 2
        if factor >= 7:
            counts[i] = 0
            continue
        counts[i] -= factor

    for i in range(4, 8):
        counts[i] = custom_round((totals[i] - wrongs[i]) / totals[i] * 7) if totals[i] > 0 else 0

    english_section = score['sections'].get('english') or {'score': 0, 'range': {'lower': 0, 'upper': 0}}
    math_section = score['sections'].get('math') or {'score': 0, 'range': {'lower': 0, 'upper': 0}}
    range_total = score.get('range_total') or {'lower': score['total'], 'upper': score['total']}

    taken_on = timezone.localtime(testreview.created_at)
    details = {
        "t-sc": str(score['total']),
        "t-rs": f"{range_total['lower']}-{range_total['upper']}",
        "full_name": user.get_full_name().strip() or user.username,
        "test_name": test_obj.name,
        "test_date": f"{taken_on:%B} {taken_on.day}, {taken_on.year}",
        "r-sc": str(english_section['score']),
        "r-rs": f"{english_section['range']['lower']}-{english_section['range']['upper']}",
        "m-sc": str(math_section['score']),
        "m-rs": f"{math_section['range']['lower']}-{math_section['range']['upper']}",
    }

    output = create_certificate(details, testreview.key, BASE_DIR, counts)
    testreview.certificate = output
    testreview.save(update_fields=['certificate'])

    from apps.sat.storages import PrivateStorage
    storage = PrivateStorage()
    return HttpResponseRedirect(storage.url(testreview.certificate))


@login_required(login_url='login')
def certificate(request, test, key=None):
    test_obj = get_object_or_404(Test, pk=test)
    review_key = key or request.GET.get('review_key')
    if not review_key:
        return HttpResponse("Certificate must be requested with a review key.", status=400)

    testreview = TestReview.objects.filter(
        user=request.user,
        test=test_obj,
        key=review_key,
        score__isnull=False,
    ).first()

    if not testreview:
        return HttpResponse("Invalid TEST review contact tech@sat800makon.uz", status=404)

    return _generate_certificate_response(request.user, test_obj, testreview)


@allowed_users(['Admin'])
def certificate_by_user(request, test, username, key=None):
    test_obj = get_object_or_404(Test, pk=test)
    user = get_object_or_404(User, username=username)
    review_key = key or request.GET.get('review_key')
    if not review_key:
        return HttpResponse("Certificate must be requested with a review key.", status=400)

    testreview = TestReview.objects.filter(
        user=user,
        test=test_obj,
        key=review_key,
        score__isnull=False,
    ).first()

    if not testreview:
        return HttpResponse("Invalid TEST review contact tech@sat800makon.uz", status=404)

    return _generate_certificate_response(user, test_obj, testreview)


# Removed shadowed legacy definition: enter_secret_code (clean v5604)


@login_required(login_url='login')
@require_POST
def restart_section(request, pk, section):
    """Section retake with the same overview -> explicit start flow."""
    close_old_connections()
    user = request.user
    test = Test.objects.filter(name=pk).first()

    if not test:
        return HttpResponse(f"Test '{pk}' not found")

    section = str(section or '').strip().lower()
    if section not in {'english', 'math'}:
        return HttpResponse("Unknown section.", status=400)
    limit_reached = False

    classroom = _get_classroom_context_from_id(user, request.POST.get('classroom_id'), test_obj=test)
    if not _test_attempts_open(test, user):
        return _redirect_closed_test(request, test, classroom=classroom)

    if classroom is None and not user_has_test_access(user, test):
        return HttpResponse(f"Test '{pk}' is not assigned to your account.", status=403)

    if request.POST.get('confirm_start') != '1':
        return redirect(_retake_overview_url(test, classroom=classroom, section=section))

    blocked_stage = None
    stage = None
    response = False
    with transaction.atomic():
        User.objects.select_for_update().filter(pk=user.pk).first()

        active_same = _get_resumable_stage(user, test, classroom=classroom)
        if active_same:
            blocked_stage = active_same
        else:
            active_other = _find_other_resumable_regular_stage(
                user,
                test_obj=test,
                classroom=classroom,
            )
            if active_other:
                blocked_stage = active_other
            elif not attempt_limits.can_start(user, test):
                limit_reached = True
            else:
                previous_stage = _latest_regular_test_stage(user, test, classroom=classroom)
                previous_retake_count = int(getattr(previous_stage, 'retake_count', 0) or 0)
                stage = TestStage.objects.create(
                    user=user,
                    test=test,
                    classroom=classroom,
                    test_type='regular',
                    stage=1,
                    mode='full_test',
                    retake_count=previous_retake_count,
                    attempt_started_at=timezone.now(),
                )
                response = stage.resolve_section(section)
                if response:
                    attempt_limits.record(user, test, stage.attempt_id, SatAttemptUse.SOURCE_SECTION)
                    _apply_stage_integrity_config(
                        stage,
                        _requested_integrity_config(request, test, classroom),
                        reset_count=True,
                    )
                else:
                    stage.delete()
                    stage = None

    if blocked_stage:
        messages.warning(
            request,
            f"Finish or resume {blocked_stage.test.name} before starting another test attempt."
        )
        return redirect(_resumable_stage_module_url(blocked_stage))

    if limit_reached:
        return redirect(attempt_limits.limit_url(test))

    if response:
        _bind_active_attempt(request, stage)
        return redirect(_attempt_module_url(test, stage.attempt_id))

    user_group = 'OFFLINE' if user.groups.filter(name='OFFLINE').exists() else 'Standard'
    return render(request, 'sat/retake_limit_exceeded.html', {
        'test_name': pk,
        'section': section,
        'retakes_used': stage.retake_count if stage else 0,
        'max_retakes': stage.get_max_retakes() if stage else None,
        'user_group': user_group,
        'classroom': classroom,
    })



def _personal_vocabulary_dashboard_stats(user):
    """Small, honest activity summary for the deck-first vocabulary home.

    V50.1 deliberately avoids a global XP/rank formula here; competitive XP
    belongs to V50.2. These counters come only from saved vocabulary reviews.
    """
    qs = VocabularyDeckWordProgress.objects.filter(user=user, word__deck__owner=user)
    today = timezone.localdate()
    mastered_today = qs.filter(mastered_at__date=today).count()
    reviewed_today = qs.filter(last_reviewed_at__date=today).count()
    mastered_total = qs.filter(status=VocabularyDeckWordProgress.STATUS_MASTERED).count()
    learning_total = qs.filter(status=VocabularyDeckWordProgress.STATUS_LEARNING).count()

    active_dates = set(
        qs.filter(last_reviewed_at__date__gte=today - timedelta(days=6))
        .values_list('last_reviewed_at__date', flat=True)
    )
    labels = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun']
    week = []
    for offset in range(6, -1, -1):
        day = today - timedelta(days=offset)
        week.append({
            'label': labels[day.weekday()],
            'active': day in active_dates,
            'today': day == today,
        })

    streak = 0
    cursor = today
    # If the user has not reviewed today, show the streak ending yesterday.
    if cursor not in active_dates:
        cursor -= timedelta(days=1)
    historical_dates = set(
        qs.filter(last_reviewed_at__date__gte=cursor - timedelta(days=60))
        .values_list('last_reviewed_at__date', flat=True)
    )
    while cursor in historical_dates:
        streak += 1
        cursor -= timedelta(days=1)

    reviewed_week = qs.filter(last_reviewed_at__date__gte=today - timedelta(days=6)).count()

    # Vocabulary points are intentionally stable: progress state, not repeat-click volume.
    # This keeps the leaderboard meaningful without introducing V50.2 XP persistence yet.
    current_points = (mastered_total * 20) + (learning_total * 5)
    competition_rows = list(
        VocabularyDeckWordProgress.objects
        .values('user_id', 'user__username', 'user__first_name', 'user__last_name')
        .annotate(
            mastered_count=Count('id', filter=Q(status=VocabularyDeckWordProgress.STATUS_MASTERED)),
            learning_count=Count('id', filter=Q(status=VocabularyDeckWordProgress.STATUS_LEARNING)),
        )
    )
    for row in competition_rows:
        row['points'] = (row['mastered_count'] * 20) + (row['learning_count'] * 5)
        full_name = f"{row.get('user__first_name', '')} {row.get('user__last_name', '')}".strip()
        row['display_name'] = 'You' if row['user_id'] == user.id else (full_name or row.get('user__username') or f"Learner {row['user_id']}")
    competition_rows = [row for row in competition_rows if row['points'] > 0]
    competition_rows.sort(key=lambda row: (-row['points'], row['user_id']))
    rank_total = len(competition_rows)
    rank = next(
        (index for index, row in enumerate(competition_rows, start=1) if row['user_id'] == user.id),
        None,
    )
    leaderboard = competition_rows[:3]

    badge_thresholds = (3, 7, 14, 30, 60, 100)
    next_badge = next((value for value in badge_thresholds if value > streak), None)

    return {
        'reviewed_today': reviewed_today,
        'reviewed_week': reviewed_week,
        'mastered_today': mastered_today,
        'mastered_total': mastered_total,
        'learning_total': learning_total,
        'daily_goal': 5,
        'daily_goal_done': min(5, mastered_today),
        'daily_goal_remaining': max(0, 5 - mastered_today),
        'daily_goal_percent': min(100, mastered_today * 20),
        'daily_goal_points': 100,
        'week': week,
        'streak': streak,
        'next_streak_badge': next_badge,
        'streak_to_next_badge': max(0, next_badge - streak) if next_badge else 0,
        'points': current_points,
        'rank': rank,
        'rank_total': rank_total,
        'rank_percent': max(1, round((rank / rank_total) * 100)) if rank and rank_total else None,
        'leaderboard': leaderboard,
    }


@login_required(login_url='/login/')
def vocabulary(request):
    # V50.2.4: Vocabulary is account-owned, not a classroom sub-app.
    # Students use one standalone history and teachers read the resulting
    # progress from classroom progress tools without duplicating review state.
    denied = _personal_vocabulary_access_response(request)
    if denied:
        return denied

    units = list(
        VocabularyUnit.objects.filter(is_active=True)
        .prefetch_related('words')
        .order_by('order', 'id')
    )
    summary = get_vocabulary_summary(request.user)
    unit_rows = build_unit_progress_rows(request.user, units=units)
    recent_attempts = VocabularyQuizAttempt.objects.filter(
        user=request.user,
        classroom__isnull=True,
    )[:5]

    personal_decks = list(
        VocabularyDeck.objects.filter(owner=request.user)
        .select_related('source_unit')
        .annotate(word_count=Count('words'))
    )
    personal_decks = _sort_vocabulary_decks(personal_decks)
    _decorate_vocabulary_decks(request.user, personal_decks)
    cloned_unit_ids = set(
        VocabularyDeck.objects.filter(owner=request.user, source_unit__isnull=False)
        .values_list('source_unit_id', flat=True)
    )
    featured_units = list(
        VocabularyUnit.objects.filter(is_active=True, words__is_active=True)
        .exclude(id__in=cloned_unit_ids)
        .annotate(active_word_count=Count('words', filter=Q(words__is_active=True)))
        .distinct()
        .order_by('order', 'id')[:3]
    )
    context = {
        'units': units,
        'summary': summary,
        'unit_rows': unit_rows,
        'recent_attempts': recent_attempts,
        'personal_decks': personal_decks,
        'focus_deck': personal_decks[0] if personal_decks else None,
        'deck_due_total': sum(deck.due_count for deck in personal_decks),
        'featured_units': featured_units,
        'vocab_activity': _personal_vocabulary_dashboard_stats(request.user),
        'unit_words_due': _due_unit_words_count(request.user),
    }
    context.update(student_workspace_context(request.user, active='vocabulary'))
    return render(request, 'sat/vocabulary.html', context)


def _due_unit_words_count(user):
    from .vocabulary_progress import due_words

    return due_words(user).count()



def _id_or_none(value):
    """V73: a posted id as int, or None for junk ("abc", "", None) so lookups 404 instead of 500."""
    text = str(value if value is not None else '').strip()
    return int(text) if text.isdigit() else None


def _json_payload_or_post(request):
    """V73: JSON object body, else form data. A JSON list/string body is not a payload."""
    try:
        payload = json.loads(request.body.decode('utf-8') or '{}')
    except (UnicodeDecodeError, json.JSONDecodeError):
        return request.POST
    return payload if isinstance(payload, dict) else None


def _personal_vocabulary_access_response(request):
    """Vocabulary is account-owned and no longer depends on classroom section access.

    Keep the helper so older call sites remain stable while V50.2.4 removes the
    last classroom gate from the standalone Vocabulary workspace.
    """
    return None


def _decorate_vocabulary_decks(user, decks):
    """Attach lightweight progress counters used by the V50 vocabulary UI."""
    deck_ids = [deck.id for deck in decks]
    if not deck_ids:
        return decks

    progress_rows = VocabularyDeckWordProgress.objects.filter(
        user=user,
        word__deck_id__in=deck_ids,
    ).values('word__deck_id', 'status').annotate(total=Count('id'))
    by_deck = defaultdict(lambda: defaultdict(int))
    for row in progress_rows:
        by_deck[row['word__deck_id']][row['status']] = row['total']

    for deck in decks:
        counts = by_deck[deck.id]
        word_count = int(getattr(deck, 'word_count', 0) or deck.words.count())
        mastered = counts[VocabularyDeckWordProgress.STATUS_MASTERED]
        learning = counts[VocabularyDeckWordProgress.STATUS_LEARNING]
        new_count = max(0, word_count - mastered - learning)
        deck.mastered_count = mastered
        deck.learning_count = learning
        deck.new_count = new_count
        deck.mastery_percent = round((mastered / word_count) * 100) if word_count else 0
        # V50.1 uses a simple daily queue: learning first, then a bounded number of new cards.
        deck.due_count = min(
            int(deck.max_reviews_per_day or 200),
            learning + min(new_count, int(deck.new_cards_per_day or 20)),
        )
    return decks


def _vocabulary_deck_context(user, *, active='vocabulary'):
    decks = list(
        VocabularyDeck.objects.filter(owner=user)
        .select_related('source_unit')
        .annotate(word_count=Count('words'))
    )
    decks = _sort_vocabulary_decks(decks)
    _decorate_vocabulary_decks(user, decks)
    context = {
        'decks': decks,
        'deck_count': len(decks),
        'deck_due_total': sum(deck.due_count for deck in decks),
    }
    context.update(student_workspace_context(user, active=active))
    return context


@login_required(login_url='/login/')
def vocabulary_decks(request):
    denied = _personal_vocabulary_access_response(request)
    if denied:
        return denied
    context = _vocabulary_deck_context(request.user)
    context['official_units'] = list(
        VocabularyUnit.objects.filter(is_active=True)
        .annotate(active_word_count=Count('words', filter=Q(words__is_active=True)))
        .order_by('order', 'id')[:4]
    )
    context['cloned_unit_ids'] = set(
        VocabularyDeck.objects.filter(owner=request.user, source_unit__isnull=False)
        .values_list('source_unit_id', flat=True)
    )
    return render(request, 'sat/vocabulary_decks.html', context)


@login_required(login_url='/login/')
@require_POST
def vocabulary_deck_create(request):
    denied = _personal_vocabulary_access_response(request)
    if denied:
        return denied

    title = (request.POST.get('title') or '').strip()[:180]
    description = (request.POST.get('description') or '').strip()[:500]
    if not title:
        messages.error(request, 'Give the deck a name.')
        return redirect('vocabulary_decks_root')

    def bounded_int(name, default, minimum, maximum):
        try:
            value = int(request.POST.get(name) or default)
        except (TypeError, ValueError):
            value = default
        return max(minimum, min(maximum, value))

    deck = VocabularyDeck.objects.create(
        owner=request.user,
        title=title,
        description=description,
        new_cards_per_day=bounded_int('new_cards_per_day', 20, 1, 200),
        max_reviews_per_day=bounded_int('max_reviews_per_day', 200, 1, 1000),
    )
    messages.success(request, 'Deck created. Add your first words.')
    return redirect('vocabulary_deck_detail_root', deck_id=deck.id)


@login_required(login_url='/login/')
def vocabulary_deck_detail(request, deck_id):
    denied = _personal_vocabulary_access_response(request)
    if denied:
        return denied
    deck = get_object_or_404(VocabularyDeck, id=deck_id, owner=request.user)

    if request.method == 'POST':
        action = (request.POST.get('action') or 'add_word').strip()
        if action == 'add_word':
            word = (request.POST.get('word') or '').strip()[:255]
            meaning = (request.POST.get('meaning') or '').strip()
            example = (request.POST.get('example') or '').strip()
            if not word or not meaning:
                messages.error(request, 'Word and meaning are required.')
            elif deck.words.filter(word__iexact=word).exists():
                messages.error(request, 'That word is already in this deck.')
            else:
                VocabularyDeckWord.objects.create(
                    deck=deck,
                    word=word,
                    meaning=meaning,
                    example=example,
                    order=(deck.words.aggregate(value=Max('order')).get('value') or 0) + 1,
                )
                deck.save(update_fields=['updated_at'])
                messages.success(request, f'Added “{word}”.')
        elif action == 'delete_word':
            word_obj = get_object_or_404(VocabularyDeckWord, id=_id_or_none(request.POST.get('word_id')), deck=deck)
            label = word_obj.word
            word_obj.delete()
            deck.save(update_fields=['updated_at'])
            messages.success(request, f'Removed “{label}”.')
        elif action == 'delete_deck':
            title = deck.title
            deck.delete()
            messages.success(request, f'Deleted “{title}”.')
            return redirect('vocabulary_decks_root')
        return redirect('vocabulary_deck_detail_root', deck_id=deck.id)

    words = list(deck.words.all())
    progress = {
        row.word_id: row
        for row in VocabularyDeckWordProgress.objects.filter(user=request.user, word__deck=deck)
    }
    mastered = sum(1 for row in progress.values() if row.status == VocabularyDeckWordProgress.STATUS_MASTERED)
    learning = sum(1 for row in progress.values() if row.status == VocabularyDeckWordProgress.STATUS_LEARNING)
    new_count = max(0, len(words) - mastered - learning)
    due_count = min(
        int(deck.max_reviews_per_day or 200),
        learning + min(new_count, int(deck.new_cards_per_day or 20)),
    )
    context = {
        'deck': deck,
        'deck_words': words,
        'word_count': len(words),
        'mastered_count': mastered,
        'learning_count': learning,
        'new_count': new_count,
        'due_count': due_count,
        'mastery_percent': round((mastered / len(words)) * 100) if words else 0,
    }
    context.update(student_workspace_context(request.user, active='vocabulary'))
    return render(request, 'sat/vocabulary_deck_detail.html', context)


@login_required(login_url='/login/')
def vocabulary_deck_library(request):
    denied = _personal_vocabulary_access_response(request)
    if denied:
        return denied
    units = list(
        VocabularyUnit.objects.filter(is_active=True)
        .annotate(active_word_count=Count('words', filter=Q(words__is_active=True)))
        .order_by('order', 'id')
    )
    cloned_unit_ids = set(
        VocabularyDeck.objects.filter(owner=request.user, source_unit__isnull=False)
        .values_list('source_unit_id', flat=True)
    )
    context = {
        'library_units': units,
        'cloned_unit_ids': cloned_unit_ids,
    }
    context.update(student_workspace_context(request.user, active='vocabulary'))
    return render(request, 'sat/vocabulary_deck_library.html', context)


@login_required(login_url='/login/')
@require_POST
def vocabulary_deck_clone_unit(request, unit_id):
    denied = _personal_vocabulary_access_response(request)
    if denied:
        return denied
    unit = get_object_or_404(VocabularyUnit, id=unit_id, is_active=True)
    wants_json = (
        request.headers.get('X-Requested-With') == 'XMLHttpRequest'
        or 'application/json' in (request.headers.get('Accept') or '')
    )

    existing = VocabularyDeck.objects.filter(owner=request.user, source_unit=unit).first()
    if existing:
        payload = {
            'ok': True,
            'added': False,
            'already_added': True,
            'deck_id': existing.id,
            'deck_title': existing.title,
            'open_url': reverse('vocabulary_deck_detail_root', args=[existing.id]),
            'study_url': reverse('vocabulary_deck_study_root', args=[existing.id]) if existing.words.exists() else '',
        }
        if wants_json:
            return JsonResponse(payload)
        messages.info(request, f'“{existing.title}” is already in My decks.')
        return redirect('vocabulary_deck_library_root')

    active_words = list(unit.words.filter(is_active=True).order_by('id'))
    if not active_words:
        if wants_json:
            return JsonResponse({'ok': False, 'error': 'This library deck has no active words yet.'}, status=400)
        messages.error(request, 'This library deck has no active words yet.')
        return redirect('vocabulary_deck_library_root')

    with transaction.atomic():
        deck = VocabularyDeck.objects.create(
            owner=request.user,
            title=unit.title[:180],
            description=(unit.description or 'Added from the MakonBook vocabulary library.')[:500],
            source_unit=unit,
        )
        VocabularyDeckWord.objects.bulk_create([
            VocabularyDeckWord(
                deck=deck,
                word=item.word,
                meaning=item.meaning,
                example=item.example or '',
                part_of_speech=item.part_of_speech or '',
                image_url=item.image_url or '',
                order=index,
            )
            for index, item in enumerate(active_words, start=1)
        ])

    payload = {
        'ok': True,
        'added': True,
        'already_added': False,
        'deck_id': deck.id,
        'deck_title': deck.title,
        'word_count': len(active_words),
        'open_url': reverse('vocabulary_deck_detail_root', args=[deck.id]),
        'study_url': reverse('vocabulary_deck_study_root', args=[deck.id]),
    }
    if wants_json:
        return JsonResponse(payload, status=201)
    messages.success(request, f'Added “{deck.title}” to My decks.')
    return redirect('vocabulary_deck_library_root')


@login_required(login_url='/login/')
@ensure_csrf_cookie
def vocabulary_deck_study(request, deck_id):
    denied = _personal_vocabulary_access_response(request)
    if denied:
        return denied
    deck = get_object_or_404(VocabularyDeck, id=deck_id, owner=request.user)
    words = list(deck.words.all())
    progress = {
        row.word_id: row
        for row in VocabularyDeckWordProgress.objects.filter(user=request.user, word__deck=deck)
    }

    def status_for(item):
        row = progress.get(item.id)
        return row.status if row else VocabularyDeckWordProgress.STATUS_NEW

    def times_seen_for(item):
        row = progress.get(item.id)
        return int(row.times_seen) if row else 0

    max_cards = max(1, min(int(deck.max_reviews_per_day or 200), 300))
    requested_limit = request.GET.get('limit')
    if requested_limit and str(requested_limit).isdigit():
        max_cards = max(1, min(max_cards, int(requested_limit), 100))
    new_limit = max(1, min(int(deck.new_cards_per_day or 20), max_cards))

    learning_words = [item for item in words if status_for(item) == VocabularyDeckWordProgress.STATUS_LEARNING]
    new_words = [item for item in words if status_for(item) == VocabularyDeckWordProgress.STATUS_NEW]
    review_cutoff = timezone.now() - timedelta(days=7)
    mastered_due = [
        item for item in words
        if status_for(item) == VocabularyDeckWordProgress.STATUS_MASTERED
        and progress.get(item.id)
        and progress[item.id].last_reviewed_at
        and progress[item.id].last_reviewed_at <= review_cutoff
    ]
    mastered_due.sort(key=lambda item: progress[item.id].last_reviewed_at)

    if request.GET.get('all') == '1':
        session_words = (learning_words + new_words + mastered_due + [
            item for item in words if item not in learning_words and item not in new_words and item not in mastered_due
        ])[:max_cards]
        session_mode = 'all'
    else:
        session_words = learning_words[:max_cards]
        remaining = max_cards - len(session_words)
        if remaining > 0:
            take_new = new_words[:min(new_limit, remaining)]
            session_words.extend(take_new)
            remaining -= len(take_new)
        if remaining > 0:
            session_words.extend(mastered_due[:remaining])
        session_mode = 'due'

    cards = [
        {
            'word': item,
            'status': status_for(item),
            'times_seen': times_seen_for(item),
        }
        for item in session_words
    ]
    context = {
        'deck': deck,
        'cards': cards,
        'session_mode': session_mode,
        'session_learning_count': sum(1 for item in session_words if status_for(item) == VocabularyDeckWordProgress.STATUS_LEARNING),
        'session_new_count': sum(1 for item in session_words if status_for(item) == VocabularyDeckWordProgress.STATUS_NEW),
        'session_review_count': sum(1 for item in session_words if status_for(item) == VocabularyDeckWordProgress.STATUS_MASTERED),
        'total_word_count': len(words),
        'mark_url': reverse('vocabulary_deck_mark_root', args=[deck.id]),
    }
    context.update(student_workspace_context(request.user, active='vocabulary'))
    return render(request, 'sat/vocabulary_deck_study.html', context)



@login_required(login_url='/login/')
@ensure_csrf_cookie
def vocabulary_deck_arena(request, deck_id, mode):
    denied = _personal_vocabulary_access_response(request)
    if denied:
        return denied
    allowed_modes = {
        'animated-immersion': {
            'title': 'Animated Immersion',
            'subtitle': 'Meaning, example, then recall.',
            'icon': 'bi-stars',
        },
        'word-bounce': {
            'title': 'Word Bounce',
            'subtitle': 'Rebuild the word from memory.',
            'icon': 'bi-controller',
        },
        'meaning-match': {
            'title': 'Meaning Match',
            'subtitle': 'Choose the precise definition for each word.',
            'icon': 'bi-bullseye',
        },
    }
    if mode == 'visual-match':
        return redirect('vocabulary_deck_arena_root', deck_id=deck_id, mode='meaning-match')

    config = allowed_modes.get(mode)
    if config is None:
        raise Http404('Unknown vocabulary practice mode.')

    deck = get_object_or_404(VocabularyDeck, id=deck_id, owner=request.user)
    words = list(deck.words.all())
    if mode == 'meaning-match' and len(words) < 2:
        messages.info(request, 'Meaning Match needs at least two words in the deck.')
        return redirect('vocabulary_deck_detail_root', deck_id=deck.id)

    # Keep arena sessions short by default; teacher homework may request a
    # specific number without creating a separate vocabulary route.
    random.shuffle(words)
    arena_limit = 10
    requested_limit = request.GET.get('limit')
    if requested_limit and str(requested_limit).isdigit():
        arena_limit = max(1, min(int(requested_limit), 50))
    session_words = words[:min(arena_limit, len(words))]
    arena_words = [
        {
            'id': item.id,
            'word': item.word,
            'meaning': item.meaning,
            'example': item.example or '',
            'part_of_speech': item.part_of_speech or '',
            'image': item.image_url or '',
        }
        for item in session_words
    ]
    context = {
        'deck': deck,
        'arena_mode': mode,
        'arena_config': config,
        'arena_words': arena_words,
        'mark_url': reverse('vocabulary_deck_mark_root', args=[deck.id]),
    }
    return render(request, 'sat/vocabulary_arena.html', context)


@login_required(login_url='/login/')
@require_POST
def vocabulary_deck_mark(request, deck_id):
    denied = _personal_vocabulary_access_response(request)
    if denied:
        return JsonResponse({'ok': False, 'error': 'Vocabulary access denied.'}, status=403)
    deck = get_object_or_404(VocabularyDeck, id=deck_id, owner=request.user)
    payload = _json_payload_or_post(request)
    if payload is None:
        return JsonResponse({'ok': False, 'error': 'Send a JSON object.'}, status=400)

    outcome = str(payload.get('outcome') or '').strip().lower()
    if outcome not in {'again', 'learning', 'known'}:
        return JsonResponse({'ok': False, 'error': 'Invalid review outcome.'}, status=400)

    raw_expected = payload.get('expected_times_seen')
    expected_times_seen = None
    if raw_expected not in (None, ''):
        try:
            expected_times_seen = max(0, int(raw_expected))
        except (TypeError, ValueError):
            return JsonResponse({'ok': False, 'error': 'Invalid expected_times_seen.'}, status=400)

    word = get_object_or_404(VocabularyDeckWord, id=_id_or_none(payload.get('word_id')), deck=deck)
    ensure_gamification_profile(request.user)

    duplicate = False
    with transaction.atomic():
        # Serialize reviews per deck word. This makes network retries safe even
        # when two requests reach the server almost at the same time.
        word = VocabularyDeckWord.objects.select_for_update().get(pk=word.pk, deck=deck)
        progress, _ = VocabularyDeckWordProgress.objects.get_or_create(user=request.user, word=word)

        if expected_times_seen is not None and progress.times_seen > expected_times_seen:
            duplicate = True
        elif expected_times_seen is not None and progress.times_seen < expected_times_seen:
            return JsonResponse({
                'ok': False,
                'error': 'Progress is newer on this device than on the server. Reload the deck.',
                'status': progress.status,
                'times_seen': progress.times_seen,
            }, status=409)
        else:
            previous_status = progress.status
            progress.times_seen += 1
            progress.last_reviewed_at = timezone.now()
            if outcome == 'known':
                progress.correct_count += 1
                progress.consecutive_correct += 1
                if progress.consecutive_correct >= 2:
                    progress.status = VocabularyDeckWordProgress.STATUS_MASTERED
                    progress.mastered_at = progress.mastered_at or timezone.now()
                else:
                    progress.status = VocabularyDeckWordProgress.STATUS_LEARNING
            elif outcome == 'learning':
                progress.correct_count += 1
                progress.consecutive_correct = max(progress.consecutive_correct, 1)
                progress.status = VocabularyDeckWordProgress.STATUS_LEARNING
                progress.mastered_at = None
            else:
                progress.incorrect_count += 1
                progress.consecutive_correct = 0
                progress.status = VocabularyDeckWordProgress.STATUS_LEARNING
                progress.mastered_at = None
            progress.save()
            record_vocabulary_review(
                request.user,
                object_key=f"deckword:{word.id}",
                previous_status=previous_status,
                new_status=progress.status,
                outcome=outcome,
            )

    gamification_xp = ensure_gamification_profile(request.user).xp_total
    return JsonResponse({
        'ok': True,
        'duplicate': duplicate,
        'word_id': word.id,
        'status': progress.status,
        'times_seen': progress.times_seen,
        'correct_count': progress.correct_count,
        'incorrect_count': progress.incorrect_count,
        'gamification_xp': gamification_xp,
    })



def _get_vocabulary_flashcards_context(request, classroom=None):
    """Build a tracked, one-card-at-a-time vocabulary study deck."""
    units = list(
        VocabularyUnit.objects.filter(is_active=True)
        .prefetch_related('words')
        .order_by('order', 'id')
    )

    selected_unit = None
    selected_unit_id = request.GET.get('unit')
    if selected_unit_id and selected_unit_id.isdigit():
        selected_unit = next((unit for unit in units if unit.id == int(selected_unit_id)), None)
    if selected_unit is None:
        selected_unit = next(
            (unit for unit in units if any(word.is_active for word in unit.words.all())),
            None,
        )

    tracking_classroom = _resolve_vocabulary_tracking_classroom(request, classroom)
    progress_rows = build_unit_progress_rows(
        request.user,
        classroom=tracking_classroom,
        units=units,
        include_words=True,
    )
    progress_by_unit = {row['unit'].id: row for row in progress_rows}
    selected_row = progress_by_unit.get(selected_unit.id) if selected_unit else None
    flashcard_words = selected_row['words'] if selected_row else []
    review_mode = request.GET.get('review') == '1'
    if review_mode:
        # V123: words from every unit whose review day has come.
        from types import SimpleNamespace

        from .vocabulary_progress import due_words

        flashcard_words = [{
            'word': progress.word, 'status': progress.status, 'times_seen': progress.times_seen,
            'accuracy_percent': progress.accuracy_percent, 'correct_count': progress.correct_count,
            'incorrect_count': progress.incorrect_count,
        } for progress in due_words(request.user, tracking_classroom)[:50]]
        selected_unit = SimpleNamespace(id=0, title='Review for today')
        selected_row = {
            'word_count': len(flashcard_words), 'learning_words': len(flashcard_words), 'mastered_words': 0,
            'words': flashcard_words,
        }

    if classroom:
        mark_url = reverse('classroom_vocabulary_flashcard_mark', args=[classroom.id])
    else:
        mark_url = reverse('vocabulary_flashcard_mark_root')

    context = {
        'units': units,
        'unit_rows': progress_rows,
        'selected_unit': selected_unit,
        'selected_unit_progress': selected_row,
        'flashcard_words': flashcard_words,
        'review_mode': review_mode,
        'summary': get_vocabulary_summary(request.user, classroom=tracking_classroom),
        'mark_url': mark_url,
        'classroom': classroom,
    }
    context.update(student_workspace_context(request.user, active='vocabulary'))
    return context


def _resolve_vocabulary_tracking_classroom(request, classroom):
    if not classroom:
        return None
    membership = ClassroomMembership.objects.filter(
        classroom=classroom,
        user=request.user,
        role='student',
        status='approved',
    ).first()
    return classroom if membership else None


def _mark_vocabulary_flashcard(request, classroom=None):
    if request.method != 'POST':
        return JsonResponse({'ok': False, 'error': 'POST required.'}, status=405)

    payload = _json_payload_or_post(request)
    if payload is None:
        return JsonResponse({'ok': False, 'error': 'Send a JSON object.'}, status=400)

    word_id = _id_or_none(payload.get('word_id'))
    outcome = str(payload.get('outcome') or '').strip().lower()
    if outcome not in {'again', 'learning', 'known'}:
        return JsonResponse({'ok': False, 'error': 'Invalid review outcome.'}, status=400)

    expected_times_seen = payload.get('expected_times_seen')
    if expected_times_seen not in (None, ''):
        try:
            expected_times_seen = max(int(expected_times_seen), 0)
        except (TypeError, ValueError):
            return JsonResponse({'ok': False, 'error': 'Invalid expected_times_seen.'}, status=400)
    else:
        expected_times_seen = None

    word = get_object_or_404(
        VocabularyWord.objects.select_related('unit'),
        id=word_id,
        is_active=True,
        unit__is_active=True,
    )
    tracking_classroom = _resolve_vocabulary_tracking_classroom(request, classroom)
    ensure_gamification_profile(request.user)

    progress = record_word_review(
        user=request.user,
        word=word,
        classroom=tracking_classroom,
        outcome=outcome,
        expected_times_seen=expected_times_seen,
    )
    duplicate_review = bool(getattr(progress, '_duplicate_review', False))
    sync_conflict = bool(getattr(progress, '_sync_conflict', False))
    if sync_conflict:
        return JsonResponse({
            'ok': False,
            'error': 'Progress is newer on this device than on the server. Reload the deck.',
            'status': progress.status,
            'times_seen': progress.times_seen,
        }, status=409)

    if tracking_classroom and not duplicate_review:
        sync_vocabulary_review_progress(tracking_classroom, request.user, progress)

    if not duplicate_review:
        record_vocabulary_review(
            request.user,
            object_key=f"unitword:{word.id}",
            previous_status=getattr(progress, '_previous_status', VocabularyWordProgress.STATUS_NEW),
            new_status=progress.status,
            outcome=outcome,
        )

    return JsonResponse({
        'ok': True,
        'tracked': True,
        'duplicate': duplicate_review,
        'word_id': word.id,
        'status': progress.status,
        'times_seen': progress.times_seen,
        'correct_count': progress.correct_count,
        'incorrect_count': progress.incorrect_count,
        'accuracy_percent': progress.accuracy_percent,
    })





@login_required(login_url='/login/')
@require_POST
def vocabulary_flashcard_mark(request):
    return _mark_vocabulary_flashcard(request)


@login_required(login_url='/login/')
@require_POST
def classroom_vocabulary_flashcard_mark(request, classroom_id):
    classroom, role, membership, redirect_response = resolve_classroom_and_role(request, classroom_id)
    if redirect_response:
        return JsonResponse({'ok': False, 'error': 'Classroom access denied.'}, status=403)
    if role == 'student':
        access_map = get_membership_section_access_map(membership)
        if not access_map.get('vocabulary'):
            return JsonResponse({'ok': False, 'error': 'Vocabulary access is disabled.'}, status=403)
        # Old classroom flashcard tabs now write into the standalone scope.
        # This prevents the same student from building two independent mastery
        # histories for the same word after the V50.2.4 migration.
        return _mark_vocabulary_flashcard(request, classroom=None)
    return _mark_vocabulary_flashcard(request, classroom=classroom)




ADMISSIONS_SECTIONS = {
    "university_guide": {
        "title": "University Guide",
        "description": "Basic guidance for choosing universities and programs.",
        "items": [
            {
                "title": "How to Compare Universities",
                "content": [
                    "Check tuition and total cost, not just headline tuition.",
                    "Look at major strength, not just university ranking.",
                    "Check scholarship availability for international students.",
                    "Compare location, campus size, and internship access.",
                    "Look at graduation outcomes and career support.",
                ]
            },
            {
                "title": "What to Research",
                "content": [
                    "Application deadlines",
                    "Required English test scores",
                    "SAT/optional policy",
                    "Financial aid for internationals",
                    "Major-specific requirements",
                ]
            },
        ]
    },
    "application_help": {
        "title": "Application Help",
        "description": "Step-by-step help for preparing your college applications.",
        "items": [
            {
                "title": "Core Application Checklist",
                "content": [
                    "Create university account/Common App account",
                    "Prepare passport and personal details",
                    "Add school and academic information",
                    "Prepare IELTS/TOEFL scores",
                    "Prepare SAT scores if needed",
                    "Write personal essay",
                    "Request recommendation letters",
                    "Upload transcripts",
                ]
            },
            {
                "title": "Essay Advice",
                "content": [
                    "Be specific, not generic",
                    "Show personal growth",
                    "Avoid fake drama",
                    "Use real examples",
                    "Keep structure clear",
                ]
            },
        ]
    },
    "scholarships": {
        "title": "Scholarships",
        "description": "Basic overview of scholarship planning.",
        "items": [
            {
                "title": "Common Scholarship Types",
                "content": [
                    "Merit scholarships",
                    "Need-based aid",
                    "International student grants",
                    "Department scholarships",
                    "External private scholarships",
                ]
            },
            {
                "title": "What Usually Helps",
                "content": [
                    "Strong GPA",
                    "High English proficiency scores",
                    "Strong SAT if required",
                    "Good essay",
                    "Clear extracurricular profile",
                    "Early application",
                ]
            },
        ]
    },
}


@login_required(login_url='/login/')
@ensure_csrf_cookie
def vocabulary_section(request, slug):
    denied = _personal_vocabulary_access_response(request)
    if denied:
        return denied

    units = VocabularyUnit.objects.filter(is_active=True).prefetch_related('words').order_by('order', 'id')

    if slug == 'word_lists':
        context = {
            'units': units,
            'unit_rows': build_unit_progress_rows(request.user, units=units, include_words=True),
            'summary': get_vocabulary_summary(request.user),
        }
        context.update(student_workspace_context(request.user, active='vocabulary'))
        return render(request, 'sat/vocabulary_word_lists.html', context)

    if slug == 'flashcards':
        return render(request, 'sat/vocabulary_flashcards.html', _get_vocabulary_flashcards_context(request))

    raise Http404("Vocabulary section not found")


@login_required(login_url='/login/')
def admissions(request):
    workspace = student_workspace_context(request.user, active='admissions')
    if not workspace.get('use_student_workspace'):
        classroom_response = _redirect_or_deny_classroom_section(
            request, 'admissions', 'classroom_admissions', 'You do not have access to Admissions.'
        )
        if classroom_response:
            return classroom_response
    context = {'sections': ADMISSIONS_SECTIONS}
    context.update(workspace)
    return render(request, 'sat/admissions.html', context)


@login_required(login_url='/login/')
def admissions_section(request, slug):
    workspace = student_workspace_context(request.user, active='admissions')
    if not workspace.get('use_student_workspace'):
        classroom_response = _redirect_or_deny_classroom_section(
            request, 'admissions', 'classroom_admissions', 'You do not have access to Admissions.'
        )
        if classroom_response:
            return classroom_response

    section = ADMISSIONS_SECTIONS.get(slug)
    if not section:
        raise Http404("Admissions section not found")

    context = {'slug': slug, 'section': section}
    context.update(workspace)
    return render(request, 'sat/admissions_section.html', context)

@login_required(login_url='/login/')
def vocabulary_practice_quiz(request):
    denied = _personal_vocabulary_access_response(request)
    if denied:
        return denied

    units = VocabularyUnit.objects.filter(is_active=True).prefetch_related('words').order_by('order', 'id')

    context = {
        'units': units,
        'unit_rows': build_unit_progress_rows(request.user, units=units),
        'summary': get_vocabulary_summary(request.user),
        'recent_attempts': VocabularyQuizAttempt.objects.filter(user=request.user, classroom__isnull=True)[:5],
    }
    context.update(student_workspace_context(request.user, active='vocabulary'))
    return render(request, 'sat/vocabulary_practice_quiz.html', context)

def _vocabulary_quiz_redirect(classroom=None):
    if classroom:
        return redirect('classroom_vocabulary_section', classroom_id=classroom.id, slug='practice-quiz')
    return redirect('vocabulary_practice_quiz_root')


def _generate_vocabulary_quiz_questions(selected_units, requested_count, mode):
    selected_words = [
        word
        for unit in selected_units
        for word in unit.words.all()
        if word.is_active
    ]
    random.shuffle(selected_words)

    meaning_pool = list(dict.fromkeys(word.meaning for word in selected_words))
    word_pool = list(dict.fromkeys(word.word for word in selected_words))
    questions = []

    def build_for_direction(word_obj, direction):
        if direction == VocabularyQuizAttempt.MODE_MEANING_TO_WORD:
            answer = word_obj.word
            pool = [value for value in word_pool if value != answer]
            prompt = f'Which word matches this meaning? “{word_obj.meaning}”'
        else:
            answer = word_obj.meaning
            pool = [value for value in meaning_pool if value != answer]
            prompt = f"What is the meaning of '{word_obj.word}'?"

        random.shuffle(pool)
        wrong_answers = pool[:3]
        if len(wrong_answers) < 3:
            return None
        choices = [answer, *wrong_answers]
        random.shuffle(choices)
        return {
            'word_id': word_obj.id,
            'unit_id': word_obj.unit_id,
            'unit': word_obj.unit.title,
            'question': prompt,
            'choices': choices,
            'answer': answer,
            'word': word_obj.word,
            'mode': direction,
        }

    for word_obj in selected_words:
        if len(questions) >= requested_count:
            break
        direction = mode
        if mode == VocabularyQuizAttempt.MODE_MIXED:
            direction = random.choice([
                VocabularyQuizAttempt.MODE_WORD_TO_MEANING,
                VocabularyQuizAttempt.MODE_MEANING_TO_WORD,
            ])
        question = build_for_direction(word_obj, direction)
        if question is None:
            alternate = (
                VocabularyQuizAttempt.MODE_MEANING_TO_WORD
                if direction == VocabularyQuizAttempt.MODE_WORD_TO_MEANING
                else VocabularyQuizAttempt.MODE_WORD_TO_MEANING
            )
            question = build_for_direction(word_obj, alternate)
        if question:
            questions.append(question)
    return questions, len(selected_words)


def _start_vocabulary_quiz(request, classroom=None):
    if request.method != 'POST':
        return _vocabulary_quiz_redirect(classroom)

    selected_ids = [int(value) for value in request.POST.getlist('units') if value.isdigit()]
    mode = request.POST.get('quiz_mode') or VocabularyQuizAttempt.MODE_MIXED
    valid_modes = {choice[0] for choice in VocabularyQuizAttempt.MODE_CHOICES}
    if mode not in valid_modes:
        mode = VocabularyQuizAttempt.MODE_MIXED

    if not selected_ids:
        messages.error(request, 'Select at least one unit.')
        return _vocabulary_quiz_redirect(classroom)

    try:
        requested_count = int(request.POST.get('question_count') or 0)
    except (TypeError, ValueError):
        requested_count = 0
    if requested_count < 1:
        messages.error(request, 'Question count must be at least 1.')
        return _vocabulary_quiz_redirect(classroom)

    selected_units = list(
        VocabularyUnit.objects.filter(id__in=selected_ids, is_active=True)
        .prefetch_related('words')
        .order_by('order', 'id')
    )
    available_words = sum(
        1 for unit in selected_units for word in unit.words.all() if word.is_active
    )
    if available_words < 4:
        messages.error(request, 'You need at least 4 active words in the selected units.')
        return _vocabulary_quiz_redirect(classroom)
    if requested_count > available_words:
        messages.error(request, f'Only {available_words} active words are available in the selected units.')
        return _vocabulary_quiz_redirect(classroom)

    questions, _ = _generate_vocabulary_quiz_questions(selected_units, requested_count, mode)
    if not questions:
        messages.error(request, 'Could not generate quiz questions. Add more distinct words and meanings.')
        return _vocabulary_quiz_redirect(classroom)
    if len(questions) < requested_count:
        messages.info(request, f'Generated {len(questions)} valid questions from the available unique choices.')

    request.session['vocab_quiz_questions'] = questions
    request.session['vocab_quiz_units'] = [unit.title for unit in selected_units]
    request.session['vocab_quiz_mode'] = mode
    request.session['vocab_quiz_started_at'] = timezone.now().isoformat()
    request.session['vocab_quiz_classroom_id'] = classroom.id if classroom else None

    quiz_context = {
        'questions': questions,
        'selected_units': selected_units,
        'requested_count': len(questions),
        'quiz_mode': mode,
        'classroom': classroom,
    }
    if not classroom:
        quiz_context.update(student_workspace_context(request.user, active='vocabulary'))
    return render(request, 'sat/vocabulary_practice_quiz_test.html', quiz_context)


def _finish_vocabulary_quiz(request, classroom=None):
    if request.method != 'POST':
        return _vocabulary_quiz_redirect(classroom)

    questions = request.session.get('vocab_quiz_questions') or []
    if not questions:
        messages.error(request, 'This quiz session expired. Start a new quiz.')
        return _vocabulary_quiz_redirect(classroom)

    selected_units = request.session.get('vocab_quiz_units') or []
    quiz_mode = request.session.get('vocab_quiz_mode') or VocabularyQuizAttempt.MODE_MIXED
    homework_id = request.session.get('vocab_quiz_homework_id')
    homework_assignment = None
    if homework_id:
        try:
            homework_assignment = _v524_homework_for_student(request.user).filter(pk=int(homework_id)).first()
        except (TypeError, ValueError):
            homework_assignment = None
    started_at_raw = request.session.get('vocab_quiz_started_at')
    started_at = parse_datetime(started_at_raw) if started_at_raw else None
    if started_at and timezone.is_naive(started_at):
        started_at = timezone.make_aware(started_at)
    started_at = started_at or timezone.now()
    duration_seconds = max(int((timezone.now() - started_at).total_seconds()), 0)

    score = 0
    results = []
    tracking_classroom = _resolve_vocabulary_tracking_classroom(request, classroom)

    with transaction.atomic():
        attempt = VocabularyQuizAttempt.objects.create(
            user=request.user,
            classroom=tracking_classroom,
            mode=quiz_mode,
            selected_units=selected_units,
            total_questions=len(questions),
            started_at=started_at,
            duration_seconds=duration_seconds,
        )

        answer_rows = []
        for index, question in enumerate(questions):
            user_answer = request.POST.get(f'question_{index}', '')
            is_correct = user_answer == question['answer']
            if is_correct:
                score += 1

            word = VocabularyWord.objects.filter(id=question.get('word_id')).first()
            if word:
                record_word_review(
                    user=request.user,
                    word=word,
                    classroom=tracking_classroom,
                    outcome='correct' if is_correct else 'incorrect',
                )

            answer_rows.append(VocabularyQuizAnswer(
                attempt=attempt,
                word=word,
                prompt=question['question'],
                selected_answer=user_answer,
                correct_answer=question['answer'],
                is_correct=is_correct,
            ))
            results.append({
                'question': question['question'],
                'user_answer': user_answer,
                'correct_answer': question['answer'],
                'is_correct': is_correct,
                'unit': question['unit'],
                'word': question['word'],
                'mode': question.get('mode', quiz_mode),
            })

        VocabularyQuizAnswer.objects.bulk_create(answer_rows)
        percentage = round((score / len(questions)) * 100, 2) if questions else 0
        attempt.score = score
        attempt.percentage = percentage
        attempt.save(update_fields=['score', 'percentage'])

        if homework_assignment:
            submission = _homework_submission_for_student(
                homework_assignment,
                request.user,
                create=True,
            )
            if _homework_assignment_is_open(homework_assignment):
                submission.mark_submitted(
                    source=ClassroomHomeworkSubmission.SOURCE_HOMEWORK,
                    vocabulary_quiz_attempt=attempt,
                )
            else:
                submission.mark_completed(
                    source=ClassroomHomeworkSubmission.SOURCE_HOMEWORK,
                    vocabulary_quiz_attempt=attempt,
                )

    if tracking_classroom:
        sync_vocabulary_student_progress(tracking_classroom, request.user)
    summary = get_vocabulary_summary(request.user, classroom=tracking_classroom)

    for key in (
        'vocab_quiz_questions',
        'vocab_quiz_units',
        'vocab_quiz_mode',
        'vocab_quiz_started_at',
        'vocab_quiz_classroom_id',
        'vocab_quiz_homework_id',
    ):
        request.session.pop(key, None)

    context = {
        'results': results,
        'score': score,
        'total': len(questions),
        'total_questions': len(questions),
        'percentage': percentage,
        'selected_units': selected_units,
        'attempt': attempt,
        'summary': summary,
        'classroom': classroom,
        'homework_assignment': homework_assignment,
    }
    context.update(student_workspace_context(request.user, active='homework' if homework_assignment else 'vocabulary'))
    return render(request, 'sat/vocabulary_practice_quiz_result.html', context)


@login_required(login_url='/login/')
def vocabulary_practice_quiz_start(request):
    denied = _personal_vocabulary_access_response(request)
    if denied:
        return denied
    return _start_vocabulary_quiz(request)


@login_required(login_url='/login/')
def vocabulary_practice_quiz_result(request):
    denied = _personal_vocabulary_access_response(request)
    if denied:
        return denied
    return _finish_vocabulary_quiz(request)



SUPPORT_LESSON_LOOKAHEAD_DAYS = 28
SUPPORT_LESSON_LIST_LOOKAHEAD_DAYS = 14
SUPPORT_NOTE_MAX_LENGTH = 1200


def is_manager(user):
    return role_is_manager(user)


def _support_teacher_admin_allowed(user):
    return user.is_authenticated and (
        user.is_superuser
        or user.is_staff
        or user.groups.filter(name__iexact='Admin').exists()
    )


def _support_feedback_view_allowed(user):
    """Private ratings/comments are visible only to staff-side teaching roles."""
    if not user.is_authenticated:
        return False
    return bool(
        _support_teacher_admin_allowed(user)
        or is_manager(user)
        or is_teacher(user)
        or is_support_teacher(user)
    )


def _user_can_access_support_classes(user):
    """Return whether a user belongs to the support-class ecosystem."""
    if not user.is_authenticated:
        return False
    if _support_teacher_admin_allowed(user) or is_manager(user) or is_teacher(user):
        return True
    if is_support_teacher(user):
        return True
    return ClassroomMembership.objects.filter(
        user=user,
        role='student',
        status='approved',
        classroom__is_active=True,
    ).exists()


def _user_can_book_support_lessons(user):
    """Only approved classroom students may create support requests."""
    if not user.is_authenticated:
        return False
    if _support_teacher_admin_allowed(user) or is_manager(user) or is_teacher(user):
        return False
    if is_support_teacher(user):
        return False
    return ClassroomMembership.objects.filter(
        user=user,
        role='student',
        status='approved',
        classroom__is_active=True,
    ).exists()


def _support_class_access_guard(request):
    if _user_can_access_support_classes(request.user):
        return None
    return classroom_access_denied(
        request,
        message=(
            'Book Support Classes becomes available after you join an active '
            'classroom and your teacher approves the request.'
        ),
        status_code=403,
    )


def _support_booking_student_guard(request):
    if _user_can_book_support_lessons(request.user):
        return None
    messages.error(request, 'Only approved classroom students can request support lessons.')
    return classroom_access_denied(
        request,
        message='Only approved classroom students can request support lessons.',
        status_code=403,
    )


def _normalize_time_for_compare(value):
    if not value:
        return value
    return value.replace(second=0, microsecond=0)


def _make_local_datetime(day, time_value):
    current_tz = timezone.get_current_timezone()
    naive_value = datetime.combine(day, time_value)
    if timezone.is_naive(naive_value):
        return timezone.make_aware(naive_value, current_tz)
    return naive_value


def _support_booking_overlap_q(start_at, end_at):
    return Q(start_at__lt=end_at, end_at__gt=start_at)


def _sync_support_booking_completion_queryset(queryset=None):
    return 0


def _sync_support_booking_completion(booking):
    booking.mark_completed_if_past()
    return booking


def _availability_slot_datetimes(day, availability):
    """Yield concrete slots from one recurring weekly availability window."""
    window_start = _make_local_datetime(day, availability.start_time)
    window_end = _make_local_datetime(day, availability.end_time)
    total_minutes = max(0, int((window_end - window_start).total_seconds() // 60))
    if total_minutes <= 0:
        return

    requested_duration = max(15, int(availability.slot_duration_minutes or total_minutes))
    duration_minutes = min(requested_duration, total_minutes)
    buffer_minutes = max(0, int(availability.buffer_minutes or 0))
    cursor = window_start
    duration_delta = timedelta(minutes=duration_minutes)
    step_delta = timedelta(minutes=duration_minutes + buffer_minutes)

    while cursor + duration_delta <= window_end:
        yield cursor, cursor + duration_delta
        cursor += step_delta


def _build_support_teacher_slots(
    teacher,
    days=SUPPORT_LESSON_LOOKAHEAD_DAYS,
    include_unavailable=False,
    respect_notice=True,
):
    """Build teacher-plannable slots from recurring weekly windows.

    Sessions, rather than individual student bookings, own the teacher's time.
    Legacy scheduled bookings without a session are still considered so old
    data cannot overlap a newly planned group session.
    """
    now_value = timezone.now()
    start_date = timezone.localdate()
    end_date = start_date + timedelta(days=days)
    notice_hours = teacher.min_booking_notice_hours or 0 if respect_notice else 0
    notice_cutoff = now_value + timedelta(hours=notice_hours)

    availability_by_day = defaultdict(list)
    for item in teacher.availabilities.filter(is_active=True).order_by('day_of_week', 'start_time'):
        availability_by_day[item.day_of_week].append(item)

    range_start = _make_local_datetime(start_date, datetime.min.time())
    range_end = _make_local_datetime(end_date + timedelta(days=1), datetime.min.time())

    booked_ranges = list(
        SupportLessonSession.objects.filter(
            teacher=teacher,
            status=SupportLessonSession.STATUS_SCHEDULED,
            start_at__lt=range_end,
            end_at__gt=range_start,
        ).values_list('start_at', 'end_at')
    )
    booked_ranges += list(
        SupportLessonBooking.objects.filter(
            teacher=teacher,
            session__isnull=True,
            status=SupportLessonBooking.STATUS_SCHEDULED,
            start_at__lt=range_end,
            end_at__gt=range_start,
        ).values_list('start_at', 'end_at')
    )

    slots = []
    for offset in range(days + 1):
        day = start_date + timedelta(days=offset)
        for availability in availability_by_day.get(day.weekday(), []):
            for start_at, end_at in _availability_slot_datetimes(day, availability):
                is_past = end_at <= now_value
                is_too_soon = start_at < notice_cutoff
                is_booked = any(
                    booked_start < end_at and booked_end > start_at
                    for booked_start, booked_end in booked_ranges
                )
                is_available = not is_past and not is_too_soon and not is_booked

                if not include_unavailable and not is_available:
                    continue

                local_start = timezone.localtime(start_at)
                local_end = timezone.localtime(end_at)
                if is_booked:
                    state = 'booked'
                elif is_past:
                    state = 'past'
                elif is_too_soon:
                    state = 'too_soon'
                else:
                    state = 'available'

                slots.append({
                    'availability': availability,
                    'start_at': start_at,
                    'end_at': end_at,
                    'is_booked': is_booked,
                    'is_too_soon': is_too_soon,
                    'is_past': is_past,
                    'is_available': is_available,
                    'state': state,
                    'value': f'{start_at.isoformat()}|{end_at.isoformat()}',
                    'date_key': local_start.date().isoformat(),
                    'date_label': local_start.strftime('%d %b %Y'),
                    'day_label': local_start.strftime('%A'),
                    'short_day_label': local_start.strftime('%a'),
                    'time_label': f"{local_start.strftime('%H:%M')} - {local_end.strftime('%H:%M')}",
                    'duration_minutes': max(0, int((end_at - start_at).total_seconds() // 60)),
                    'note': availability.note,
                })

    return sorted(slots, key=lambda item: item['start_at'])


def _group_support_slots(slots):
    grouped = []
    by_date = defaultdict(list)
    for slot in slots:
        by_date[slot['date_key']].append(slot)
    for date_key, rows in by_date.items():
        grouped.append({
            'date_key': date_key,
            'date_label': rows[0]['date_label'],
            'day_label': rows[0]['day_label'],
            'short_day_label': rows[0]['short_day_label'],
            'slots': rows,
            'available_count': sum(1 for row in rows if row['is_available']),
        })
    return grouped


def _parse_support_lesson_slot(slot_value):
    try:
        start_raw, end_raw = (slot_value or '').split('|', 1)
    except ValueError:
        return None, None

    start_at = parse_datetime(start_raw)
    end_at = parse_datetime(end_raw)
    current_tz = timezone.get_current_timezone()
    if start_at and timezone.is_naive(start_at):
        start_at = timezone.make_aware(start_at, current_tz)
    if end_at and timezone.is_naive(end_at):
        end_at = timezone.make_aware(end_at, current_tz)
    return start_at, end_at


def _find_support_teacher_slot(teacher, start_at, end_at, include_unavailable=True, respect_notice=False):
    if not start_at or not end_at or end_at <= start_at:
        return None
    local_start = timezone.localtime(start_at)
    day_offset = (local_start.date() - timezone.localdate()).days
    if day_offset < 0 or day_offset > SUPPORT_LESSON_LOOKAHEAD_DAYS:
        return None
    slots = _build_support_teacher_slots(
        teacher,
        days=max(day_offset, 0),
        include_unavailable=include_unavailable,
        respect_notice=respect_notice,
    )
    for slot in slots:
        if slot['start_at'] == start_at and slot['end_at'] == end_at:
            return slot
    return None


def _support_subject_tokens(subjects):
    return [
        value.strip()
        for value in re.split(r'[,/|]+', subjects or '')
        if value.strip()
    ]


def _validated_support_url(value):
    value = (value or '').strip()
    if not value:
        return ''
    parsed = urlparse(value)
    if parsed.scheme not in {'http', 'https'} or not parsed.netloc:
        return None
    return value[:500]


def _support_safe_next_url(request, fallback='support_teacher_planner'):
    next_url = request.POST.get('next', '').strip()
    # V73: only site paths. redirect('zz-nope') treats a bare word as a view name -> 500.
    if next_url.startswith('/') and not next_url.startswith('//') and url_has_allowed_host_and_scheme(
        url=next_url,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return next_url
    return reverse(fallback)


def _active_support_titles():
    topic_qs = SupportLessonTopic.objects.filter(is_active=True).order_by('sort_order', 'name')
    return (
        SupportLessonTitle.objects.filter(is_active=True, topics__is_active=True)
        .prefetch_related(Prefetch('topics', queryset=topic_qs, to_attr='active_topics'))
        .distinct()
        .order_by('sort_order', 'name')
    )


def _student_support_conflict(student, start_at, end_at, exclude_booking_id=None):
    if not start_at or not end_at:
        return False
    qs = SupportLessonBooking.objects.filter(
        student=student,
        status=SupportLessonBooking.STATUS_SCHEDULED,
        start_at__lt=end_at,
        end_at__gt=start_at,
    )
    if exclude_booking_id:
        qs = qs.exclude(pk=exclude_booking_id)
    return qs.exists()


def _find_open_support_topic_session(teacher, lesson_topic, student):
    sessions = (
        SupportLessonSession.objects.filter(
            teacher=teacher,
            lesson_topic=lesson_topic,
            status=SupportLessonSession.STATUS_SCHEDULED,
            is_open_for_requests=True,
            start_at__gt=timezone.now(),
        )
        .prefetch_related('bookings')
        .order_by('start_at')
    )
    for session in sessions:
        active_count = sum(
            1 for booking in session.bookings.all()
            if booking.status != SupportLessonBooking.STATUS_CANCELLED
        )
        if active_count >= session.max_students:
            continue
        if _student_support_conflict(student, session.start_at, session.end_at):
            continue
        return session
    return None


def _assign_booking_to_support_session(booking, session):
    booking.session = session
    booking.teacher = session.teacher
    booking.lesson_topic = session.lesson_topic or booking.lesson_topic
    booking.lesson_title = booking.lesson_topic.title if booking.lesson_topic_id else booking.lesson_title
    booking.start_at = session.start_at
    booking.end_at = session.end_at
    booking.status = SupportLessonBooking.STATUS_SCHEDULED
    booking.meeting_link = session.meeting_link or session.teacher.meeting_link
    booking.cancelled_by = ''
    booking.cancelled_at = None
    booking.cancellation_reason = ''
    booking.save()
    return booking


@login_required(login_url='/login/')
def support_teacher_list(request):
    denied = _support_class_access_guard(request)
    if denied:
        return denied

    query = request.GET.get('q', '').strip()
    selected_subject = request.GET.get('subject', '').strip()
    can_view_feedback = _support_feedback_view_allowed(request.user)

    teachers = (
        SupportTeacherProfile.objects.filter(
            is_active=True,
            user__groups__name__iexact='Support Teacher',
        )
        .select_related('user')
        .distinct()
        .annotate(
            display_completed_lessons=(
                Count(
                    'sessions',
                    filter=Q(sessions__status=SupportLessonSession.STATUS_COMPLETED),
                    distinct=True,
                )
                + Count(
                    'bookings',
                    filter=Q(
                        bookings__status=SupportLessonBooking.STATUS_COMPLETED,
                        bookings__session__isnull=True,
                    ),
                    distinct=True,
                )
            ),
        )
    )
    if can_view_feedback:
        teachers = teachers.annotate(
            display_avg_rating=Avg(
                'reviews__rating',
                filter=Q(reviews__booking__status=SupportLessonBooking.STATUS_COMPLETED),
            ),
            display_reviews_count=Count(
                'reviews',
                filter=Q(reviews__booking__status=SupportLessonBooking.STATUS_COMPLETED),
                distinct=True,
            ),
        )
    if query:
        teachers = teachers.filter(
            Q(display_name__icontains=query)
            | Q(user__first_name__icontains=query)
            | Q(user__last_name__icontains=query)
            | Q(user__username__icontains=query)
            | Q(subjects__icontains=query)
            | Q(bio__icontains=query)
        )
    if selected_subject:
        teachers = teachers.filter(subjects__icontains=selected_subject)

    teacher_cards = []
    subject_choices = set()
    for teacher in teachers:
        for token in _support_subject_tokens(teacher.subjects):
            subject_choices.add(token)
        if can_view_feedback:
            teacher.display_rating = round(float(teacher.display_avg_rating), 1) if teacher.display_avg_rating else None
        teacher_cards.append({
            'teacher': teacher,
            'subjects': _support_subject_tokens(teacher.subjects),
        })

    my_upcoming_bookings = []
    next_booking = None
    if _user_can_book_support_lessons(request.user):
        my_upcoming_bookings = list(
            SupportLessonBooking.objects.filter(
                student=request.user,
                status=SupportLessonBooking.STATUS_SCHEDULED,
                end_at__gte=timezone.now(),
            ).select_related('teacher', 'teacher__user', 'lesson_title', 'lesson_topic').order_by('start_at')[:5]
        )
        next_booking = my_upcoming_bookings[0] if my_upcoming_bookings else None

    context = {
        'teacher_cards': teacher_cards,
        'my_upcoming_bookings': my_upcoming_bookings,
        'next_booking': next_booking,
        'query': query,
        'selected_subject': selected_subject,
        'subject_choices': sorted(subject_choices, key=str.lower),
        'can_book': _user_can_book_support_lessons(request.user),
        'is_support_teacher_role': is_support_teacher(request.user),
        'can_view_private_feedback': can_view_feedback,
        'timezone_name': str(timezone.get_current_timezone()),
    }
    context.update(student_workspace_context(request.user, active='bookings'))
    if is_teacher(request.user) or is_manager(request.user) or is_support_teacher(request.user) or role_is_platform_admin(request.user):
        context['student_workspace_base_template'] = 'sat/staff_workspace.html'
    return render(request, 'sat/support_teacher_list.html', context)


@login_required(login_url='/login/')
def support_teacher_detail(request, teacher_id):
    denied = _support_class_access_guard(request)
    if denied:
        return denied

    can_view_feedback = _support_feedback_view_allowed(request.user)
    teacher_qs = (
        SupportTeacherProfile.objects.filter(user__groups__name__iexact='Support Teacher')
        .select_related('user')
        .distinct()
        .annotate(
        display_completed_lessons=(
            Count(
                'sessions',
                filter=Q(sessions__status=SupportLessonSession.STATUS_COMPLETED),
                distinct=True,
            )
            + Count(
                'bookings',
                filter=Q(
                    bookings__status=SupportLessonBooking.STATUS_COMPLETED,
                    bookings__session__isnull=True,
                ),
                distinct=True,
            )
        ),
    ))
    if can_view_feedback:
        teacher_qs = teacher_qs.annotate(
            display_avg_rating=Avg(
                'reviews__rating',
                filter=Q(reviews__booking__status=SupportLessonBooking.STATUS_COMPLETED),
            ),
            display_reviews_count=Count(
                'reviews',
                filter=Q(reviews__booking__status=SupportLessonBooking.STATUS_COMPLETED),
                distinct=True,
            ),
        )
    teacher = get_object_or_404(teacher_qs, id=teacher_id, is_active=True)

    reviews = []
    rating_distribution = []
    if can_view_feedback:
        private_reviews_qs = teacher.reviews.filter(
            booking__status=SupportLessonBooking.STATUS_COMPLETED,
        ).select_related('student', 'booking', 'booking__lesson_topic').order_by('-created_at')
        reviews = list(private_reviews_qs[:30])
        rating_counts = {value: 0 for value in range(1, 6)}
        for row in private_reviews_qs.values('rating').annotate(total=Count('id')):
            rating_counts[row['rating']] = row['total']
        total_reviews = sum(rating_counts.values())
        rating_distribution = [
            {
                'rating': rating,
                'count': rating_counts[rating],
                'percent': round((rating_counts[rating] / total_reviews) * 100) if total_reviews else 0,
            }
            for rating in range(5, 0, -1)
        ]

    my_bookings = []
    if _user_can_book_support_lessons(request.user):
        my_bookings = list(
            SupportLessonBooking.objects.filter(
                teacher=teacher,
                student=request.user,
            ).select_related('teacher', 'lesson_title', 'lesson_topic', 'session').order_by('-created_at')[:10]
        )

    upcoming_sessions = list(
        SupportLessonSession.objects.filter(
            teacher=teacher,
            status=SupportLessonSession.STATUS_SCHEDULED,
            is_open_for_requests=True,
            start_at__gt=timezone.now(),
        ).select_related('lesson_topic', 'lesson_topic__title').order_by('start_at')[:6]
    )

    context = {
        'teacher': teacher,
        'subjects': _support_subject_tokens(teacher.subjects),
        'lesson_titles': _active_support_titles(),
        'my_bookings': my_bookings,
        'upcoming_sessions': upcoming_sessions,
        'reviews': reviews,
        'rating_distribution': rating_distribution,
        'can_book': _user_can_book_support_lessons(request.user),
        'can_view_private_feedback': can_view_feedback,
        'timezone_name': str(timezone.get_current_timezone()),
        'is_profile_owner': request.user == teacher.user,
    }
    context.update(student_workspace_context(request.user, active='bookings'))
    if is_teacher(request.user) or is_manager(request.user) or is_support_teacher(request.user) or role_is_platform_admin(request.user):
        context['student_workspace_base_template'] = 'sat/staff_workspace.html'
    return render(request, 'sat/support_teacher_detail.html', context)


@login_required(login_url='/login/')
def support_teacher_profile_edit(request):
    profile = authoritative_support_teacher_profile(request.user)
    is_teacher_directory_user = is_teacher(request.user)
    if not profile and is_teacher_directory_user:
        profile, _ = SupportTeacherProfile.objects.get_or_create(
            user=request.user,
            defaults={'display_name': request.user.get_full_name() or request.user.username, 'is_active': True},
        )
    if not profile:
        return HttpResponseForbidden('Only teachers can edit a mentor profile.')

    is_support_profile = request.user.groups.filter(name__iexact='Support Teacher').exists()
    if request.method == 'POST':
        profile_action = (request.POST.get('profile_action') or 'profile').strip()
        if profile_action == 'add_custom_section':
            title = (request.POST.get('section_title') or '').strip()[:120]
            body = (request.POST.get('section_body') or '').strip()[:2000]
            url = (request.POST.get('section_url') or '').strip()[:500]
            if not title:
                messages.error(request, 'Custom profile sections need a title.')
            else:
                SupportTeacherProfileSection.objects.create(
                    profile=profile, title=title, body=body, url=url,
                    order=profile.custom_sections.count(), is_visible=True,
                )
                messages.success(request, f'Added profile section “{title}”.')
            return redirect('mentor_profile_edit_root' if is_teacher_directory_user and not is_support_profile else 'support_teacher_profile_edit_root')
        if profile_action == 'delete_custom_section':
            section = get_object_or_404(SupportTeacherProfileSection, pk=request.POST.get('section_id'), profile=profile)
            title = section.title
            section.delete()
            messages.success(request, f'Removed profile section “{title}”.')
            return redirect('mentor_profile_edit_root' if is_teacher_directory_user and not is_support_profile else 'support_teacher_profile_edit_root')

        form_data = request.POST
        if not is_support_profile:
            # Directory-only mentors do not render booking fields. Preserve any
            # existing values instead of blanking them on a profile save.
            form_data = request.POST.copy()
            for field_name in (
                'meeting_link', 'booking_instructions',
                'min_booking_notice_hours', 'cancellation_notice_hours',
            ):
                form_data[field_name] = getattr(profile, field_name) or ''
        form = SupportTeacherSelfProfileForm(form_data, instance=profile)
        if form.is_valid():
            form.save()
            messages.success(request, 'Your mentor profile was updated.')
            current_route = getattr(getattr(request, 'resolver_match', None), 'url_name', '')
            if current_route == 'mentor_profile_edit_root':
                return redirect('mentor_profile_edit_root')
            if current_route == 'support_teacher_profile_edit_root':
                return redirect('support_teacher_profile_edit_root')
            return redirect('support_teacher_profile_edit')
    else:
        form = SupportTeacherSelfProfileForm(instance=profile)

    return render(request, 'sat/support_teacher_profile_edit.html', {
        'teacher': profile,
        'form': form,
        'subjects': _support_subject_tokens(profile.subjects),
        'timezone_name': str(timezone.get_current_timezone()),
        'is_support_teacher_profile': is_support_profile,
        'custom_sections': profile.custom_sections.all(),
    })


@login_required(login_url='/login/')
@require_POST
def support_teacher_availability_add(request):
    profile = authoritative_support_teacher_profile(request.user)
    if not profile:
        return HttpResponseForbidden('Only support teachers can manage availability.')

    form = SupportTeacherSelfAvailabilityForm(request.POST)
    if form.is_valid():
        availability = form.save(commit=False)
        availability.teacher = profile
        try:
            availability.full_clean()
            availability.save()
            messages.success(request, 'Availability window added.')
        except ValidationError as exc:
            messages.error(request, ' '.join(exc.messages))
    else:
        for errors in form.errors.values():
            for error in errors:
                messages.error(request, error)
    return redirect('support_teacher_dashboard_root')


@login_required(login_url='/login/')
@require_POST
def support_teacher_availability_delete(request, availability_id):
    profile = authoritative_support_teacher_profile(request.user)
    if not profile:
        return HttpResponseForbidden('Only support teachers can manage availability.')
    availability = get_object_or_404(SupportTeacherAvailability, id=availability_id, teacher=profile)
    availability.delete()
    messages.success(request, 'Availability window removed.')
    return redirect('support_teacher_dashboard_root')


@login_required(login_url='/login/')
@require_POST
def book_support_lesson(request, teacher_id):
    denied = _support_class_access_guard(request)
    if denied:
        return denied
    booking_denied = _support_booking_student_guard(request)
    if booking_denied:
        return booking_denied

    teacher = get_object_or_404(
        SupportTeacherProfile.objects.filter(
            is_active=True,
            user__groups__name__iexact='Support Teacher',
        ).distinct(),
        id=teacher_id,
    )
    student_note = request.POST.get('student_note', '').strip()
    try:
        title_id = int(request.POST.get('lesson_title', '0'))
        topic_id = int(request.POST.get('lesson_topic', '0'))
    except (TypeError, ValueError):
        title_id = topic_id = 0

    title = SupportLessonTitle.objects.filter(id=title_id, is_active=True).first()
    topic = SupportLessonTopic.objects.select_related('title').filter(
        id=topic_id,
        title=title,
        is_active=True,
        title__is_active=True,
    ).first()
    if not title or not topic:
        messages.error(request, 'Choose a valid title and topic.')
        return redirect('support_teacher_detail', teacher_id=teacher.id)

    if len(student_note) > SUPPORT_NOTE_MAX_LENGTH:
        messages.error(request, f'Your lesson goal must be {SUPPORT_NOTE_MAX_LENGTH} characters or fewer.')
        return redirect('support_teacher_detail', teacher_id=teacher.id)

    now_value = timezone.now()
    existing = SupportLessonBooking.objects.filter(
        student=request.user,
        teacher=teacher,
        lesson_topic=topic,
    ).filter(
        Q(status=SupportLessonBooking.STATUS_REQUESTED)
        | Q(status=SupportLessonBooking.STATUS_SCHEDULED, end_at__gte=now_value)
    ).first()
    if existing:
        messages.info(request, 'You already have an active request or upcoming lesson for this topic with this teacher.')
        return redirect('my_support_lessons')

    try:
        with transaction.atomic():
            locked_teacher = SupportTeacherProfile.objects.select_for_update().get(pk=teacher.pk)
            User.objects.select_for_update().get(pk=request.user.pk)

            # Re-check under row locks so a double-click / parallel request cannot
            # create two active requests for the same student, teacher and topic.
            existing = SupportLessonBooking.objects.filter(
                student=request.user,
                teacher=locked_teacher,
                lesson_topic=topic,
            ).filter(
                Q(status=SupportLessonBooking.STATUS_REQUESTED)
                | Q(status=SupportLessonBooking.STATUS_SCHEDULED, end_at__gte=timezone.now())
            ).first()
            if existing:
                messages.info(request, 'You already have an active request or upcoming lesson for this topic with this teacher.')
                return redirect('my_support_lessons')

            session = _find_open_support_topic_session(locked_teacher, topic, request.user)
            booking = SupportLessonBooking.objects.create(
                teacher=locked_teacher,
                student=request.user,
                session=session,
                lesson_title=title,
                lesson_topic=topic,
                start_at=session.start_at if session else None,
                end_at=session.end_at if session else None,
                status=(
                    SupportLessonBooking.STATUS_SCHEDULED
                    if session else SupportLessonBooking.STATUS_REQUESTED
                ),
                student_note=student_note,
                meeting_link=(session.meeting_link if session else '') or locked_teacher.meeting_link,
            )
    except IntegrityError:
        # The database constraints are the final guard for concurrent submissions.
        messages.info(request, 'That support request already exists. Your current booking was kept unchanged.')
        return redirect('my_support_lessons')

    _notify_users(
        [teacher.user_id],
        notice_type=MakonNotification.TYPE_SUPPORT,
        title=(f'New support booking: {topic.name}' if booking.status == SupportLessonBooking.STATUS_SCHEDULED else f'New support request: {topic.name}'),
        message=request.user.get_full_name() or request.user.username,
        url=reverse('support_teacher_planner_root'),
    )
    if booking.status == SupportLessonBooking.STATUS_SCHEDULED:
        local_start = timezone.localtime(booking.start_at)
        messages.success(
            request,
            f'You joined the existing {topic.name} group on {local_start:%d %b at %H:%M}.',
        )
    else:
        messages.success(
            request,
            f'Request sent for {title.name} → {topic.name}. {teacher.name} will plan the time and students with the same topic will be grouped together.',
        )
    return redirect('my_support_lessons')


@login_required(login_url='/login/')
def my_support_lessons(request):
    denied = _support_class_access_guard(request)
    if denied:
        return denied
    if not _user_can_book_support_lessons(request.user):
        if is_support_teacher(request.user):
            return redirect('support_teacher_dashboard_root')
        if is_manager(request.user):
            return redirect('manager_dashboard_root')

    bookings = list(
        SupportLessonBooking.objects.filter(student=request.user)
        .select_related('teacher', 'teacher__user', 'lesson_title', 'lesson_topic', 'session')
        .order_by('-created_at')
    )
    now_value = timezone.now()
    waiting_requests = [b for b in bookings if b.status == SupportLessonBooking.STATUS_REQUESTED]
    upcoming_bookings = sorted(
        [
            b for b in bookings
            if b.status == SupportLessonBooking.STATUS_SCHEDULED
            and b.end_at
            and b.end_at >= now_value
        ],
        key=lambda b: b.start_at,
    )
    history_bookings = [
        b for b in bookings
        if b.status not in {SupportLessonBooking.STATUS_REQUESTED, SupportLessonBooking.STATUS_SCHEDULED}
        or (b.status == SupportLessonBooking.STATUS_SCHEDULED and b.end_at and b.end_at < now_value)
    ]

    context = {
        'waiting_requests': waiting_requests,
        'upcoming_bookings': upcoming_bookings,
        'history_bookings': history_bookings,
        'next_booking': upcoming_bookings[0] if upcoming_bookings else None,
        'completed_count': sum(1 for b in history_bookings if b.status == SupportLessonBooking.STATUS_COMPLETED),
        'timezone_name': str(timezone.get_current_timezone()),
    }
    context.update(student_workspace_context(request.user, active='bookings'))
    return render(request, 'sat/my_support_lessons.html', context)


@login_required(login_url='/login/')
@require_POST
def cancel_support_lesson(request, booking_id):
    denied = _support_class_access_guard(request)
    if denied:
        return denied

    booking = get_object_or_404(
        SupportLessonBooking.objects.select_related('teacher'),
        id=booking_id,
        student=request.user,
        status__in=[SupportLessonBooking.STATUS_REQUESTED, SupportLessonBooking.STATUS_SCHEDULED],
    )
    if not booking.student_can_cancel:
        notice = booking.teacher.cancellation_notice_hours
        messages.error(
            request,
            f'Online cancellation closes {notice} hour{"s" if notice != 1 else ""} before the lesson. Contact the teacher if you need help.',
        )
        return redirect('my_support_lessons')

    booking.status = SupportLessonBooking.STATUS_CANCELLED
    booking.cancellation_reason = request.POST.get('reason', '').strip()[:500]
    booking.cancelled_by = SupportLessonBooking.CANCELLED_BY_STUDENT
    booking.cancelled_at = timezone.now()
    booking.save(update_fields=['status', 'cancellation_reason', 'cancelled_by', 'cancelled_at', 'updated_at'])
    _notify_users(
        [booking.teacher.user_id],
        notice_type=MakonNotification.TYPE_SUPPORT,
        title='Support booking cancelled by student',
        message=request.user.get_full_name() or request.user.username,
        url=reverse('support_teacher_planner_root'),
    )
    messages.success(request, 'Support request cancelled.' if not booking.start_at else 'Support lesson cancelled.')
    return redirect('my_support_lessons')


@login_required(login_url='/login/')
@require_POST
def leave_support_lesson_feedback(request, booking_id):
    denied = _support_class_access_guard(request)
    if denied:
        return denied

    booking = get_object_or_404(
        SupportLessonBooking.objects.select_related('teacher', 'teacher__user'),
        id=booking_id,
        student=request.user,
    )
    if not booking.can_receive_feedback:
        messages.error(request, 'Feedback is available once after a completed lesson.')
        return redirect('my_support_lessons')

    try:
        rating = int(request.POST.get('rating', '0'))
    except (TypeError, ValueError):
        rating = 0
    if rating < 1 or rating > 5:
        messages.error(request, 'Rating must be between 1 and 5.')
        return redirect('my_support_lessons')

    feedback = request.POST.get('feedback', '').strip()
    if len(feedback) > 1200:
        messages.error(request, 'Your review comment must be 1,200 characters or fewer.')
        return redirect('my_support_lessons')
    try:
        SupportTeacherReview.objects.create(
            booking=booking,
            teacher=booking.teacher,
            student=request.user,
            rating=rating,
            feedback=feedback,
        )
    except IntegrityError:
        messages.info(request, 'Feedback for this lesson has already been submitted.')
        return redirect('my_support_lessons')

    messages.success(request, 'Thank you. Your private feedback was saved for teachers and managers.')
    return redirect('my_support_lessons')


def _support_booking_manager_profile(user, booking):
    if _support_teacher_admin_allowed(user):
        return booking.teacher
    profile = authoritative_support_teacher_profile(user)
    if profile and profile.pk == booking.teacher_id:
        return profile
    return None


@login_required(login_url='/login/')
@require_POST
def manage_support_lesson(request, booking_id):
    """Manage an individual student booking (including no-show inside a group)."""
    booking = get_object_or_404(
        SupportLessonBooking.objects.select_related('teacher', 'student', 'teacher__user', 'session'),
        id=booking_id,
    )
    profile = _support_booking_manager_profile(request.user, booking)
    if not profile:
        return HttpResponseForbidden('You cannot manage this support lesson.')

    action = request.POST.get('action', '').strip()
    now_value = timezone.now()
    student_notice = None
    if action == 'no_show':
        if booking.status != SupportLessonBooking.STATUS_SCHEDULED:
            messages.error(request, 'Only scheduled lessons can be marked as no-show.')
        elif booking.start_at and now_value < booking.start_at and not _support_teacher_admin_allowed(request.user):
            messages.error(request, 'A future lesson cannot be marked as no-show.')
        else:
            booking.status = SupportLessonBooking.STATUS_NO_SHOW
            booking.marked_completed_at = now_value
            booking.save(update_fields=['status', 'marked_completed_at', 'updated_at'])
            messages.success(request, f'{booking.student.username} marked as no-show.')
            student_notice = ('Support lesson marked as no-show', 'Your support teacher marked this lesson as a no-show.')
    elif action == 'cancel':
        if booking.status not in {SupportLessonBooking.STATUS_REQUESTED, SupportLessonBooking.STATUS_SCHEDULED}:
            messages.error(request, 'Only active requests can be cancelled.')
        else:
            booking.status = SupportLessonBooking.STATUS_CANCELLED
            booking.cancellation_reason = request.POST.get('cancellation_reason', '').strip()[:500]
            booking.cancelled_by = (
                SupportLessonBooking.CANCELLED_BY_ADMIN
                if _support_teacher_admin_allowed(request.user)
                else SupportLessonBooking.CANCELLED_BY_TEACHER
            )
            booking.cancelled_at = now_value
            booking.save(update_fields=['status', 'cancellation_reason', 'cancelled_by', 'cancelled_at', 'updated_at'])
            messages.success(request, 'Student request cancelled.')
            student_notice = ('Support booking cancelled', 'Your support teacher cancelled this request or lesson.')
    elif action == 'complete' and not booking.session_id:
        if booking.status != SupportLessonBooking.STATUS_SCHEDULED:
            messages.error(request, 'Only scheduled lessons can be completed.')
        else:
            booking.status = SupportLessonBooking.STATUS_COMPLETED
            booking.marked_completed_at = now_value
            booking.save(update_fields=['status', 'marked_completed_at', 'updated_at'])
            messages.success(request, 'Lesson marked as completed.')
            student_notice = ('Support lesson completed', 'Your support teacher marked this lesson as completed.')
    else:
        messages.error(request, 'Use the group-session controls for this action.')
    if student_notice:
        _notify_users(
            [booking.student_id],
            notice_type=MakonNotification.TYPE_SUPPORT,
            title=student_notice[0],
            message=student_notice[1],
            url=reverse('my_support_lessons_root'),
        )
    return redirect(_support_safe_next_url(request))


@login_required(login_url='/login/')
@require_POST
def schedule_support_topic_session(request):
    profile = authoritative_support_teacher_profile(request.user)
    is_admin = _support_teacher_admin_allowed(request.user)
    if not profile and not is_admin:
        return HttpResponseForbidden('Only support teachers can schedule topic sessions.')

    if is_admin and request.POST.get('teacher_id'):
        profile = get_object_or_404(SupportTeacherProfile, id=_id_or_none(request.POST.get('teacher_id')))
    if not profile:
        return HttpResponseForbidden('No support teacher profile selected.')

    try:
        topic_id = int(request.POST.get('lesson_topic', '0'))
        max_students = int(request.POST.get('max_students', '20'))
    except (TypeError, ValueError):
        topic_id = 0
        max_students = 20
    topic = get_object_or_404(SupportLessonTopic.objects.select_related('title'), id=topic_id, is_active=True)
    max_students = max(1, min(max_students, 100))
    start_at, end_at = _parse_support_lesson_slot(request.POST.get('slot', ''))
    slot = _find_support_teacher_slot(profile, start_at, end_at, include_unavailable=True, respect_notice=False)
    if not slot or not slot['is_available']:
        messages.error(request, 'That time is not available anymore. Choose another teacher slot.')
        return redirect('support_teacher_dashboard_root')

    meeting_link = _validated_support_url(request.POST.get('meeting_link', ''))
    if meeting_link is None:
        messages.error(request, 'Enter a valid http:// or https:// meeting link.')
        return redirect('support_teacher_dashboard_root')

    with transaction.atomic():
        locked_profile = SupportTeacherProfile.objects.select_for_update().get(pk=profile.pk)
        locked_slot = _find_support_teacher_slot(
            locked_profile,
            start_at,
            end_at,
            include_unavailable=True,
            respect_notice=False,
        )
        if not locked_slot or not locked_slot['is_available']:
            messages.error(request, 'That time was just taken by another session.')
            return redirect('support_teacher_dashboard_root')

        session = SupportLessonSession.objects.create(
            teacher=locked_profile,
            lesson_topic=topic,
            start_at=start_at,
            end_at=end_at,
            meeting_link=meeting_link or locked_profile.meeting_link,
            teacher_note=request.POST.get('teacher_note', '').strip()[:1200],
            max_students=max_students,
            is_open_for_requests=request.POST.get('is_open_for_requests') in {'1', 'true', 'on', 'yes'},
            created_by=request.user,
        )

        pending = list(
            SupportLessonBooking.objects.select_for_update()
            .filter(
                teacher=locked_profile,
                lesson_topic=topic,
                status=SupportLessonBooking.STATUS_REQUESTED,
            )
            .select_related('student')
            .order_by('created_at')
        )
        assigned = 0
        assigned_student_ids = []
        skipped_conflicts = 0
        for booking in pending:
            if assigned >= max_students:
                break
            if _student_support_conflict(booking.student, start_at, end_at, exclude_booking_id=booking.id):
                skipped_conflicts += 1
                continue
            _assign_booking_to_support_session(booking, session)
            assigned_student_ids.append(booking.student_id)
            assigned += 1

    if assigned_student_ids:
        _notify_users(
            assigned_student_ids,
            notice_type=MakonNotification.TYPE_SUPPORT,
            title=f'Support lesson scheduled: {topic.name}',
            message=f'{timezone.localtime(start_at):%d %b, %H:%M}',
            url=reverse('my_support_lessons_root'),
        )
    message = f'{topic.name} scheduled for {timezone.localtime(start_at):%d %b, %H:%M}. {assigned} student request(s) grouped into the session.'
    if skipped_conflicts:
        message += f' {skipped_conflicts} request(s) stayed pending because of time conflicts.'
    messages.success(request, message)
    return redirect('support_teacher_dashboard_root')


@login_required(login_url='/login/')
@require_POST
def manage_support_session(request, session_id):
    session = get_object_or_404(
        SupportLessonSession.objects.select_related('teacher', 'lesson_topic'),
        id=session_id,
    )
    profile = authoritative_support_teacher_profile(request.user)
    if not _support_teacher_admin_allowed(request.user) and (not profile or profile.pk != session.teacher_id):
        return HttpResponseForbidden('You cannot manage this support session.')

    action = request.POST.get('action', '').strip()
    now_value = timezone.now()
    session_notice = None
    if action == 'update':
        link = _validated_support_url(request.POST.get('meeting_link', ''))
        if link is None:
            messages.error(request, 'Enter a valid meeting link.')
            return redirect('support_teacher_dashboard_root')
        session.meeting_link = link
        session.teacher_note = request.POST.get('teacher_note', '').strip()[:1200]
        session.is_open_for_requests = request.POST.get('is_open_for_requests') in {'1', 'true', 'on', 'yes'}
        session.save(update_fields=['meeting_link', 'teacher_note', 'is_open_for_requests', 'updated_at'])
        if link:
            session.bookings.filter(status=SupportLessonBooking.STATUS_SCHEDULED).update(meeting_link=link)
        messages.success(request, 'Group session updated.')
        session_notice = ('Support lesson updated', 'The meeting details for your upcoming support lesson changed.')
    elif action == 'complete':
        if session.status != SupportLessonSession.STATUS_SCHEDULED:
            messages.error(request, 'Only scheduled sessions can be completed.')
        elif now_value < session.start_at and not _support_teacher_admin_allowed(request.user):
            messages.error(request, 'The session cannot be completed before it starts.')
        else:
            session.status = SupportLessonSession.STATUS_COMPLETED
            session.is_open_for_requests = False
            session.save(update_fields=['status', 'is_open_for_requests', 'updated_at'])
            session.bookings.filter(status=SupportLessonBooking.STATUS_SCHEDULED).update(
                status=SupportLessonBooking.STATUS_COMPLETED,
                marked_completed_at=now_value,
                updated_at=now_value,
            )
            messages.success(request, 'Group session and attending bookings marked completed.')
            session_notice = ('Support lesson completed', 'Your support session was marked as completed.')
    elif action == 'cancel':
        if session.status != SupportLessonSession.STATUS_SCHEDULED:
            messages.error(request, 'Only scheduled sessions can be cancelled.')
        else:
            session.status = SupportLessonSession.STATUS_CANCELLED
            session.is_open_for_requests = False
            session.save(update_fields=['status', 'is_open_for_requests', 'updated_at'])
            cancelled_by = (
                SupportLessonBooking.CANCELLED_BY_ADMIN
                if _support_teacher_admin_allowed(request.user)
                else SupportLessonBooking.CANCELLED_BY_TEACHER
            )
            reason = request.POST.get('cancellation_reason', '').strip()[:500]
            session.bookings.filter(status=SupportLessonBooking.STATUS_SCHEDULED).update(
                status=SupportLessonBooking.STATUS_CANCELLED,
                cancelled_by=cancelled_by,
                cancelled_at=now_value,
                cancellation_reason=reason,
                updated_at=now_value,
            )
            messages.success(request, 'Group session cancelled.')
            session_notice = ('Support lesson cancelled', 'Your support session was cancelled.')
    elif action == 'open':
        if session.status != SupportLessonSession.STATUS_SCHEDULED or session.end_at <= now_value:
            messages.error(request, 'Only an upcoming scheduled session can accept new matching requests.')
        elif session.available_seats <= 0:
            messages.error(request, 'This session is already full.')
        else:
            session.is_open_for_requests = True
            session.save(update_fields=['is_open_for_requests', 'updated_at'])
            messages.success(request, 'New matching requests can now join this session automatically.')
    elif action == 'close':
        session.is_open_for_requests = False
        session.save(update_fields=['is_open_for_requests', 'updated_at'])
        messages.success(request, 'Automatic enrollment for this session is closed.')
    else:
        messages.error(request, 'Unknown session action.')
    if session_notice:
        student_ids = list(session.bookings.values_list('student_id', flat=True).distinct())
        _notify_users(
            student_ids,
            notice_type=MakonNotification.TYPE_SUPPORT,
            title=session_notice[0],
            message=session_notice[1],
            url=reverse('my_support_lessons_root'),
        )
    return redirect('support_teacher_dashboard_root')


@login_required(login_url='/login/')
def support_teacher_planner(request):
    profile = authoritative_support_teacher_profile(request.user)
    is_admin = _support_teacher_admin_allowed(request.user)
    if not profile and not is_admin:
        return HttpResponseForbidden('Only support teachers can view this planner.')

    teacher_id = request.GET.get('teacher')
    if is_admin and teacher_id:
        profile = get_object_or_404(SupportTeacherProfile, id=_id_or_none(teacher_id))
    if not profile:
        profile = SupportTeacherProfile.objects.select_related('user').first()
        if not profile:
            return HttpResponseForbidden('No support teacher profile exists yet.')

    now_value = timezone.now()
    pending_requests = list(
        SupportLessonBooking.objects.filter(
            teacher=profile,
            status=SupportLessonBooking.STATUS_REQUESTED,
        ).select_related('student', 'lesson_title', 'lesson_topic').order_by('lesson_topic__name', 'created_at')
    )
    pending_by_topic = {}
    for booking in pending_requests:
        key = booking.lesson_topic_id or f'legacy-{booking.topic}'
        row = pending_by_topic.setdefault(key, {
            'lesson_topic': booking.lesson_topic,
            'title': booking.display_title,
            'topic': booking.display_topic,
            'bookings': [],
        })
        row['bookings'].append(booking)
    pending_groups = list(pending_by_topic.values())
    for row in pending_groups:
        row['count'] = len(row['bookings'])
        row['oldest_created_at'] = min(booking.created_at for booking in row['bookings'])
    # Demand first, then oldest request. This gives the teacher a sensible
    # recommendation for the next class without removing teacher control.
    pending_groups.sort(key=lambda row: (-row['count'], row['oldest_created_at']))

    upcoming_sessions = list(
        SupportLessonSession.objects.filter(
            teacher=profile,
            status=SupportLessonSession.STATUS_SCHEDULED,
            end_at__gte=now_value - timedelta(hours=3),
        )
        .select_related('lesson_topic', 'lesson_topic__title')
        .prefetch_related('bookings__student')
        .order_by('start_at')
    )
    history_sessions = list(
        SupportLessonSession.objects.filter(teacher=profile)
        .exclude(status=SupportLessonSession.STATUS_SCHEDULED)
        .select_related('lesson_topic', 'lesson_topic__title')
        .prefetch_related('bookings__student')
        .order_by('-start_at')[:30]
    )
    legacy_bookings = list(
        SupportLessonBooking.objects.filter(
            teacher=profile,
            session__isnull=True,
            status=SupportLessonBooking.STATUS_SCHEDULED,
            start_at__isnull=False,
        ).select_related('student').order_by('start_at')[:30]
    )
    available_slots = _build_support_teacher_slots(
        profile,
        days=14,
        include_unavailable=False,
        respect_notice=False,
    )
    recommended_group = next(
        (row for row in pending_groups if row.get('lesson_topic') is not None),
        None,
    )
    recommended_slot = available_slots[0] if available_slots else None
    reviews = profile.reviews.select_related(
        'student', 'booking', 'booking__lesson_topic'
    ).order_by('-created_at')[:30]

    return render(request, 'sat/support_teacher_planner.html', {
        'teacher': profile,
        'pending_groups': pending_groups,
        'pending_request_count': len(pending_requests),
        'upcoming_sessions': upcoming_sessions,
        'history_sessions': history_sessions,
        'legacy_bookings': legacy_bookings,
        'slot_groups': _group_support_slots(available_slots),
        'recommended_group': recommended_group,
        'recommended_slot': recommended_slot,
        'lesson_titles': _active_support_titles(),
        'reviews': reviews,
        'today_session_count': sum(1 for s in upcoming_sessions if timezone.localdate(s.start_at) == timezone.localdate()),
        'completed_count': SupportLessonBooking.objects.filter(
            teacher=profile,
            status=SupportLessonBooking.STATUS_COMPLETED,
        ).count(),
        'average_rating': profile.average_rating,
        'is_admin': is_admin,
        'is_own_profile': request.user == profile.user,
        'availabilities': profile.availabilities.order_by('day_of_week', 'start_time'),
        'availability_form': SupportTeacherSelfAvailabilityForm(initial={'is_active': True}) if request.user == profile.user else None,
        'teacher_choices': SupportTeacherProfile.objects.filter(user__groups__name__iexact='Support Teacher').select_related('user').distinct().order_by('sort_order', 'display_name') if is_admin else [],
        'timezone_name': str(timezone.get_current_timezone()),
    })


@login_required(login_url='/login/')
def manager_dashboard(request):
    if not (_support_teacher_admin_allowed(request.user) or is_manager(request.user)):
        return HttpResponseForbidden('Manager access required.')

    now_value = timezone.now()
    classroom_teachers = (
        User.objects.filter(
            owned_classrooms__is_active=True,
            groups__name__iexact='Teacher',
        ).distinct()
        .annotate(
            active_classrooms_count=Count(
                'owned_classrooms',
                filter=Q(owned_classrooms__is_active=True),
                distinct=True,
            ),
            approved_students_count=Count(
                'owned_classrooms__memberships__user',
                filter=Q(
                    owned_classrooms__is_active=True,
                    owned_classrooms__memberships__role='student',
                    owned_classrooms__memberships__status='approved',
                ),
                distinct=True,
            ),
            pending_students_count=Count(
                'owned_classrooms__memberships__user',
                filter=Q(
                    owned_classrooms__is_active=True,
                    owned_classrooms__memberships__role='student',
                    owned_classrooms__memberships__status='pending',
                ),
                distinct=True,
            ),
        )
        .order_by('-approved_students_count', 'first_name', 'username')
    )

    support_teachers = (
        SupportTeacherProfile.objects.filter(
            user__groups__name__iexact='Support Teacher',
        ).select_related('user').distinct()
        .annotate(
            assigned_students_count=Count(
                'bookings__student',
                filter=~Q(bookings__status=SupportLessonBooking.STATUS_CANCELLED),
                distinct=True,
            ),
            waiting_requests_count=Count(
                'bookings',
                filter=Q(bookings__status=SupportLessonBooking.STATUS_REQUESTED),
                distinct=True,
            ),
            upcoming_students_count=Count(
                'bookings__student',
                filter=Q(
                    bookings__status=SupportLessonBooking.STATUS_SCHEDULED,
                    bookings__end_at__gte=now_value,
                ),
                distinct=True,
            ),
            completed_session_count=Count(
                'sessions',
                filter=Q(sessions__status=SupportLessonSession.STATUS_COMPLETED),
                distinct=True,
            ),
            legacy_completed_booking_count=Count(
                'bookings',
                filter=Q(
                    bookings__status=SupportLessonBooking.STATUS_COMPLETED,
                    bookings__session__isnull=True,
                ),
                distinct=True,
            ),
            manager_avg_rating=Avg(
                'reviews__rating',
                filter=Q(reviews__booking__status=SupportLessonBooking.STATUS_COMPLETED),
            ),
            manager_reviews_count=Count(
                'reviews',
                filter=Q(reviews__booking__status=SupportLessonBooking.STATUS_COMPLETED),
                distinct=True,
            ),
        )
        .order_by('sort_order', 'display_name', 'user__username')
    )
    for teacher in support_teachers:
        teacher.manager_rating = round(float(teacher.manager_avg_rating), 1) if teacher.manager_avg_rating is not None else None
        teacher.manager_completed_classes = (
            int(teacher.completed_session_count or 0)
            + int(teacher.legacy_completed_booking_count or 0)
        )

    recent_reviews = list(
        SupportTeacherReview.objects.select_related(
            'teacher', 'teacher__user', 'student', 'booking', 'booking__lesson_topic'
        ).filter(booking__status=SupportLessonBooking.STATUS_COMPLETED).order_by('-created_at')[:40]
    )
    upcoming_sessions = list(
        SupportLessonSession.objects.filter(
            status=SupportLessonSession.STATUS_SCHEDULED,
            end_at__gte=now_value,
        ).select_related('teacher', 'lesson_topic', 'lesson_topic__title').annotate(
            display_student_count=Count(
                'bookings',
                filter=~Q(bookings__status=SupportLessonBooking.STATUS_CANCELLED),
            )
        ).order_by('start_at')[:30]
    )

    total_students = ClassroomMembership.objects.filter(
        role='student', status='approved', classroom__is_active=True
    ).values('user_id').distinct().count()
    total_support_students = SupportLessonBooking.objects.exclude(
        status=SupportLessonBooking.STATUS_CANCELLED
    ).values('student_id').distinct().count()

    # V61 real unique authenticated visitors, rather than login counts.
    from apps.ratings.models import UserActivityDay
    usage_today = timezone.localdate()
    def active_unique(days):
        return UserActivityDay.objects.filter(
            date__gte=usage_today - timedelta(days=days - 1), date__lte=usage_today,
        ).values('user_id').distinct().count()

    previous_month_end = usage_today.replace(day=1) - timedelta(days=1)
    active_prev_month = UserActivityDay.objects.filter(
        date__gte=previous_month_end.replace(day=1), date__lte=previous_month_end,
    ).values('user_id').distinct().count()
    return render(request, 'sat/manager_dashboard.html', {
        'active_users_previous_month': active_prev_month,
        'active_users_today': active_unique(1),
        'active_users_15days': active_unique(15),
        'active_users_30days': active_unique(30),
        'classroom_teachers': classroom_teachers,
        'support_teachers': support_teachers,
        'recent_reviews': recent_reviews,
        'upcoming_sessions': upcoming_sessions,
        'total_classroom_teachers': classroom_teachers.count(),
        'total_students': total_students,
        'total_support_teachers': support_teachers.count(),
        'total_support_students': total_support_students,
        'waiting_requests_total': SupportLessonBooking.objects.filter(status=SupportLessonBooking.STATUS_REQUESTED).count(),
        'timezone_name': str(timezone.get_current_timezone()),
    })


@login_required(login_url='/login/')
def manager_teacher_detail(request, teacher_id):
    if not (_support_teacher_admin_allowed(request.user) or is_manager(request.user)):
        return HttpResponseForbidden('Manager access required.')

    teacher = get_object_or_404(User, pk=teacher_id)
    classrooms = list(
        Classroom.objects.filter(teacher=teacher)
        .annotate(
            approved_students_count=Count(
                'memberships__user',
                filter=Q(memberships__role='student', memberships__status='approved'),
                distinct=True,
            ),
            pending_students_count=Count(
                'memberships__user',
                filter=Q(memberships__role='student', memberships__status='pending'),
                distinct=True,
            ),
        )
        .order_by('-is_active', '-created_at')
    )

    memberships = list(
        ClassroomMembership.objects.filter(
            classroom__teacher=teacher,
            role='student',
            status='approved',
        )
        .select_related('user', 'classroom')
        .order_by('classroom__name', 'user__first_name', 'user__username')
    )
    students_by_classroom = defaultdict(list)
    unique_student_ids = set()
    for membership in memberships:
        students_by_classroom[membership.classroom_id].append(membership)
        unique_student_ids.add(membership.user_id)

    for classroom in classrooms:
        classroom.manager_students = students_by_classroom.get(classroom.id, [])

    return render(request, 'sat/manager_teacher_detail.html', {
        'teacher': teacher,
        'classrooms': classrooms,
        'total_classrooms': len(classrooms),
        'active_classrooms': sum(1 for classroom in classrooms if classroom.is_active),
        'unique_students_count': len(unique_student_ids),
        'pending_joins_count': sum(int(classroom.pending_students_count or 0) for classroom in classrooms),
    })


@login_required(login_url='/login/')
def manager_classroom_detail(request, classroom_id):
    if not (_support_teacher_admin_allowed(request.user) or is_manager(request.user)):
        return HttpResponseForbidden('Manager access required.')

    classroom = get_object_or_404(Classroom.objects.select_related('teacher'), pk=classroom_id)
    approved_students = list(
        ClassroomMembership.objects.filter(
            classroom=classroom,
            role='student',
            status='approved',
        )
        .select_related('user')
        .order_by('user__first_name', 'user__last_name', 'user__username')
    )
    pending_students = list(
        ClassroomMembership.objects.filter(
            classroom=classroom,
            role='student',
            status='pending',
        )
        .select_related('user')
        .order_by('requested_at')
    )

    return render(request, 'sat/manager_classroom_detail.html', {
        'classroom': classroom,
        'teacher': classroom.teacher,
        'approved_students': approved_students,
        'pending_students': pending_students,
        'approved_students_count': len(approved_students),
        'pending_students_count': len(pending_students),
    })


def is_teacher(user):
    # Django Groups are authoritative. Classroom ownership alone must never
    # grant teacher privileges; removing the Teacher group revokes access now.
    return role_is_teacher(user)


def generate_6_digit_code():
    return f"{random.randint(0, 999999):06d}"


def generate_unique_classroom_code(max_attempts=40):
    """Return a likely-unused six digit code.

    The database unique constraint remains the final authority; callers that
    persist the code must still retry IntegrityError because another worker can
    win the race between this lookup and INSERT/UPDATE.
    """
    for _ in range(max_attempts):
        code = generate_6_digit_code()
        if not ClassroomJoinCode.objects.filter(code=code).exists():
            return code
    raise RuntimeError("Could not allocate a classroom join code.")


def _cache_get_fail_open(key, default=0):
    try:
        return cache.get(key, default)
    except Exception as exc:
        logger.warning("Classroom cache read failed; continuing without cache enforcement: %s", type(exc).__name__)
        return default


def _cache_set_fail_open(key, value, timeout):
    try:
        cache.set(key, value, timeout=timeout)
        return True
    except Exception as exc:
        logger.warning("Classroom cache write failed; continuing without cache enforcement: %s", type(exc).__name__)
        return False


def _cache_add_fail_open(key, value, timeout):
    try:
        return cache.add(key, value, timeout=timeout)
    except Exception as exc:
        logger.warning("Classroom cache add failed; continuing without idempotency cache: %s", type(exc).__name__)
        return True


def _teacher_managed_classrooms(user):
    """Canonical queryset for classrooms a Teacher may actually manage."""
    return Classroom.objects.filter(
        Q(teacher=user)
        | Q(memberships__user=user, memberships__role='teacher', memberships__status='approved')
    ).distinct()


def _natural_test_sort_key(value):
    """Human ordering for test names: DAY2 comes before DAY10."""
    name = str(getattr(value, 'name', value) or '').strip()
    parts = re.split(r'(\d+)', name.casefold())
    return tuple(int(part) if part.isdigit() else part for part in parts)


def _test_in_active_library(value):
    """Keep the canonical DAY1..DAY60 library while preserving named tests.

    Old databases can still contain DAY61+ rows. Those rows are retained in the
    database for history/backward compatibility, but they must not leak back
    into current teacher/student selectors and progress libraries.
    """
    name = str(getattr(value, 'name', value) or '').strip()
    match = re.fullmatch(r'(?i)day\s*0*(\d+)', name)
    return not match or 1 <= int(match.group(1)) <= 60


def _sorted_tests(queryset, *, only_available=False, limit=None):
    rows = [row for row in list(queryset) if _test_in_active_library(row)]
    if only_available:
        rows = [row for row in rows if row.is_available]
    rows.sort(key=_natural_test_sort_key)
    # DAY1..DAY60 first, followed by explicitly named tests such as Placement.
    day_rows, other_rows = [], []
    for row in rows:
        match = re.fullmatch(r'(?i)day\s*0*(\d+)', str(row.name).strip())
        (day_rows if match else other_rows).append(row)
    rows = day_rows + other_rows
    return rows[:limit] if limit else rows


def _approved_classroom_students(classroom):
    return list(
        ClassroomMembership.objects.filter(
            classroom=classroom,
            role='student',
            status='approved',
        ).select_related('user').order_by('user__first_name', 'user__last_name', 'user__username')
    )


def _homework_target_memberships(assignment, memberships=None):
    memberships = memberships if memberships is not None else _approved_classroom_students(assignment.classroom)
    if assignment.assign_all:
        return list(memberships)
    selected = set(assignment.assigned_students.values_list('pk', flat=True))
    return [membership for membership in memberships if membership.user_id in selected]


def _notify_users(users, *, notice_type, title, message='', url=''):
    """Create deduplicated user notifications without letting notices block writes."""
    user_ids = {getattr(user, 'pk', user) for user in users if getattr(user, 'pk', user)}
    if not user_ids:
        return 0
    try:
        rows = [
            MakonNotification(
                user_id=user_id,
                type=notice_type,
                title=str(title)[:180],
                message=str(message or '')[:500],
                url=str(url or '')[:500],
            )
            for user_id in user_ids
        ]
        MakonNotification.objects.bulk_create(rows)
        return len(rows)
    except Exception:
        logger.exception('Could not create MakonBook notifications')
        return 0


def _notify_classroom_students(classroom, **kwargs):
    return _notify_users(
        [row.user_id for row in _approved_classroom_students(classroom)],
        **kwargs,
    )


def _classroom_teacher_user_ids(classroom):
    ids = {classroom.teacher_id} if classroom.teacher_id else set()
    ids.update(
        ClassroomMembership.objects.filter(
            classroom=classroom,
            role='teacher',
            status='approved',
        ).values_list('user_id', flat=True)
    )
    return ids


def _homework_filters(request, queryset, *, teacher=False):
    query = (request.GET.get('q') or '').strip()
    type_filter = (request.GET.get('type') or '').strip()
    classroom_filter = (request.GET.get('classroom') or '').strip()
    status_filter = (request.GET.get('status') or 'all').strip()
    if query:
        queryset = queryset.filter(
            Q(title__icontains=query)
            | Q(instructions__icontains=query)
            | Q(classroom__name__icontains=query)
            | Q(test__name__icontains=query)
            | Q(vocabulary_unit__title__icontains=query)
        )
    valid_types = {value for value, _label in ClassroomHomeworkAssignment.TYPE_CHOICES}
    if type_filter in valid_types:
        queryset = queryset.filter(assignment_type=type_filter)
    if classroom_filter.isdigit():
        queryset = queryset.filter(classroom_id=int(classroom_filter))
    now_value = timezone.now()
    if status_filter == 'open':
        queryset = queryset.filter(is_active=True).filter(Q(due_at__isnull=True) | Q(due_at__gte=now_value))
    elif status_filter == 'overdue':
        queryset = queryset.filter(is_active=True, due_at__lt=now_value)
    elif status_filter == 'inactive' and teacher:
        queryset = queryset.filter(is_active=False)
    elif status_filter not in {'all', ''}:
        status_filter = 'all'
    return queryset, {
        'query': query,
        'type_filter': type_filter,
        'classroom_filter': classroom_filter,
        'status_filter': status_filter,
    }


def _paginate(request, queryset, *, default=12, allowed=(12, 24, 48, 60, 96)):
    try:
        per_page = int(request.GET.get('per_page') or default)
    except (TypeError, ValueError):
        per_page = default
    if per_page not in allowed:
        per_page = default
    return Paginator(queryset, per_page).get_page(request.GET.get('page') or 1), per_page


def _ensure_support_profile_for_role(user):
    if not getattr(user, 'is_authenticated', False):
        return None
    if not user.groups.filter(name__iexact='Support Teacher').exists():
        return None
    profile, _created = SupportTeacherProfile.objects.get_or_create(
        user=user,
        defaults={'display_name': user.get_full_name() or user.username, 'is_active': True},
    )
    if not profile.is_active:
        return None
    return profile


def _lesson_redirect(classroom, *, edit=True):
    url = reverse('teacher_classroom_root', args=[classroom.id])
    if edit:
        url += '?edit=1#course'
    return redirect(url)


def _lesson_test_auth_key(classroom_id, test_pk):
    # Test uses its name (a string) as the primary key, so the authorization
    # key must preserve arbitrary string PKs instead of coercing them to int.
    return f'{int(classroom_id)}:{str(test_pk)}'


def _authorize_lesson_test_session(request, classroom, test, *, ttl_seconds=14400):
    """Grant a short-lived launch token for an E-class SAT material.

    This deliberately does not mutate persistent Practice Test access. A test
    attached to one unit must not become permanently visible in the student's
    global test library after entering the unit access code once.
    """
    now_ts = int(timezone.now().timestamp())
    bucket = request.session.get('mb_lesson_test_authorizations', {})
    if not isinstance(bucket, dict):
        bucket = {}
    bucket = {str(key): int(expiry) for key, expiry in bucket.items() if str(expiry).isdigit() and int(expiry) > now_ts}
    bucket[_lesson_test_auth_key(classroom.pk, test.pk)] = now_ts + int(ttl_seconds)
    request.session['mb_lesson_test_authorizations'] = bucket
    request.session.modified = True


def _lesson_test_session_authorized(request, classroom, test):
    now_ts = int(timezone.now().timestamp())
    bucket = request.session.get('mb_lesson_test_authorizations', {})
    if not isinstance(bucket, dict):
        return False
    changed = False
    cleaned = {}
    for key, expiry in bucket.items():
        try:
            expiry_int = int(expiry)
        except (TypeError, ValueError):
            changed = True
            continue
        if expiry_int > now_ts:
            cleaned[str(key)] = expiry_int
        else:
            changed = True
    if changed:
        request.session['mb_lesson_test_authorizations'] = cleaned
        request.session.modified = True
    return cleaned.get(_lesson_test_auth_key(classroom.pk, test.pk), 0) > now_ts



def _lesson_test_any_session_authorized(request, test):
    """Allow a canonical /tests/ runner to honor a temporary E-class launch.

    The grant remains session-only and does not make the test visible in the
    student's unified test library.
    """
    now_ts = int(timezone.now().timestamp())
    bucket = request.session.get('mb_lesson_test_authorizations', {})
    if not isinstance(bucket, dict):
        return False
    suffix = f':{str(test.pk)}'
    cleaned = {}
    authorized = False
    changed = False
    for key, expiry in bucket.items():
        try:
            expiry_int = int(expiry)
        except (TypeError, ValueError):
            changed = True
            continue
        if expiry_int <= now_ts:
            changed = True
            continue
        key_text = str(key)
        cleaned[key_text] = expiry_int
        if key_text.endswith(suffix):
            authorized = True
    if changed:
        request.session['mb_lesson_test_authorizations'] = cleaned
        request.session.modified = True
    return authorized


def _course_resource_payload(request, resource=None):
    resource_type = (request.POST.get('resource_type') or ClassroomLessonResource.RESOURCE_FILE).strip()
    valid = {value for value, _label in ClassroomLessonResource.RESOURCE_CHOICES}
    if resource_type not in valid:
        raise ValidationError('Choose a valid material type.')
    title = (request.POST.get('resource_title') or '').strip()[:220]
    if not title:
        raise ValidationError('Material title is required.')
    try:
        order = max(1, int(request.POST.get('resource_order') or (resource.order if resource else 1)))
    except (TypeError, ValueError):
        order = 1
    payload = {
        'title': title,
        'resource_type': resource_type,
        'description': (request.POST.get('description') or '').strip()[:300],
        'url': (request.POST.get('url') or '').strip(),
        'is_visible': request.POST.get('is_visible') == '1',
        'order': order,
        'test': None,
        'vocabulary_unit': None,
        'vocabulary_question_count': 10,
        'vocabulary_quiz_mode': VocabularyQuizAttempt.MODE_MIXED,
        'access_code': '',
        'total_points': 100,
        'score_visibility': ClassroomLessonResource.SCORE_IMMEDIATE,
        'score_visible_at': None,
    }
    if resource_type == ClassroomLessonResource.RESOURCE_TEST:
        test = Test.objects.filter(pk=request.POST.get('test'), is_available=True).first()
        if not test:
            raise ValidationError('Choose an available SAT test.')
        payload['test'] = test
        payload['access_code'] = (request.POST.get('access_code') or '').strip()[:50]
        try:
            payload['total_points'] = max(1, min(int(request.POST.get('total_points') or 100), 10000))
        except (TypeError, ValueError):
            payload['total_points'] = 100
        visibility = (request.POST.get('score_visibility') or ClassroomLessonResource.SCORE_IMMEDIATE).strip()
        if visibility not in {value for value, _label in ClassroomLessonResource.SCORE_VISIBILITY_CHOICES}:
            visibility = ClassroomLessonResource.SCORE_IMMEDIATE
        payload['score_visibility'] = visibility
        payload['score_visible_at'] = _homework_parse_due_at(request.POST.get('score_visible_at'))
        if visibility == ClassroomLessonResource.SCORE_SCHEDULED and not payload['score_visible_at']:
            raise ValidationError('Choose when classroom points become visible.')
    elif resource_type == ClassroomLessonResource.RESOURCE_VOCAB_QUIZ:
        unit = VocabularyUnit.objects.filter(pk=request.POST.get('vocabulary_unit'), is_active=True).first()
        if not unit:
            raise ValidationError('Choose an active vocabulary unit.')
        payload['vocabulary_unit'] = unit
        try:
            payload['vocabulary_question_count'] = max(1, min(int(request.POST.get('vocabulary_question_count') or 10), 100))
        except (TypeError, ValueError):
            payload['vocabulary_question_count'] = 10
        mode = (request.POST.get('vocabulary_quiz_mode') or VocabularyQuizAttempt.MODE_MIXED).strip()
        valid_modes = {value for value, _label in VocabularyQuizAttempt.MODE_CHOICES}
        payload['vocabulary_quiz_mode'] = mode if mode in valid_modes else VocabularyQuizAttempt.MODE_MIXED
    elif resource_type == ClassroomLessonResource.RESOURCE_LINK:
        if not payload['url']:
            raise ValidationError('Add a URL for this material.')
    else:
        if not request.FILES.get('file') and not (resource and resource.file):
            raise ValidationError('Choose or drop a file for this material.')
    return payload


def _handle_classroom_course_action(request, classroom):
    action = (request.POST.get('course_action') or '').strip()
    if not action:
        return False
    if action == 'create_lesson':
        title = (request.POST.get('title') or '').strip()[:220]
        if not title:
            raise ValidationError('Unit title is required.')
        try:
            order = max(1, int(request.POST.get('order') or 1))
        except (TypeError, ValueError):
            order = 1
        while ClassroomLesson.objects.filter(classroom=classroom, order=order).exists():
            order += 1
        lesson = ClassroomLesson.objects.create(
            classroom=classroom,
            title=title,
            summary=(request.POST.get('summary') or '').strip()[:4000],
            order=order,
            is_published=request.POST.get('is_published') == '1',
            created_by=request.user,
        )
        if lesson.is_published:
            _notify_classroom_students(classroom, notice_type=MakonNotification.TYPE_LESSON, title=f'New unit: {lesson.title}', message=classroom.name, url=reverse('student_classroom_home_root', args=[classroom.id]))
        messages.success(request, f'Unit {order} created.')
        return True
    if action in {'edit_lesson', 'toggle_lesson', 'delete_lesson'}:
        lesson = get_object_or_404(ClassroomLesson, pk=request.POST.get('lesson_id'), classroom=classroom)
        if action == 'delete_lesson':
            label = lesson.title
            lesson.delete()
            messages.success(request, f'Unit “{label}” deleted.')
            return True
        if action == 'toggle_lesson':
            lesson.is_published = not lesson.is_published
            lesson.save(update_fields=['is_published', 'updated_at'])
            if lesson.is_published:
                _notify_classroom_students(classroom, notice_type=MakonNotification.TYPE_LESSON, title=f'Unit published: {lesson.title}', message=classroom.name, url=reverse('student_classroom_home_root', args=[classroom.id]))
            messages.success(request, 'Unit visibility updated.')
            return True
        title = (request.POST.get('title') or '').strip()[:220]
        if not title:
            raise ValidationError('Unit title is required.')
        lesson.title = title
        lesson.summary = (request.POST.get('summary') or '').strip()[:4000]
        try:
            requested_order = max(1, int(request.POST.get('order') or lesson.order))
        except (TypeError, ValueError):
            requested_order = lesson.order
        if requested_order != lesson.order and ClassroomLesson.objects.filter(classroom=classroom, order=requested_order).exclude(pk=lesson.pk).exists():
            raise ValidationError(f'Unit {requested_order} already exists.')
        lesson.order = requested_order
        lesson.is_published = request.POST.get('is_published') == '1'
        lesson.save()
        if lesson.is_published:
            _notify_classroom_students(
                classroom,
                notice_type=MakonNotification.TYPE_LESSON,
                title=f'Unit updated: {lesson.title}',
                message=classroom.name,
                url=reverse('student_classroom_home_root', args=[classroom.id]),
            )
        messages.success(request, 'Unit updated.')
        return True
    if action in {'add_resource', 'edit_resource'}:
        lesson = get_object_or_404(ClassroomLesson, pk=request.POST.get('lesson_id'), classroom=classroom)
        resource = None
        if action == 'edit_resource':
            resource = get_object_or_404(ClassroomLessonResource, pk=request.POST.get('resource_id'), lesson=lesson)
        is_new_resource = resource is None
        payload = _course_resource_payload(request, resource=resource)
        if resource is None:
            resource = ClassroomLessonResource(lesson=lesson)
        resource.title = payload['title']
        resource.resource_type = payload['resource_type']
        resource.description = payload['description']
        resource.url = payload['url']
        resource.is_visible = payload['is_visible']
        resource.order = payload['order']
        resource.test = payload['test']
        resource.vocabulary_unit = payload['vocabulary_unit']
        resource.vocabulary_question_count = payload['vocabulary_question_count']
        resource.vocabulary_quiz_mode = payload['vocabulary_quiz_mode']
        resource.access_code = payload['access_code']
        resource.total_points = payload['total_points']
        resource.score_visibility = payload['score_visibility']
        resource.score_visible_at = payload['score_visible_at']
        uploaded = request.FILES.get('file')
        if uploaded:
            if resource.pk and resource.file:
                resource.file.delete(save=False)
            resource.file = uploaded
        if payload['resource_type'] in {ClassroomLessonResource.RESOURCE_LINK, ClassroomLessonResource.RESOURCE_TEST, ClassroomLessonResource.RESOURCE_VOCAB_QUIZ}:
            if resource.file:
                resource.file.delete(save=False)
                resource.file = None
        if payload['resource_type'] != ClassroomLessonResource.RESOURCE_LINK:
            resource.url = ''
        if payload['resource_type'] != ClassroomLessonResource.RESOURCE_TEST:
            resource.test = None
        if payload['resource_type'] != ClassroomLessonResource.RESOURCE_VOCAB_QUIZ:
            resource.vocabulary_unit = None
        resource.full_clean()
        resource.save()
        if resource.is_visible and lesson.is_published:
            _notify_classroom_students(
                classroom,
                notice_type=MakonNotification.TYPE_LESSON,
                title=f'{"New material" if is_new_resource else "Material updated"}: {resource.title}',
                message=f'{classroom.name} · {lesson.title}',
                url=reverse('student_classroom_home_root', args=[classroom.id]),
            )
        messages.success(request, 'Material saved.')
        return True
    if action in {'toggle_resource', 'delete_resource'}:
        resource = get_object_or_404(ClassroomLessonResource, pk=request.POST.get('resource_id'), lesson__classroom=classroom)
        if action == 'delete_resource':
            if resource.file:
                resource.file.delete(save=False)
            resource.delete()
            messages.success(request, 'Material deleted.')
        else:
            resource.is_visible = not resource.is_visible
            resource.save(update_fields=['is_visible'])
            if resource.is_visible and resource.lesson.is_published:
                _notify_classroom_students(
                    classroom,
                    notice_type=MakonNotification.TYPE_LESSON,
                    title=f'Material published: {resource.title}',
                    message=f'{classroom.name} · {resource.lesson.title}',
                    url=reverse('student_classroom_home_root', args=[classroom.id]),
                )
            messages.success(request, 'Material visibility updated.')
        return True
    raise ValidationError('Unknown course editor action.')


def _homework_create_rate_allowed(request, *, limit=10, window_seconds=600):
    now_ts = int(timezone.now().timestamp())
    key = 'mb_homework_create_times'
    recent = [int(ts) for ts in request.session.get(key, []) if now_ts - int(ts) < window_seconds]
    if len(recent) >= limit:
        request.session[key] = recent
        return False
    recent.append(now_ts)
    request.session[key] = recent
    request.session.modified = True
    return True


def _homework_parse_due_at(raw_value):
    due_at = parse_datetime((raw_value or '').strip())
    if due_at and timezone.is_naive(due_at):
        due_at = timezone.make_aware(due_at, timezone.get_current_timezone())
    return due_at


def _homework_attachment_from_request(request):
    """V100: the worksheet of a file homework (None when no new file was sent)."""
    upload = request.FILES.get('attachment')
    if not upload:
        return None
    name = str(upload.name or '').strip()
    extension = name.rsplit('.', 1)[-1].lower() if '.' in name else ''
    if extension not in ClassroomHomeworkAssignment.FILE_EXTENSIONS:
        raise ValidationError('Attach a PDF, Word, Excel, PowerPoint or photo (JPG, PNG, HEIC) file.')
    if upload.size > ClassroomHomeworkAssignment.FILE_MAX_BYTES:
        raise ValidationError('The homework file must be 25 MB or smaller.')
    return upload


def _homework_payload_from_post(request):
    assignment_type = (request.POST.get('assignment_type') or '').strip()
    title = (request.POST.get('title') or '').strip()[:220]
    instructions = (request.POST.get('instructions') or '').strip()[:4000]
    valid_types = {value for value, _label in ClassroomHomeworkAssignment.TYPE_CHOICES}
    if assignment_type not in valid_types or not title:
        raise ValidationError('Choose a homework type and add a title.')
    test = None
    unit = None
    attachment = None
    if assignment_type == ClassroomHomeworkAssignment.TYPE_TEST:
        test = Test.objects.filter(pk=request.POST.get('test'), is_available=True).first()
        if not test:
            raise ValidationError('Choose an available SAT test.')
    elif assignment_type == ClassroomHomeworkAssignment.TYPE_FILE:
        attachment = _homework_attachment_from_request(request)
    else:
        unit = VocabularyUnit.objects.filter(pk=request.POST.get('vocabulary_unit'), is_active=True).first()
        if not unit:
            raise ValidationError('Choose an active vocabulary unit.')
    mode = (request.POST.get('vocabulary_mode') or ClassroomHomeworkAssignment.VOCAB_MEMORY).strip()
    if mode not in {value for value, _label in ClassroomHomeworkAssignment.VOCAB_MODE_CHOICES}:
        mode = ClassroomHomeworkAssignment.VOCAB_MEMORY
    quiz_mode = (request.POST.get('vocabulary_quiz_mode') or VocabularyQuizAttempt.MODE_MIXED).strip()
    if quiz_mode not in {value for value, _label in VocabularyQuizAttempt.MODE_CHOICES}:
        quiz_mode = VocabularyQuizAttempt.MODE_MIXED
    try:
        question_count = max(1, min(int(request.POST.get('question_count') or 10), 100))
    except (TypeError, ValueError):
        question_count = 10
    raw_required_test_mode = request.POST.get('required_test_mode')
    required_test_mode = _normalize_test_run_mode(
        raw_required_test_mode,
        ClassroomHomeworkAssignment.TEST_MODE_FULL,
    )
    valid_hw_integrity = {value for value, _label in ClassroomHomeworkAssignment.INTEGRITY_CHOICES}
    raw_required_integrity = request.POST.get('required_integrity_mode')
    required_integrity_mode = str(raw_required_integrity or '').strip().lower()

    if assignment_type == ClassroomHomeworkAssignment.TYPE_TEST and test:
        # V55.3.2 compatibility:
        # New teacher UI explicitly sends mode + Anti-Cheat and therefore gets
        # strict module validation. Older staff clients/integrations predate
        # these fields; missing values keep the historical behavior:
        # Full Test + Anti-Cheat Off, without rejecting an assignment merely
        # because the test content has not been populated yet.
        legacy_policy_payload = (
            raw_required_test_mode in (None, '')
            and raw_required_integrity in (None, '')
        )

        if raw_required_integrity in (None, ''):
            required_integrity_mode = ClassroomHomeworkAssignment.INTEGRITY_OFF
        elif required_integrity_mode not in valid_hw_integrity:
            raise ValidationError('Choose a valid Anti-Cheat level for this SAT homework.')

        if not legacy_policy_payload and not get_test_sequence(test, mode=required_test_mode):
            raise ValidationError('The selected SAT mode has no modules in this test.')
    else:
        required_integrity_mode = ClassroomHomeworkAssignment.INTEGRITY_OFF

    selected_ids = {int(value) for value in request.POST.getlist('students') if str(value).isdigit()}
    assign_all = request.POST.get('assign_all') == '1' or not selected_ids
    return {
        'title': title,
        'instructions': instructions,
        'assignment_type': assignment_type,
        'test': test,
        'required_test_mode': required_test_mode,
        'required_integrity_mode': required_integrity_mode,
        'vocabulary_unit': unit,
        'vocabulary_mode': mode,
        'vocabulary_quiz_mode': quiz_mode,
        'question_count': question_count,
        'attachment': attachment,
        'assign_all': assign_all,
        'selected_ids': selected_ids,
        'due_at': _homework_parse_due_at(request.POST.get('due_at')),
        'is_active': request.POST.get('is_active', '1') == '1',
    }


def _sync_homework_test_access(assignment, memberships):
    if assignment.assignment_type != ClassroomHomeworkAssignment.TYPE_TEST or not assignment.test_id:
        return
    for membership in _homework_target_memberships(assignment, memberships):
        StudentSectionAccess.objects.update_or_create(
            membership=membership,
            section='practice_tests',
            defaults={'has_access': True},
        )
        StudentPracticeTestAccess.objects.update_or_create(
            membership=membership,
            test=assignment.test,
            defaults={'has_access': True},
        )


def _save_homework_assignment(request, classroom, *, assignment=None):
    payload = _homework_payload_from_post(request)

    # V55.3.1 compatibility for the compact/legacy edit clients:
    # if the new SAT requirement fields are absent while editing, preserve the
    # assignment's current policy instead of silently resetting it.
    if assignment is not None and assignment.assignment_type == ClassroomHomeworkAssignment.TYPE_TEST:
        if 'required_test_mode' not in request.POST:
            payload['required_test_mode'] = assignment.required_test_mode
        if 'required_integrity_mode' not in request.POST:
            payload['required_integrity_mode'] = assignment.required_integrity_mode

    memberships = _approved_classroom_students(classroom)
    is_new = assignment is None
    # The compact edit modal intentionally does not expose the audience picker.
    # Preserve the original audience instead of silently broadening a targeted
    # assignment to the whole classroom when a teacher edits title/due date.
    if assignment is not None and request.POST.get('preserve_targets') == '1':
        payload['assign_all'] = assignment.assign_all
        payload['selected_ids'] = set(assignment.assigned_students.values_list('id', flat=True))
    upload = payload.get('attachment')
    if payload['assignment_type'] == ClassroomHomeworkAssignment.TYPE_FILE and not upload and (is_new or not assignment.attachment):
        raise ValidationError('Attach a file for this homework.')
    with transaction.atomic():
        if is_new:
            assignment = ClassroomHomeworkAssignment.objects.create(
                classroom=classroom,
                created_by=request.user,
                title=payload['title'],
                instructions=payload['instructions'],
                assignment_type=payload['assignment_type'],
                test=payload['test'],
                required_test_mode=payload['required_test_mode'],
                required_integrity_mode=payload['required_integrity_mode'],
                vocabulary_unit=payload['vocabulary_unit'],
                vocabulary_mode=payload['vocabulary_mode'],
                vocabulary_quiz_mode=payload['vocabulary_quiz_mode'],
                question_count=payload['question_count'],
                attachment=upload,
                attachment_name=(upload.name[:255] if upload else ''),
                assign_all=payload['assign_all'],
                due_at=payload['due_at'],
                is_active=True,
            )
        else:
            assignment.title = payload['title']
            assignment.instructions = payload['instructions']
            assignment.assignment_type = payload['assignment_type']
            assignment.test = payload['test']
            assignment.required_test_mode = payload['required_test_mode']
            assignment.required_integrity_mode = payload['required_integrity_mode']
            assignment.vocabulary_unit = payload['vocabulary_unit']
            assignment.vocabulary_mode = payload['vocabulary_mode']
            assignment.vocabulary_quiz_mode = payload['vocabulary_quiz_mode']
            assignment.question_count = payload['question_count']
            if upload:
                assignment.attachment = upload
                assignment.attachment_name = upload.name[:255]
            assignment.assign_all = payload['assign_all']
            assignment.due_at = payload['due_at']
            assignment.is_active = payload['is_active']
            assignment.full_clean()
            assignment.save()
        if payload['assign_all']:
            assignment.assigned_students.clear()
        else:
            assignment.assigned_students.set([row.user for row in memberships if row.user_id in payload['selected_ids']])
        _sync_homework_test_access(assignment, memberships)
    targets = [row.user_id for row in _homework_target_memberships(assignment, memberships)]
    action_label = 'New homework' if is_new else 'Homework updated'
    _notify_users(
        targets,
        notice_type=MakonNotification.TYPE_HOMEWORK,
        title=f'{action_label}: {assignment.title}',
        message=f'{classroom.name}' + (f' · due {timezone.localtime(assignment.due_at):%d %b, %H:%M}' if assignment.due_at else ''),
        url=reverse('student_homework_root'),
    )
    return assignment


@login_required(login_url='/login/')
def teacher_dashboard(request):
    if not is_teacher(request.user):
        return HttpResponseForbidden('Only teachers can access the teacher workspace.')
    classrooms = list(
        _teacher_managed_classrooms(request.user).annotate(
            approved_students_count=Count('memberships', filter=Q(memberships__role='student', memberships__status='approved'), distinct=True),
            pending_students_count=Count('memberships', filter=Q(memberships__role='student', memberships__status='pending'), distinct=True),
            lessons_count=Count('lessons', distinct=True),
            homework_count=Count('homework_assignments', filter=Q(homework_assignments__is_active=True), distinct=True),
        ).order_by('-is_active', '-created_at')
    )
    return render(request, 'sat/teacher_dashboard_v528.html', {
        'classrooms': classrooms[:6],
        'stats': {
            'classrooms': len(classrooms),
            'students': sum(int(x.approved_students_count or 0) for x in classrooms),
            'pending': sum(int(x.pending_students_count or 0) for x in classrooms),
            'lessons': sum(int(x.lessons_count or 0) for x in classrooms),
        },
    })


@login_required(login_url='/login/')
def teacher_homework_hub(request):
    wants_json = (
        request.headers.get('X-Requested-With') == 'XMLHttpRequest'
        or 'application/json' in (request.headers.get('Accept') or '')
    )
    if not is_teacher(request.user):
        if wants_json:
            return JsonResponse({'ok': False, 'error': 'Teacher access required.'}, status=403)
        return HttpResponseForbidden('Only teachers can manage homework.')
    classrooms = list(_teacher_managed_classrooms(request.user).filter(is_active=True).order_by('name'))
    classroom_ids = [c.id for c in classrooms]

    if request.method == 'POST':
        action = (request.POST.get('action') or 'create').strip()
        classroom_qs = _teacher_managed_classrooms(request.user)

        # Delete is intentionally resolved by assignment id first.  The browser
        # does not need to send (or keep in sync) a classroom id just to remove
        # an assignment.  This also gives the legacy /teacher/homework/ endpoint
        # a reliable JSON fallback if the dedicated delete URL is stale/missing.
        if action == 'delete':
            assignment_id_raw = (request.POST.get('assignment_id') or '').strip()
            if not assignment_id_raw.isdigit():
                if wants_json:
                    return JsonResponse({'ok': False, 'error': 'Invalid homework id.'}, status=400)
                messages.error(request, 'Homework item not found.')
                return redirect('teacher_homework_root')
            assignment_id_value = int(assignment_id_raw)
            assignment = (
                ClassroomHomeworkAssignment.objects
                .filter(
                    pk=assignment_id_value,
                    classroom_id__in=classroom_qs.values('pk'),
                )
                .first()
            )
            if assignment is None:
                if wants_json:
                    return JsonResponse({'ok': False, 'error': 'Homework item not found or already deleted.'}, status=404)
                messages.error(request, 'Homework item not found or already deleted.')
                return redirect('teacher_homework_root')
            title = assignment.title
            assignment_id = assignment.pk
            assignment.delete()
            message = f'Homework “{title}” deleted.'
            if wants_json:
                return JsonResponse({'ok': True, 'assignment_id': assignment_id, 'message': message})
            messages.success(request, message)
            return redirect('teacher_homework_root')

        classroom_id = (request.POST.get('classroom') or '').strip()
        classroom = None
        if classroom_id:
            if not classroom_id.isdigit():
                if wants_json:
                    return JsonResponse({'ok': False, 'error': 'Invalid classroom id.'}, status=400)
                messages.error(request, 'Invalid classroom selection.')
                return redirect('teacher_homework_root')
            classroom = classroom_qs.filter(pk=int(classroom_id)).first()
            if classroom is None:
                raise Http404('Classroom not found.')
        if classroom is None:
            messages.error(request, 'Choose a classroom first.')
            return redirect('teacher_homework_root')
        assignment = None
        if action == 'edit':
            assignment = get_object_or_404(ClassroomHomeworkAssignment, pk=_id_or_none(request.POST.get('assignment_id')), classroom=classroom)
        else:
            token = (request.POST.get('submission_token') or '').strip()
            if token and not _cache_add_fail_open(f'homework-submit:{request.user.pk}:{token}', 1, timeout=600):
                messages.info(request, 'That homework was already submitted.')
                return redirect('teacher_homework_root')
            if not _homework_create_rate_allowed(request):
                messages.error(request, 'Homework creation limit reached. You can create up to 10 assignments every 10 minutes.')
                return redirect('teacher_homework_root')
        try:
            saved = _save_homework_assignment(request, classroom, assignment=assignment)
        except (ValidationError, ValueError) as exc:
            message = exc.message if hasattr(exc, 'message') else str(exc)
            messages.error(request, message)
            return redirect('teacher_homework_root')
        messages.success(request, f'Homework “{saved.title}” {"updated" if assignment else "assigned"}.')
        return redirect('teacher_homework_root')

    assignments = ClassroomHomeworkAssignment.objects.filter(classroom_id__in=classroom_ids).select_related('classroom', 'test', 'vocabulary_unit').prefetch_related('assigned_students').order_by('-created_at')
    assignments, filter_state = _homework_filters(request, assignments, teacher=True)
    assignment_page, per_page = _paginate(request, assignments, default=12)
    tests = _sorted_tests(Test.objects.filter(is_available=True, test_type=Test.TYPE_REGULAR).distinct(), only_available=True)
    return render(request, 'sat/teacher_homework_hub_v528.html', {
        'classrooms': classrooms,
        'assignment_page': assignment_page,
        'assignments': assignment_page.object_list,
        'tests': tests,
        'vocabulary_units': VocabularyUnit.objects.filter(is_active=True).order_by('order', 'id'),
        'vocabulary_modes': ClassroomHomeworkAssignment.VOCAB_MODE_CHOICES,
        'vocabulary_quiz_modes': VocabularyQuizAttempt.MODE_CHOICES,
        'homework_types': ClassroomHomeworkAssignment.TYPE_CHOICES,
        'homework_test_modes': ClassroomHomeworkAssignment.TEST_MODE_CHOICES,
        'homework_integrity_modes': ClassroomHomeworkAssignment.INTEGRITY_CHOICES,
        'per_page': per_page,
        'submission_token': uuid.uuid4().hex,
        'now_value': timezone.now(),
        **filter_state,
    })


@login_required(login_url='/login/')
def teacher_practice_tests(request):
    if not is_teacher(request.user):
        return HttpResponseForbidden('Teacher access required.')
    return _staff_practice_library(request)


@login_required(login_url='/login/')
def manager_practice_tests(request):
    if not role_is_manager(request.user):
        return HttpResponseForbidden('Manager access required.')
    return _staff_practice_library(request)


@login_required(login_url='/login/')
def support_teacher_practice_tests(request):
    if not is_support_teacher(request.user):
        return HttpResponseForbidden('Support teacher access required.')
    return _staff_practice_library(request)


@login_required(login_url='/login/')
def admin_practice_tests(request):
    if not role_is_platform_admin(request.user):
        return HttpResponseForbidden('Admin access required.')
    return _staff_practice_library(request)


def _staff_practice_library(request):
    """V78: the same staff library page for teachers, managers, support teachers and admins."""
    tests = _sorted_tests(Test.objects.filter(is_available=True, test_type=Test.TYPE_REGULAR).distinct(), only_available=True)
    # The page template lists available_tests / in_progress_tests /
    # history_attempts (V55); build them the same way /tests/ does.
    workspace = _build_unified_tests_stage2(request.user, tests)
    _decorate_pretest_config_metadata_batch(workspace['available_tests'], request.user, classroom=None)
    history = workspace['history_attempts']
    scores = [item['score'] for item in history if item['score'] is not None]
    return render(request, 'sat/practice_tests.html', {
        **workspace,
        'student_workspace_base_template': 'sat/staff_workspace.html',
        'is_teacher_view': True,
        'practice_summary': {
            'available': len(workspace['available_tests']),
            'in_progress': len(workspace['in_progress_tests']),
            'history': len(history),
            'best_score': max(scores) if scores else None,
            'active': len(workspace['available_tests']),
            'past': len(history),
            'resumable': len(workspace['in_progress_tests']),
        },
        'show_lessons': False,
        'unified_tests': True,
        'attempt_history_v55': True,
    })


@login_required(login_url='/login/')
def teacher_lessons_hub(request):
    if not is_teacher(request.user): return HttpResponseForbidden('Teacher access required.')
    classrooms = list(_teacher_managed_classrooms(request.user).annotate(lessons_count=Count('lessons', distinct=True)).order_by('-is_active','name'))
    return render(request, 'sat/teacher_lessons_hub_v528.html', {'classrooms': classrooms})


@login_required(login_url='/login/')
def teacher_progress_hub(request):
    if not is_teacher(request.user): return HttpResponseForbidden('Teacher access required.')
    classrooms = list(_teacher_managed_classrooms(request.user).annotate(student_count=Count('memberships', filter=Q(memberships__role='student', memberships__status='approved'), distinct=True)).order_by('-is_active','name'))
    return render(request, 'sat/teacher_progress_hub_v528.html', {'classrooms': classrooms})


@login_required(login_url='/login/')
def teacher_assessments_hub(request):
    if not is_teacher(request.user): return HttpResponseForbidden('Teacher access required.')
    classrooms = list(_teacher_managed_classrooms(request.user).annotate(student_count=Count('memberships', filter=Q(memberships__role='student', memberships__status='approved'), distinct=True)).order_by('-is_active','name'))
    from apps.ratings.assessment_policy import today_assessment_state
    for classroom in classrooms:
        _, classroom.assessment_open_today, classroom.assessment_due_today = today_assessment_state(classroom, request.user)
    return render(request, 'sat/teacher_assessments_hub_v528.html', {'classrooms': classrooms})


@login_required(login_url='/login/')
def teacher_access_hub(request):
    if not is_teacher(request.user):
        return HttpResponseForbidden('Teacher access required.')
    classrooms = list(
        _teacher_managed_classrooms(request.user)
        .annotate(student_count=Count('memberships', filter=Q(memberships__role='student', memberships__status='approved'), distinct=True))
        .order_by('-is_active', 'name')
    )
    tests = _sorted_tests(Test.objects.filter(is_available=True, test_type=Test.TYPE_REGULAR).distinct(), only_available=True)
    all_test_ids = {str(test.pk) for test in tests}
    ap_events = []
    if APExamEvent is not None:
        ap_events = list(APExamEvent.objects.select_related('exam', 'exam__ap_class').filter(is_public=True).order_by('-created_at'))

    for classroom in classrooms:
        options = get_classroom_manageable_sections(classroom)
        saved = {
            row.section: row.has_access
            for row in ClassroomSectionAccessPolicy.objects.filter(classroom=classroom)
        }
        if not saved:
            memberships = _approved_classroom_students(classroom)
            counts = {item['key']: 0 for item in options}
            for membership in memberships:
                amap = get_membership_section_access_map(membership)
                for key in counts:
                    counts[key] += int(bool(amap.get(key)))
            total = len(memberships)
            saved = {key: bool(total and counts[key] > total / 2) for key in counts}
        classroom.access_section_rows = [
            {'key': item['key'], 'label': item['label'], 'checked': bool(saved.get(item['key'], False))}
            for item in options
        ]
        policy = ClassroomPracticeTestAccessPolicy.objects.filter(classroom=classroom).prefetch_related('selected_tests').first()
        if policy:
            classroom.access_practice_mode = policy.access_mode
            classroom.access_selected_test_ids = all_test_ids if policy.access_mode == ClassroomPracticeTestAccessPolicy.ACCESS_MODE_ALL else {str(pk) for pk in policy.selected_tests.values_list('pk', flat=True)}
        else:
            classroom.access_practice_mode = ClassroomPracticeTestAccessPolicy.ACCESS_MODE_SELECTED
            classroom.access_selected_test_ids = set()
        classroom.access_test_rows = [
            {'test': test, 'checked': str(test.pk) in classroom.access_selected_test_ids}
            for test in tests
        ]
        classroom.access_selected_ap_ids = set()
        if classroom.is_ap_classroom and APExamEvent is not None:
            classroom.access_selected_ap_ids = {str(pk) for pk in classroom.ap_exam_events.values_list('pk', flat=True)}
        classroom.access_ap_rows = [
            {'event': event, 'checked': str(event.pk) in classroom.access_selected_ap_ids}
            for event in ap_events
        ]

    return render(request, 'sat/teacher_access_hub_v528.html', {
        'classrooms': classrooms,
        'tests': tests,
        'ap_events': ap_events,
        'sat_classroom_type': Classroom.CLASSROOM_TYPE_SAT,
        'ap_classroom_type': Classroom.CLASSROOM_TYPE_AP,
    })


@login_required(login_url='/login/')
def manager_teacher_list(request):
    if not (_support_teacher_admin_allowed(request.user) or is_manager(request.user)):
        return HttpResponseForbidden('Manager access required.')
    query = (request.GET.get('q') or '').strip()
    teachers = User.objects.filter(groups__name__iexact='Teacher').distinct().annotate(
        active_classrooms_count=Count('owned_classrooms', filter=Q(owned_classrooms__is_active=True), distinct=True),
        approved_students_count=Count('owned_classrooms__memberships__user', filter=Q(owned_classrooms__is_active=True, owned_classrooms__memberships__role='student', owned_classrooms__memberships__status='approved'), distinct=True),
    )
    if query:
        teachers = teachers.filter(Q(first_name__icontains=query) | Q(last_name__icontains=query) | Q(username__icontains=query) | Q(email__icontains=query))
    teachers = teachers.order_by('first_name', 'last_name', 'username')
    return render(request, 'sat/manager_teachers_v528.html', {'teachers': teachers, 'query': query})


@login_required(login_url='/login/')
def manager_support_teacher_list(request):
    if not (_support_teacher_admin_allowed(request.user) or is_manager(request.user)):
        return HttpResponseForbidden('Manager access required.')
    query = (request.GET.get('q') or '').strip()
    teachers = SupportTeacherProfile.objects.filter(user__groups__name__iexact='Support Teacher').select_related('user').distinct()
    if query:
        teachers = teachers.filter(
            Q(display_name__icontains=query)
            | Q(user__first_name__icontains=query)
            | Q(user__last_name__icontains=query)
            | Q(user__username__icontains=query)
            | Q(user__email__icontains=query)
            | Q(subjects__icontains=query)
        )
    teachers = teachers.order_by('sort_order', 'display_name', 'user__first_name')
    return render(request, 'sat/manager_support_teachers_v528.html', {'support_teachers': teachers, 'query': query})


@login_required(login_url='/login/')
def support_teacher_dashboard(request):
    profile = authoritative_support_teacher_profile(request.user) or _ensure_support_profile_for_role(request.user)
    if not profile:
        return HttpResponseForbidden('Support Teacher access required.')
    now_value = timezone.now()
    waiting = SupportLessonBooking.objects.filter(teacher=profile, status=SupportLessonBooking.STATUS_REQUESTED).order_by('created_at')
    upcoming = SupportLessonBooking.objects.filter(teacher=profile, status=SupportLessonBooking.STATUS_SCHEDULED, end_at__gte=now_value).select_related('student').order_by('start_at')
    return render(request, 'sat/support_teacher_dashboard_v528.html', {
        'teacher': profile,
        'waiting_count': waiting.count(),
        'upcoming_count': upcoming.count(),
        'completed_count': SupportLessonBooking.objects.filter(teacher=profile, status=SupportLessonBooking.STATUS_COMPLETED).count(),
        'waiting_bookings': waiting[:5],
        'upcoming_bookings': upcoming[:5],
    })


@login_required(login_url='/login/')
def teacher_classroom_list(request):
    if not is_teacher(request.user):
        return HttpResponseForbidden("Only teachers can access classroom management.")

    # A classroom can have a primary owner plus additional approved teachers.
    # Secondary teachers must see the classrooms they are explicitly assigned to.
    classrooms = (
        Classroom.objects.filter(
            Q(teacher=request.user)
            | Q(memberships__user=request.user, memberships__role='teacher', memberships__status='approved')
        )
        .distinct()
        .annotate(
            approved_students_count=Count(
                'memberships',
                filter=Q(memberships__role='student', memberships__status='approved'),
                distinct=True,
            ),
            pending_students_count=Count(
                'memberships',
                filter=Q(memberships__role='student', memberships__status='pending'),
                distinct=True,
            ),
            lessons_count=Count('lessons', distinct=True),
            homework_count=Count('homework_assignments', filter=Q(homework_assignments__is_active=True), distinct=True),
        )
        .order_by('-is_active', '-created_at')
    )
    classroom_rows = list(classrooms)

    return render(request, 'sat/teacher_classroom_list.html', {
        'classrooms': classroom_rows,
        'teacher_classroom_stats': {
            'total': len(classroom_rows),
            'active': sum(1 for classroom in classroom_rows if classroom.is_active),
            'students': sum(int(classroom.approved_students_count or 0) for classroom in classroom_rows),
            'pending': sum(int(classroom.pending_students_count or 0) for classroom in classroom_rows),
        },
    })

@login_required(login_url='/login/')
def update_student_practice_test_access(request, classroom_id, user_id):
    classroom = get_object_or_404(Classroom, id=classroom_id)

    if not can_manage_classroom(request.user, classroom):
        return HttpResponseForbidden("You can manage only your own classrooms.")

    membership = get_object_or_404(
        ClassroomMembership,
        classroom=classroom,
        user_id=user_id,
        role='student',
        status='approved'
    )

    tests = _sorted_tests(Test.objects.filter(test_type=Test.TYPE_REGULAR).distinct())

    if request.method == 'POST':
        access_mode = request.POST.get('access_mode', 'all')
        selected_test_names = request.POST.getlist('tests')

        access_map = get_membership_section_access_map(membership)
        if not access_map.get('practice_tests'):
            messages.error(request, "First enable Practice Tests section access for this student.")
            return redirect(
                'update_student_practice_test_access',
                classroom_id=classroom.id,
                user_id=user_id
            )

        StudentPracticeTestAccess.objects.filter(membership=membership).delete()

        if access_mode == 'all':
            selected_tests = tests
        else:
            selected_tests = _sorted_tests(Test.objects.filter(pk__in=selected_test_names, test_type=Test.TYPE_REGULAR).distinct())

        for test in selected_tests:
            StudentPracticeTestAccess.objects.update_or_create(
                membership=membership,
                test=test,
                defaults={'has_access': True}
            )

        messages.success(request, "Student practice test access updated successfully.")
        return redirect('teacher_classroom_root', classroom_id=classroom.id)

    existing_items = StudentPracticeTestAccess.objects.filter(
        membership=membership,
        has_access=True
    )

    selected_test_ids = set(existing_items.values_list('test_id', flat=True))
    access_mode = 'selected' if existing_items.exists() else 'all'

    return render(request, 'sat/update_student_practice_test_access.html', {
        'classroom': classroom,
        'membership': membership,
        'tests': tests,
        'selected_test_ids': selected_test_ids,
        'access_mode': access_mode,
    })

@login_required(login_url='/login/')
def create_classroom(request):
    if not is_teacher(request.user):
        return HttpResponseForbidden("Only teachers can create classrooms.")

    if request.method == 'POST':
        name = request.POST.get('name', '').strip()
        description = request.POST.get('description', '').strip()
        classroom_type = request.POST.get('classroom_type', Classroom.CLASSROOM_TYPE_SAT).strip().lower()
        submission_token = request.POST.get('submission_token', '').strip()

        if classroom_type not in {Classroom.CLASSROOM_TYPE_SAT, Classroom.CLASSROOM_TYPE_AP}:
            messages.error(request, "Choose a valid classroom type.")
            return redirect('create_classroom')

        if not name:
            messages.error(request, "Classroom name is required.")
            return redirect('create_classroom')
        if len(name) > Classroom._meta.get_field('name').max_length:
            messages.error(request, "Classroom name is too long.")
            return redirect('create_classroom')
        if len(description) > 10000:
            messages.error(request, "Description is too long (maximum 10,000 characters).")
            return redirect('create_classroom')

        expected_token = request.session.get('classroom_create_token', '')
        if not submission_token or not expected_token or submission_token != expected_token:
            messages.error(request, "This classroom form is stale or was already submitted. Please try again.")
            return redirect('create_classroom')

        # cache.add is atomic on Redis and LocMemCache. It protects concurrent
        # double-clicks while staying fail-open if Redis itself is unavailable.
        token_key = f"classroom:create:{request.user.pk}:{submission_token}"
        if not _cache_add_fail_open(token_key, 1, timeout=120):
            messages.info(request, "This classroom was already submitted.")
            return redirect('teacher_dashboard_root')

        request.session.pop('classroom_create_token', None)
        try:
            with transaction.atomic():
                classroom = Classroom.objects.create(
                    teacher=request.user,
                    name=name,
                    description=description,
                    classroom_type=classroom_type,
                    is_active=True,
                )
                ClassroomMembership.objects.update_or_create(
                    classroom=classroom,
                    user=request.user,
                    defaults={
                        'role': 'teacher',
                        'status': 'approved',
                        'approved_at': timezone.now(),
                        'left_at': None,
                        'removed_at': None,
                    },
                )
        except Exception:
            logger.exception("Failed to create classroom atomically for user_id=%s", request.user.pk)
            messages.error(request, "Classroom could not be created. No partial classroom was saved.")
            return redirect('create_classroom')

        messages.success(request, f'Classroom "{classroom.name}" created successfully.')
        return redirect('teacher_classroom_root', classroom_id=classroom.id)

    submission_token = uuid.uuid4().hex
    request.session['classroom_create_token'] = submission_token
    return render(request, 'sat/create_classroom.html', {
        'classroom_type_choices': Classroom.CLASSROOM_TYPE_CHOICES,
        'submission_token': submission_token,
    })

@login_required(login_url='/login/')
def teacher_classroom_dashboard(request, classroom_id):
    classroom = get_object_or_404(Classroom, id=classroom_id)
    if not can_manage_classroom(request.user, classroom):
        return HttpResponseForbidden("You can manage only your own classrooms.")

    if request.method == 'POST' and request.POST.get('course_action'):
        try:
            _handle_classroom_course_action(request, classroom)
        except ValidationError as exc:
            messages.error(request, str(exc))
        return _lesson_redirect(classroom, edit=True)

    students = ClassroomMembership.objects.filter(
        classroom=classroom,
        role='student'
    ).exclude(status__in=['left', 'removed']).select_related('user').order_by('-requested_at')
    join_code = getattr(classroom, 'join_code', None)
    lessons = list(
        ClassroomLesson.objects.filter(classroom=classroom)
        .annotate(copy_count=Count('copies', distinct=True))  # V102: how often other classes imported it
        .prefetch_related('resources__test', 'resources__vocabulary_unit')
        .order_by('order', 'created_at')
    )
    for lesson in lessons:
        for resource in lesson.resources.all():
            if resource.test_id:
                resource.question_count = (
                    English_Question.objects.filter(test_id=resource.test_id).count()
                    + Math_Question.objects.filter(test_id=resource.test_id).count()
                )
    student_rows = list(students)
    return render(request, 'sat/teacher_classroom_dashboard.html', {
        'classroom': classroom,
        'students': student_rows,
        'join_code': join_code,
        'lessons': lessons,
        'available_tests': _sorted_tests(Test.objects.filter(is_available=True, test_type=Test.TYPE_REGULAR).distinct(), only_available=True),
        'resource_type_choices': ClassroomLessonResource.RESOURCE_CHOICES,
        'score_visibility_choices': ClassroomLessonResource.SCORE_VISIBILITY_CHOICES,
        'available_vocabulary_units': VocabularyUnit.objects.filter(is_active=True).order_by('order', 'id'),
        'vocabulary_quiz_modes': VocabularyQuizAttempt.MODE_CHOICES,
        'course_edit_mode': request.GET.get('edit') == '1',
        'next_lesson_order': (max([lesson.order for lesson in lessons], default=0) + 1),
        'approved_student_count': sum(1 for row in student_rows if row.status == 'approved'),
        'pending_student_count': sum(1 for row in student_rows if row.status == 'pending'),
    })


@login_required(login_url='/login/')
def teacher_classroom_homework(request, classroom_id):
    classroom = get_object_or_404(Classroom, id=classroom_id)
    if not can_manage_classroom(request.user, classroom):
        return HttpResponseForbidden('You can manage only your own classrooms.')
    students = _approved_classroom_students(classroom)

    if request.method == 'POST':
        action = (request.POST.get('action') or 'create').strip()
        if action == 'delete':
            assignment = get_object_or_404(ClassroomHomeworkAssignment, pk=_id_or_none(request.POST.get('assignment_id')), classroom=classroom)
            title = assignment.title
            assignment.delete()
            messages.success(request, 'Homework assignment removed.')
            return redirect('teacher_classroom_homework_root', classroom_id=classroom.id)
        assignment = None
        if action == 'edit':
            assignment = get_object_or_404(ClassroomHomeworkAssignment, pk=_id_or_none(request.POST.get('assignment_id')), classroom=classroom)
        else:
            token = (request.POST.get('submission_token') or '').strip()
            if token and not _cache_add_fail_open(f'homework-submit:{request.user.pk}:{token}', 1, timeout=600):
                messages.info(request, 'That homework was already submitted.')
                return redirect('teacher_classroom_homework_root', classroom_id=classroom.id)
            if not _homework_create_rate_allowed(request):
                messages.error(request, 'Homework creation limit reached. You can create up to 10 assignments every 10 minutes.')
                return redirect('teacher_classroom_homework_root', classroom_id=classroom.id)
        try:
            saved = _save_homework_assignment(request, classroom, assignment=assignment)
        except (ValidationError, ValueError) as exc:
            messages.error(request, str(exc))
            return redirect('teacher_classroom_homework_root', classroom_id=classroom.id)
        messages.success(request, f'Homework “{saved.title}” {"updated" if assignment else "assigned"}.')
        return redirect('teacher_classroom_homework_root', classroom_id=classroom.id)

    assignments = ClassroomHomeworkAssignment.objects.filter(classroom=classroom).select_related('test', 'vocabulary_unit').prefetch_related('assigned_students').order_by('-created_at')
    assignments, filter_state = _homework_filters(request, assignments, teacher=True)
    assignment_page, per_page = _paginate(request, assignments, default=12)
    return render(request, 'sat/teacher_classroom_homework.html', {
        'classroom': classroom,
        'students': students,
        'tests': _sorted_tests(Test.objects.filter(is_available=True, test_type=Test.TYPE_REGULAR).distinct(), only_available=True),
        'vocabulary_units': VocabularyUnit.objects.filter(is_active=True).order_by('order', 'id'),
        'assignments': assignment_page.object_list,
        'assignment_page': assignment_page,
        'vocabulary_modes': ClassroomHomeworkAssignment.VOCAB_MODE_CHOICES,
        'vocabulary_quiz_modes': VocabularyQuizAttempt.MODE_CHOICES,
        'homework_types': ClassroomHomeworkAssignment.TYPE_CHOICES,
        'homework_test_modes': ClassroomHomeworkAssignment.TEST_MODE_CHOICES,
        'homework_integrity_modes': ClassroomHomeworkAssignment.INTEGRITY_CHOICES,
        'per_page': per_page,
        'submission_token': uuid.uuid4().hex,
        **filter_state,
    })


@login_required(login_url='/login/')
def teacher_classroom_lessons(request, classroom_id):
    classroom = get_object_or_404(Classroom, id=classroom_id)
    if not can_manage_classroom(request.user, classroom):
        return HttpResponseForbidden('You can manage only your own classrooms.')
    # V50.2.10: course authoring lives inside the classroom dashboard. Keep the
    # legacy route as a backwards-compatible deep link, not a second editor.
    return _lesson_redirect(classroom, edit=True)


@login_required(login_url='/login/')
@require_POST
def generate_classroom_join_code(request, classroom_id):
    classroom = get_object_or_404(Classroom, id=classroom_id)

    if not can_manage_classroom(request.user, classroom):
        return HttpResponseForbidden("You can manage only your own classrooms.")
    if not classroom_join_codes_enabled():  # V77: memberships come from Hollihop
        messages.info(request, "Classroom join codes are turned off: students are added from Hollihop groups.")
        return redirect('teacher_classroom_root', classroom_id=classroom.id)
    if not classroom.is_active:
        messages.error(request, "Join codes cannot be generated for an inactive classroom.")
        return redirect('teacher_classroom_root', classroom_id=classroom.id)
    if classroom.hollihop_managed:
        messages.error(request, "Hollihop-managed classrooms receive memberships only from Hollihop.")
        return redirect('teacher_classroom_root', classroom_id=classroom.id)

    for _ in range(40):
        try:
            with transaction.atomic():
                locked = Classroom.objects.select_for_update().get(pk=classroom.pk)
                if not locked.is_active or locked.hollihop_managed:
                    messages.error(request, "This classroom no longer accepts manual join codes.")
                    return redirect('teacher_classroom_dashboard', classroom_id=locked.id)
                obj = ClassroomJoinCode.objects.select_for_update().filter(classroom=locked).first()
                code = generate_6_digit_code()
                expires_at = timezone.now() + timedelta(hours=12)
                if obj:
                    obj.code = code
                    obj.expires_at = expires_at
                    obj.is_active = True
                    obj.save(update_fields=['code', 'expires_at', 'is_active'])
                else:
                    ClassroomJoinCode.objects.create(
                        classroom=locked, code=code, expires_at=expires_at, is_active=True
                    )
            messages.success(request, f"New join code generated for {classroom.name}.")
            return redirect('teacher_classroom_root', classroom_id=classroom.id)
        except IntegrityError:
            # Another classroom got the same six-digit code first. Retry with a
            # fresh value instead of surfacing a production 500.
            continue

    logger.error("Unable to allocate unique classroom join code after retries for classroom_id=%s", classroom.id)
    messages.error(request, "Could not generate a unique join code. Please try again.")
    return redirect('teacher_classroom_root', classroom_id=classroom.id)

def get_user_approved_student_memberships(user):
    return ClassroomMembership.objects.filter(
        user=user,
        role='student',
        status='approved',
        classroom__is_active=True,
    ).select_related('classroom').prefetch_related('section_access')


def get_user_approved_student_membership(user):
    # Backward-compatible helper for older call sites. New classroom UX should
    # use get_user_approved_student_memberships() and show all classrooms.
    return get_user_approved_student_memberships(user).first()


def get_user_pending_student_memberships(user):
    return ClassroomMembership.objects.filter(
        user=user,
        role='student',
        status='pending'
    ).select_related('classroom')


def get_user_pending_student_membership(user):
    # Backward-compatible helper for older call sites.
    return get_user_pending_student_memberships(user).first()


def is_student(user):
    return user.groups.filter(name='student').exists() or not is_teacher(user)


def get_client_ip(request):
    # Never trust X-Forwarded-For (leftmost entry is client-controlled).
    from apps.base.client_ip import client_ip
    return client_ip(request)


def is_join_code_rate_limited(request):
    ip = get_client_ip(request)
    user_limit = int(getattr(settings, 'CLASSROOM_JOIN_USER_MAX_ATTEMPTS', 10))
    ip_limit = int(getattr(settings, 'CLASSROOM_JOIN_IP_MAX_ATTEMPTS', 100))
    user_key = f"classroom_join_attempts:user:{request.user.pk}"
    ip_key = f"classroom_join_attempts:ip:{ip}"
    return (
        _cache_get_fail_open(user_key, 0) >= user_limit
        or _cache_get_fail_open(ip_key, 0) >= ip_limit
    )


def register_join_code_attempt(request):
    ip = get_client_ip(request)
    timeout = int(getattr(settings, 'CLASSROOM_JOIN_RATE_WINDOW_SECONDS', 600))
    for key in (
        f"classroom_join_attempts:user:{request.user.pk}",
        f"classroom_join_attempts:ip:{ip}",
    ):
        attempts = _cache_get_fail_open(key, 0)
        _cache_set_fail_open(key, attempts + 1, timeout=timeout)

def _student_goal_form_context(user, *, form=None, next_url=None):
    goal, _ = StudentGoalProfile.objects.select_related('dream_university').get_or_create(user=user)
    form = form or StudentGoalProfileForm(instance=goal)
    university_filter = Q(is_active=True)
    if goal.dream_university_id:
        university_filter |= Q(pk=goal.dream_university_id)
    universities = [
        {
            'value': f'{StudentGoalProfileForm.UNIVERSITY_PREFIX}{university.pk}',
            'id': university.pk,
            'name': university.name,
            'country': university.country,
            'city': university.city,
            'average_sat_score': university.average_sat_score,
            'qs_rank': university.qs_rank,
            'ranking_source': university.ranking_source,
            'ranking_year': university.ranking_year,
            'score_note': university.score_note,
            'website': university.website,
        }
        for university in DreamUniversity.objects.filter(university_filter)
        .distinct()
        .order_by('sort_order', 'name')
    ]
    return {
        'goal': goal,
        'goal_form': form,
        'goal_universities': universities,
        'goal_form_next': next_url or reverse('student_dashboard_root'),
    }


def _student_global_goal_context(user):
    goal, _ = StudentGoalProfile.objects.select_related('dream_university').get_or_create(user=user)
    scored_reviews = TestReview.objects.filter(
        user=user,
        score__gte=400,
        score__lte=1600,
    )
    latest_review = scored_reviews.order_by('-created_at').first()
    best_score = scored_reviews.aggregate(best=Max('score')).get('best')
    current_score = latest_review.score if latest_review else None
    target_score = goal.target_sat_score or goal.average_sat_score or 1400
    score_gap = max(0, target_score - current_score) if current_score is not None else None

    if current_score is None or target_score <= 400:
        goal_progress_percent = 0
    else:
        goal_progress_percent = round(
            max(0, min(100, ((current_score - 400) / (target_score - 400)) * 100))
        )

    now = timezone.now()
    seven_days_ago = now - timedelta(days=7)
    recent_tests = scored_reviews.filter(created_at__gte=seven_days_ago).count()
    recent_vocab_reviews = VocabularyWordProgress.objects.filter(
        user=user,
        last_reviewed_at__gte=seven_days_ago,
    ).count()
    weekly_momentum = recent_tests + recent_vocab_reviews

    next_support_lesson = SupportLessonBooking.objects.filter(
        student=user,
        status=SupportLessonBooking.STATUS_SCHEDULED,
        start_at__gte=now,
    ).select_related('teacher', 'teacher__user').order_by('start_at').first()

    if current_score is None:
        mako_suggestion = 'Start with one scored SAT module. I need a baseline before I can point you at the right weakness.'
        mako_action_label = 'Take a practice test'
        mako_action_url = reverse('practice_tests_root')
    elif score_gap and score_gap >= 150:
        mako_suggestion = f'You are {score_gap} points from your target. Do not chase volume: finish one focused module, then review every miss.'
        mako_action_label = 'Practice now'
        mako_action_url = reverse('practice_tests_root')
    elif score_gap:
        mako_suggestion = f'Only {score_gap} points separate your latest score and target. Accuracy on repeat mistakes matters more than adding more random questions.'
        mako_action_label = 'Review progress'
        mako_action_url = reverse('rating_home')
    else:
        mako_suggestion = 'Your latest score is already in your target range. Protect consistency and use timed practice to make the result repeatable.'
        mako_action_label = 'Keep it sharp'
        mako_action_url = reverse('practice_tests_root')

    destination = goal.university_name or 'your dream university'
    motivation_messages = [
        f'One focused session today moves you closer to {destination}.',
        'Consistency wins: protect your study block before the day gets busy.',
        'Reviewing one mistake deeply is worth more than rushing through ten questions.',
        f'Your target is {target_score}. Build it one accurate answer at a time.',
        'Small daily progress becomes a major score increase when repeated every week.',
        'Start with the hardest task while your attention is fresh.',
    ]
    if goal.days_remaining is not None:
        motivation_messages.insert(1, f'{goal.days_remaining} days remain. Today is part of the result.')
    if score_gap is not None and score_gap > 0:
        motivation_messages.insert(2, f'Your next mission: close the {score_gap}-point gap with targeted practice.')
    elif score_gap == 0:
        motivation_messages.insert(2, 'You reached your target range. Now protect consistency and accuracy.')

    if goal.days_remaining is None:
        pace_label = 'Set exam date'
        pace_tone = 'setup'
    elif goal.days_remaining <= 14:
        pace_label = 'Final sprint'
        pace_tone = 'urgent'
    elif goal.days_remaining <= 45:
        pace_label = 'Focused phase'
        pace_tone = 'focused'
    else:
        pace_label = 'Steady build'
        pace_tone = 'steady'

    return {
        'goal': goal,
        'goal_is_configured': goal.is_configured,
        'latest_review': latest_review,
        'current_score': current_score,
        'best_score': best_score,
        'target_score': target_score,
        'score_gap': score_gap,
        'goal_progress_percent': goal_progress_percent,
        'weekly_momentum': weekly_momentum,
        'recent_tests_count': recent_tests,
        'recent_vocab_reviews_count': recent_vocab_reviews,
        'next_support_lesson': next_support_lesson,
        'mako_suggestion': mako_suggestion,
        'mako_action_label': mako_action_label,
        'mako_action_url': mako_action_url,
        'motivation_messages': motivation_messages,
        'pace_label': pace_label,
        'pace_tone': pace_tone,
    }


# Removed shadowed legacy definition: classroom_entry (clean v5604)

@login_required(login_url='/login/')
@require_POST
def submit_classroom_join_request(request):
    # Staff-side roles should never create a student membership accidentally.
    if (
        is_teacher(request.user)
        or is_manager(request.user)
        or role_is_platform_admin(request.user)
        or is_support_teacher(request.user)
    ):
        return HttpResponseForbidden("Staff accounts cannot submit classroom join requests.")

    if not classroom_join_codes_enabled():  # V77: memberships come from Hollihop
        messages.info(request, 'Classrooms are assigned automatically from your SATMakon groups. Classroom codes are no longer used.')
        return redirect('student_classrooms_root')

    if is_join_code_rate_limited(request):
        messages.error(request, "Too many code attempts. Please wait and try again later.")
        return redirect('student_dashboard_root')

    code = request.POST.get('join_code', '').strip()

    if not code.isdigit() or len(code) != 6:
        register_join_code_attempt(request)
        messages.error(request, "Code must contain exactly 6 digits.")
        return redirect('student_dashboard_root')

    join_code = ClassroomJoinCode.objects.filter(
        code=code,
        is_active=True,
        classroom__is_active=True,
        classroom__hollihop_managed=False,
    ).select_related('classroom').first()

    if not join_code or not join_code.is_valid():
        register_join_code_attempt(request)
        messages.error(request, "Invalid or expired classroom code.")
        return redirect('student_dashboard_root')

    classroom = join_code.classroom
    with transaction.atomic():
        membership = ClassroomMembership.objects.select_for_update().filter(
            classroom=classroom, user=request.user
        ).first()
        created = False
        if membership is None:
            try:
                # Nested savepoint lets us recover from a concurrent UNIQUE
                # winner without poisoning the outer transaction on PostgreSQL.
                with transaction.atomic():
                    membership = ClassroomMembership.objects.create(
                        classroom=classroom,
                        user=request.user,
                        role='student',
                        status='pending',
                    )
                    created = True
            except IntegrityError:
                membership = ClassroomMembership.objects.select_for_update().get(
                    classroom=classroom, user=request.user
                )

        # Never mutate a staff membership into a student membership.
        if membership.role != 'student':
            return HttpResponseForbidden("This account already has a staff role in the classroom.")

        if not created:
            if membership.status == 'approved':
                messages.error(request, "You are already enrolled in this classroom.")
            elif membership.status == 'pending':
                messages.info(request, "Your request is already pending for this classroom.")
            elif membership.status in ['rejected', 'left', 'removed']:
                if membership.hollihop_managed:
                    messages.error(request, "This membership is managed by Hollihop and cannot be re-requested manually.")
                else:
                    membership.status = 'pending'
                    membership.requested_at = timezone.now()
                    membership.approved_at = None
                    membership.left_at = None
                    membership.removed_at = None
                    membership.save(update_fields=[
                        'status', 'requested_at', 'approved_at', 'left_at', 'removed_at',
                    ])
                    messages.success(request, "Your join request has been submitted again.")
                    _notify_users(
                        _classroom_teacher_user_ids(classroom),
                        notice_type=MakonNotification.TYPE_CLASSROOM,
                        title=f'Join request: {request.user.get_full_name() or request.user.username}',
                        message=classroom.name,
                        url=reverse('teacher_classroom_root', args=[classroom.id]),
                    )
            return redirect('student_dashboard_root')

    _notify_users(
        _classroom_teacher_user_ids(classroom),
        notice_type=MakonNotification.TYPE_CLASSROOM,
        title=f'Join request: {request.user.get_full_name() or request.user.username}',
        message=classroom.name,
        url=reverse('teacher_classroom_root', args=[classroom.id]),
    )
    messages.success(request, f'Join request sent to classroom "{classroom.name}".')
    return redirect('student_dashboard_root')

@login_required(login_url='/login/')
def classroom_join_status(request):
    approved_memberships = ClassroomMembership.objects.filter(
        user=request.user,
        role='student',
        status='approved',
        classroom__is_active=True,
    ).select_related('classroom').prefetch_related('section_access').order_by('-approved_at', '-requested_at')

    pending_memberships = get_user_pending_student_memberships(request.user).order_by('-requested_at')

    rejected_memberships = ClassroomMembership.objects.filter(
        user=request.user,
        role='student',
        status='rejected'
    ).select_related('classroom').order_by('-requested_at')

    return render(request, 'sat/classroom_join_status.html', {
        'approved_memberships': approved_memberships,
        'pending_memberships': pending_memberships,
        'rejected_memberships': rejected_memberships,
        # Backward compatibility for old template variables.
        'pending_membership': pending_memberships.first(),
        'rejected_membership': rejected_memberships.first(),
    })

@login_required(login_url='/login/')
def classroom_join_requests(request, classroom_id):
    classroom = get_object_or_404(Classroom, id=classroom_id)

    if not can_manage_classroom(request.user, classroom):
        return HttpResponseForbidden("You can manage only your own classrooms.")
    if request.method != 'GET':
        return redirect('teacher_classroom_root', classroom_id=classroom.id)

    # V73: this rendered the classroom dashboard template without lessons or
    # counters ("No units yet" on a full course). Show the real dashboard; the
    # pending students sit at the top of its Students list with Approve/Reject.
    return teacher_classroom_dashboard(request, classroom_id)

@login_required(login_url='/login/')
@require_POST
def approve_join_request(request, classroom_id, membership_id):
    classroom = get_object_or_404(Classroom, id=classroom_id)

    if not can_manage_classroom(request.user, classroom):
        return HttpResponseForbidden("You can manage only your own classrooms.")
    if classroom.hollihop_managed:
        messages.error(request, "Hollihop-managed classroom memberships cannot be approved manually.")
        return redirect('teacher_classroom_root', classroom_id=classroom.id)

    with transaction.atomic():
        membership = get_object_or_404(
            ClassroomMembership.objects.select_for_update(),
            id=membership_id, classroom=classroom, role='student',
        )
        if membership.hollihop_managed:
            messages.error(request, "This membership is managed by Hollihop.")
            return redirect('teacher_classroom_root', classroom_id=classroom.id)
        if membership.status == 'approved':
            messages.info(request, f"{membership.user.username} is already approved.")
            return redirect('teacher_classroom_root', classroom_id=classroom.id)
        if membership.status != 'pending':
            messages.error(request, "Only pending join requests can be approved.")
            return redirect('teacher_classroom_root', classroom_id=classroom.id)

        membership.status = 'approved'
        membership.approved_at = timezone.now()
        membership.left_at = None
        membership.removed_at = None
        membership.save(update_fields=['status', 'approved_at', 'left_at', 'removed_at'])

        for section in ['practice_tests', 'vocabulary', 'admissions']:
            StudentSectionAccess.objects.get_or_create(
                membership=membership, section=section, defaults={'has_access': False}
            )

    # Progress analytics are secondary. A failure here must not make a
    # successful enrollment look like a failed request to the teacher.
    try:
        recalculate_student_progress_for_classroom(classroom, membership.user)
    except Exception:
        logger.exception(
            "Progress recalculation failed after classroom approval classroom_id=%s user_id=%s",
            classroom.id, membership.user_id,
        )

    _notify_users(
        [membership.user_id],
        notice_type=MakonNotification.TYPE_CLASSROOM,
        title=f'You joined {classroom.name}',
        message='Your classroom request was approved.',
        url=reverse('student_classroom_home_root', args=[classroom.id]),
    )
    messages.success(request, f"{membership.user.username} has been approved.")
    return redirect('teacher_classroom_root', classroom_id=classroom.id)


@login_required(login_url='/login/')
@require_POST
def reject_join_request(request, classroom_id, membership_id):
    classroom = get_object_or_404(Classroom, id=classroom_id)

    if not can_manage_classroom(request.user, classroom):
        return HttpResponseForbidden("You can manage only your own classrooms.")
    if classroom.hollihop_managed:
        messages.error(request, "Hollihop-managed classroom memberships cannot be rejected manually.")
        return redirect('teacher_classroom_root', classroom_id=classroom.id)

    with transaction.atomic():
        membership = get_object_or_404(
            ClassroomMembership.objects.select_for_update(),
            id=membership_id, classroom=classroom, role='student',
        )
        if membership.hollihop_managed:
            messages.error(request, "This membership is managed by Hollihop.")
            return redirect('teacher_classroom_root', classroom_id=classroom.id)
        if membership.status == 'rejected':
            messages.info(request, f"{membership.user.username}'s request is already rejected.")
            return redirect('teacher_classroom_root', classroom_id=classroom.id)
        if membership.status != 'pending':
            messages.error(request, "Only pending join requests can be rejected.")
            return redirect('teacher_classroom_root', classroom_id=classroom.id)

        membership.status = 'rejected'
        membership.approved_at = None
        membership.left_at = None
        membership.removed_at = None
        membership.save(update_fields=['status', 'approved_at', 'left_at', 'removed_at'])

    _notify_users(
        [membership.user_id],
        notice_type=MakonNotification.TYPE_CLASSROOM,
        title=f'Request update: {classroom.name}',
        message='Your classroom join request was not approved.',
        url=reverse('student_classrooms_root'),
    )
    messages.info(request, f"{membership.user.username}'s request was rejected.")
    return redirect('teacher_classroom_root', classroom_id=classroom.id)


def classroom_access_denied(
    request,
    classroom=None,
    message="You do not have access to this classroom.",
    status_code=403,
):
    return render(request, 'sat/classroom_access_denied.html', {
        'classroom': classroom,
        'message': message,
    }, status=status_code)

def _student_goal_context(user, classroom, access_map):
    goal, _ = StudentGoalProfile.objects.select_related('dream_university').get_or_create(user=user)

    scored_reviews = TestReview.objects.filter(
        user=user,
        score__gte=400,
        score__lte=1600,
    ).filter(
        Q(classroom=classroom) | Q(classroom__isnull=True)
    )
    latest_review = scored_reviews.order_by('-created_at').first()
    best_score = scored_reviews.aggregate(best=Max('score')).get('best')
    current_score = latest_review.score if latest_review else None

    target_score = goal.target_sat_score or goal.average_sat_score or 1400
    score_gap = max(0, target_score - current_score) if current_score is not None else None
    if current_score is None or target_score <= 400:
        goal_progress_percent = 0
    else:
        goal_progress_percent = round(max(0, min(100, ((current_score - 400) / (target_score - 400)) * 100)))

    progress_records = {
        row.section: row
        for row in StudentProgress.objects.filter(classroom=classroom, student=user)
    }
    practice_progress = progress_records.get('practice_tests')
    vocabulary_progress = progress_records.get('vocabulary')
    admissions_progress = progress_records.get('admissions')

    now = timezone.now()
    next_support_lesson = SupportLessonBooking.objects.filter(
        student=user,
        status=SupportLessonBooking.STATUS_SCHEDULED,
        start_at__gte=now,
    ).select_related('teacher', 'teacher__user').order_by('start_at').first()

    seven_days_ago = now - timedelta(days=7)
    recent_tests = scored_reviews.filter(created_at__gte=seven_days_ago).count()
    recent_vocab_reviews = VocabularyWordProgress.objects.filter(
        user=user,
        classroom=classroom,
        last_reviewed_at__gte=seven_days_ago,
    ).count()
    weekly_momentum = recent_tests + recent_vocab_reviews

    destination = goal.university_name or 'your dream university'
    messages_pool = [
        f"One focused session today moves you closer to {destination}.",
        "Consistency wins: protect your study block before the day gets busy.",
        "Reviewing one mistake deeply is worth more than rushing through ten questions.",
        f"Your target is {target_score}. Build it one accurate answer at a time.",
        "Small daily progress becomes a major score increase when repeated every week.",
        "Start with the hardest task while your attention is fresh.",
    ]
    if goal.days_remaining is not None:
        messages_pool.insert(1, f"{goal.days_remaining} days remain. Today is part of the result.")
    if score_gap is not None and score_gap > 0:
        messages_pool.insert(2, f"Your next mission: close the {score_gap}-point gap with targeted practice.")
    elif score_gap == 0:
        messages_pool.insert(2, "You reached your target range. Now protect consistency and accuracy.")

    focus_cards = []
    if next_support_lesson:
        focus_cards.append({
            'icon': 'bi-person-video3',
            'title': 'Prepare for support class',
            'text': f"Write down three questions before your lesson with {next_support_lesson.teacher.name}.",
            'url': reverse('my_support_lessons'),
            'label': 'Open lesson',
        })
    if access_map.get('practice_tests'):
        focus_cards.append({
            'icon': 'bi-stopwatch',
            'title': 'Complete focused practice',
            'text': 'Finish one timed module, then review every mistake before starting another.',
            'url': reverse('practice_tests_root'),
            'label': 'Practice now',
        })
    if access_map.get('admissions') and len(focus_cards) < 3:
        focus_cards.append({
            'icon': 'bi-mortarboard',
            'title': 'Connect score to admissions',
            'text': 'Review the next admissions task for your dream-university plan.',
            'url': reverse('classroom_admissions', args=[classroom.id]),
            'label': 'Open admissions',
        })

    if goal.days_remaining is None:
        pace_label = 'Set exam date'
        pace_tone = 'setup'
    elif goal.days_remaining <= 14:
        pace_label = 'Final sprint'
        pace_tone = 'urgent'
    elif goal.days_remaining <= 45:
        pace_label = 'Focused phase'
        pace_tone = 'focused'
    else:
        pace_label = 'Steady build'
        pace_tone = 'steady'

    return {
        'goal': goal,
        'goal_is_configured': goal.is_configured,
        'latest_review': latest_review,
        'current_score': current_score,
        'best_score': best_score,
        'target_score': target_score,
        'score_gap': score_gap,
        'goal_progress_percent': goal_progress_percent,
        'practice_progress': practice_progress,
        'vocabulary_progress': vocabulary_progress,
        'admissions_progress': admissions_progress,
        'next_support_lesson': next_support_lesson,
        'weekly_momentum': weekly_momentum,
        'recent_tests': recent_tests,
        'recent_vocab_reviews': recent_vocab_reviews,
        'motivation_messages': messages_pool,
        'focus_cards': focus_cards[:3],
        'pace_label': pace_label,
        'pace_tone': pace_tone,
    }


@login_required(login_url='/login/')
@ensure_csrf_cookie
def student_classroom_home(request, classroom_id):
    classroom, role, membership, redirect_response = resolve_classroom_and_role(request, classroom_id)

    if redirect_response:
        return redirect_response

    if role in ['teacher', 'admin']:
        return redirect('teacher_classroom_root', classroom_id=classroom.id)

    if role != 'student':
        return classroom_access_denied(
            request,
            classroom=classroom,
            message="You do not have access to this classroom."
        )

    if not classroom.is_active:
        messages.error(request, "This classroom is no longer active.")
        return redirect('student_dashboard_root')

    access_map = get_membership_section_access_map(membership)
    context = {
        'classroom': classroom,
        'membership': membership,
        'access_map': access_map,
    }
    classroom_lessons = list(
        ClassroomLesson.objects.filter(classroom=classroom, is_published=True)
        .prefetch_related(
            Prefetch(
                'resources',
                queryset=ClassroomLessonResource.objects.filter(is_visible=True).order_by('order', 'created_at'),
                to_attr='visible_resources',
            )
        )
        .order_by('order', 'created_at')
    )
    for lesson in classroom_lessons:
        for resource in lesson.visible_resources:
            if resource.test_id:
                resource.question_count = (
                    English_Question.objects.filter(test_id=resource.test_id).count()
                    + Math_Question.objects.filter(test_id=resource.test_id).count()
                )
    context['classroom_lessons'] = classroom_lessons
    context['classroom_homework'] = list(
        _v524_homework_for_student(request.user).filter(classroom=classroom)[:6]
    )
    context.update(student_workspace_context(request.user, active='classrooms'))
    context.update(_student_goal_context(request.user, classroom, access_map))
    context.update(_student_goal_form_context(
        request.user,
        next_url=request.get_full_path(),
    ))
    # Never hard-lock the dashboard behind this modal. Students can open it
    # explicitly, and ?goal=1 is used by edit/setup buttons.
    # Only auto-launch once per login session; unfinished goals remain
    # accessible from the Goal button and can be resumed on next login.
    first_goal_setup = not context['goal'].is_configured
    auto_goal = first_goal_setup and not request.session.get('mb_goal_prompted')
    # The wizard's own first step asks for a missing name, so it replaces the
    # global name gate here (otherwise the name was asked twice) and must open.
    name_missing = not (request.user.first_name and request.user.last_name)
    context['open_goal_modal'] = request.GET.get('goal') == '1' or auto_goal or name_missing
    context['goal_modal_handles_name'] = True
    context['first_goal_setup'] = first_goal_setup
    if auto_goal:
        request.session['mb_goal_prompted'] = True

    context['student_workspace_active'] = 'classrooms'
    return render(request, 'sat/student_classroom_home.html', context)


@login_required(login_url='/login/')
def student_lesson_test_preview(request, classroom_id, resource_id):
    classroom = get_object_or_404(Classroom, pk=classroom_id, is_active=True)
    membership = get_object_or_404(
        ClassroomMembership,
        classroom=classroom,
        user=request.user,
        role='student',
        status='approved',
    )
    resource = get_object_or_404(
        ClassroomLessonResource.objects.select_related('lesson', 'test'),
        pk=resource_id,
        lesson__classroom=classroom,
        lesson__is_published=True,
        is_visible=True,
        resource_type=ClassroomLessonResource.RESOURCE_TEST,
        test__isnull=False,
    )
    question_count = (
        English_Question.objects.filter(test=resource.test).count()
        + Math_Question.objects.filter(test=resource.test).count()
    )
    code_error = ''
    if request.method == 'POST':
        if question_count <= 0:
            messages.error(request, 'This test has no questions yet. Ask your teacher to finish the test before starting it.')
        elif resource.access_code and (request.POST.get('access_code') or '').strip() != resource.access_code:
            code_error = 'Incorrect access code.'
        else:
            _authorize_lesson_test_session(request, classroom, resource.test)
            return redirect('practice_test_start_root', pk=resource.test.name)
    context = student_workspace_context(request.user, active='classrooms')
    context.update({
        'classroom': classroom,
        'resource': resource,
        'test_obj': resource.test,
        'question_count': question_count,
        'code_error': code_error,
        'classroom_points_visible': resource.classroom_points_visible_now,
    })
    return render(request, 'sat/student_lesson_test_preview.html', context)



@login_required(login_url='/login/')
def student_lesson_vocabulary_quiz(request, classroom_id, resource_id):
    classroom = get_object_or_404(Classroom, pk=classroom_id, is_active=True)
    get_object_or_404(
        ClassroomMembership,
        classroom=classroom,
        user=request.user,
        role='student',
        status='approved',
    )
    resource = get_object_or_404(
        ClassroomLessonResource.objects.select_related('lesson', 'vocabulary_unit'),
        pk=resource_id,
        lesson__classroom=classroom,
        lesson__is_published=True,
        is_visible=True,
        resource_type=ClassroomLessonResource.RESOURCE_VOCAB_QUIZ,
        vocabulary_unit__isnull=False,
    )
    active_words = resource.vocabulary_unit.words.filter(is_active=True).count()
    question_count = min(resource.vocabulary_question_count, active_words)
    if request.method == 'POST':
        if active_words < 4:
            messages.error(request, 'This vocabulary quiz needs at least 4 active words before it can start.')
        else:
            post = request.POST.copy()
            post.setlist('units', [str(resource.vocabulary_unit_id)])
            post['question_count'] = str(max(1, question_count))
            post['quiz_mode'] = resource.vocabulary_quiz_mode
            request.POST = post
            return _start_vocabulary_quiz(request, classroom=None)
    context = student_workspace_context(request.user, active='classrooms')
    context.update({
        'classroom': classroom,
        'resource': resource,
        'active_words': active_words,
        'question_count': question_count,
    })
    return render(request, 'sat/student_lesson_vocabulary_quiz_preview.html', context)

def _student_goal_redirect_url(request):
    candidate = (request.POST.get('next') or '').strip()
    if candidate.startswith('/') and not candidate.startswith('//') and url_has_allowed_host_and_scheme(  # V73: bare words are view names to redirect()
        candidate,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return candidate
    return reverse('student_dashboard_root')


@login_required(login_url='/login/')
@require_GET
@ensure_csrf_cookie
def student_goal_csrf(request):
    """Return a fresh CSRF token for the goal modal.

    The dashboard may remain open across login/token rotation or be restored
    from the browser back-forward cache. Refreshing the token immediately
    before the AJAX POST keeps the cookie and submitted token synchronized.
    """
    response = JsonResponse({
        'ok': True,
        'csrfToken': get_token(request),
    })
    response['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
    response['Pragma'] = 'no-cache'
    return response


@login_required(login_url='/login/')
def student_goal_settings(request):
    # A user can legitimately have more than one classroom role. For example,
    # a student may own a test classroom while still having an approved student
    # membership elsewhere. The old check rejected every classroom owner before
    # considering the student's memberships, which produced the misleading 403
    # page after pressing "Save my SAT goal".
    has_student_membership = ClassroomMembership.objects.filter(
        user=request.user,
        role='student',
    ).exists()
    has_teacher_only_identity = (
        is_teacher(request.user)
        or is_support_teacher(request.user)
    )
    if has_teacher_only_identity and not has_student_membership:
        return HttpResponseForbidden('Only students can manage SAT goals.')

    if request.method != 'POST':
        return redirect(f"{reverse('student_dashboard_root')}?goal=1")

    goal, _ = StudentGoalProfile.objects.select_related('dream_university').get_or_create(
        user=request.user
    )
    form = StudentGoalProfileForm(request.POST, instance=goal)
    redirect_url = _student_goal_redirect_url(request)
    is_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest'

    if form.is_valid():
        try:
            with transaction.atomic():
                form.save()
        except (ValidationError, IntegrityError) as exc:
            logger.warning('Student goal save validation failed for user %s: %s', request.user.pk, exc)
            if is_ajax:
                return JsonResponse({
                    'ok': False,
                    'errors': {'__all__': ['The goal could not be saved. Please review the selected values.']},
                }, status=400)
            messages.error(request, 'The goal could not be saved. Please review the selected values.')
            return redirect(f"{reverse('student_dashboard_root')}?goal=1")
        except Exception:
            logger.exception('Unexpected student goal save failure for user %s', request.user.pk)
            if is_ajax:
                return JsonResponse({
                    'ok': False,
                    'errors': {'__all__': ['A server error prevented saving. Please try again.']},
                }, status=500)
            messages.error(request, 'A server error prevented saving. Please try again.')
            return redirect(f"{reverse('student_dashboard_root')}?goal=1")

        if is_ajax:
            return JsonResponse({
                'ok': True,
                'redirect_url': redirect_url,
            })
        messages.success(request, 'Your SAT goal has been updated.')
        return redirect(redirect_url)

    if is_ajax:
        return JsonResponse({
            'ok': False,
            'errors': {
                field: [str(message) for message in field_errors]
                for field, field_errors in form.errors.items()
            },
        }, status=400)

    messages.error(request, 'Please correct the highlighted SAT goal fields and try again.')
    return redirect(f"{reverse('student_dashboard_root')}?goal=1")


@login_required(login_url='/login/')
def student_goal_settings_legacy(request, classroom_id):
    classroom, role, membership, redirect_response = resolve_classroom_and_role(request, classroom_id)
    if redirect_response:
        return redirect_response
    if role != 'student':
        return classroom_access_denied(
            request,
            classroom=classroom,
            message='Only approved students can manage SAT goals.',
        )
    if request.method == 'POST':
        request.POST = request.POST.copy()
        if not request.POST.get('university_choice'):
            legacy_university_id = (request.POST.get('dream_university') or '').strip()
            if legacy_university_id:
                request.POST['university_choice'] = (
                    f'{StudentGoalProfileForm.UNIVERSITY_PREFIX}{legacy_university_id}'
                )
            elif (request.POST.get('custom_university_name') or '').strip():
                request.POST['university_choice'] = StudentGoalProfileForm.OTHER_VALUE
        if not request.POST.get('next'):
            request.POST['next'] = reverse('student_classroom_home', args=[classroom.id])
        return student_goal_settings(request)
    return redirect(f"{reverse('student_classroom_home', args=[classroom.id])}?goal=1")

def get_membership_section_access_map(membership):
    result = {
        'practice_tests': False,
        'vocabulary': False,
        'admissions': False,
    }

    for item in membership.section_access.all():
        result[item.section] = item.has_access

    return result


def get_classroom_manageable_sections(classroom):
    """Return the student resource toggles that make sense for this classroom type.

    SAT classrooms can control SAT practice tests plus shared student resources.
    AP classrooms use AP test assignment separately, but they still need Vocabulary
    and Admissions access toggles. Do not expose SAT practice-tests as an AP toggle.
    """
    shared_sections = [
        {'key': 'vocabulary', 'label': 'Vocabulary'},
        {'key': 'admissions', 'label': 'Admissions'},
    ]

    if classroom.is_ap_classroom:
        return shared_sections

    return [
        {'key': 'practice_tests', 'label': 'SAT Practice Tests'},
        *shared_sections,
    ]

@login_required(login_url='/login/')
def update_student_section_access(request, classroom_id, user_id):
    classroom = get_object_or_404(Classroom, id=classroom_id)

    if not can_manage_classroom(request.user, classroom):
        return HttpResponseForbidden("You can manage only your own classrooms.")

    membership = get_object_or_404(
        ClassroomMembership.objects.select_related('user', 'classroom'),
        classroom=classroom,
        user_id=user_id,
        role='student',
        status='approved'
    )

    section_options = get_classroom_manageable_sections(classroom)
    section_keys = [section['key'] for section in section_options]

    if request.method == 'POST':
        selected_sections = set(request.POST.getlist('sections'))
        for section in section_keys:
            access_obj, _ = StudentSectionAccess.objects.get_or_create(
                membership=membership,
                section=section,
                defaults={'has_access': False}
            )
            access_obj.has_access = section in selected_sections
            access_obj.save(update_fields=['has_access'])

        messages.success(request, f"Access updated for {membership.user.username}.")
        return redirect('teacher_classroom_root', classroom_id=classroom.id)

    access_map = get_membership_section_access_map(membership)
    section_rows = [
        {
            'key': section['key'],
            'label': section['label'],
            'checked': access_map.get(section['key'], False),
        }
        for section in section_options
    ]

    return render(request, 'sat/update_student_section_access.html', {
        'classroom': classroom,
        'membership': membership,
        'access_map': access_map,
        'section_rows': section_rows,
    })

@login_required(login_url='/login/')
def update_classroom_section_access(request, classroom_id):
    """Save classroom-wide section defaults and apply them to current students.

    This is a persistent classroom policy, so students approved later inherit the
    same section access automatically.
    """
    classroom = get_object_or_404(Classroom, id=classroom_id)

    if not can_manage_classroom(request.user, classroom):
        return HttpResponseForbidden("You can manage only your own classrooms.")

    memberships = list(
        ClassroomMembership.objects.filter(
            classroom=classroom,
            role='student',
            status='approved'
        ).select_related('user').prefetch_related('section_access')
    )

    section_options = get_classroom_manageable_sections(classroom)
    section_keys = [section['key'] for section in section_options]

    if request.method == 'POST':
        selected_sections = set(request.POST.getlist('sections'))
        previous_practice_default = ClassroomSectionAccessPolicy.objects.filter(
            classroom=classroom,
            section='practice_tests',
        ).values_list('has_access', flat=True).first()

        for section in section_keys:
            ClassroomSectionAccessPolicy.objects.update_or_create(
                classroom=classroom,
                section=section,
                defaults={'has_access': section in selected_sections},
            )

        for membership in memberships:
            for section in section_keys:
                access_obj, _ = StudentSectionAccess.objects.get_or_create(
                    membership=membership,
                    section=section,
                    defaults={'has_access': False}
                )
                access_obj.has_access = section in selected_sections
                access_obj.save(update_fields=['has_access'])

        # If Practice Tests has just been enabled, materialize any test policy
        # that may already have been configured before students joined.
        if 'practice_tests' in selected_sections and previous_practice_default is not True:
            from .classroom_access_policy import apply_classroom_access_policy_to_membership
            for membership in memberships:
                apply_classroom_access_policy_to_membership(membership)

        _notify_classroom_students(
            classroom,
            notice_type=MakonNotification.TYPE_ACCESS,
            title=f'Access updated: {classroom.name}',
            message='Your teacher changed the classroom section access policy.',
            url=reverse('student_classroom_home_root', args=[classroom.id]),
        )
        messages.success(
            request,
            f"Classroom access policy saved and applied to {len(memberships)} current "
            "student(s). New students will inherit it automatically."
        )
        return redirect('teacher_access_root')

    section_counts = {s: 0 for s in section_keys}
    for membership in memberships:
        amap = get_membership_section_access_map(membership)
        for section in section_keys:
            if amap.get(section):
                section_counts[section] += 1

    total = len(memberships)
    legacy_majority_access = {
        s: (section_counts[s] > total / 2) for s in section_keys
    } if total else {s: False for s in section_keys}

    saved_policies = {
        item.section: item.has_access
        for item in ClassroomSectionAccessPolicy.objects.filter(
            classroom=classroom,
            section__in=section_keys,
        )
    }
    policy_access = {
        section: saved_policies.get(section, legacy_majority_access[section])
        for section in section_keys
    }

    section_rows = [
        {
            'key': section['key'],
            'label': section['label'],
            'count': section_counts[section['key']],
            'checked': policy_access[section['key']],
        }
        for section in section_options
    ]

    return render(request, 'sat/update_classroom_section_access.html', {
        'classroom': classroom,
        'student_count': total,
        'majority_access': policy_access,
        'section_counts': section_counts,
        'section_rows': section_rows,
        'has_saved_policy': bool(saved_policies),
    })


@login_required(login_url='/login/')
@ensure_csrf_cookie
def classroom_vocabulary_section(request, classroom_id, slug):
    """Classroom-aware vocabulary sub-section (word_lists / flashcards)."""
    classroom, role, membership, redirect_response = resolve_classroom_and_role(request, classroom_id)

    if redirect_response:
        return redirect_response

    if role is None:
        return classroom_access_denied(
            request,
            classroom=classroom,
            message="You do not have access to this classroom."
        )

    if role == 'student':
        access_map = get_membership_section_access_map(membership)
        if not access_map.get('vocabulary'):
            return classroom_access_denied(
                request,
                classroom=classroom,
                message="You do not have access to Vocabulary."
            )
        # V50.2.4: Vocabulary is no longer a classroom sub-app.  Keep these
        # legacy URLs working for bookmarks/history, but send students into the
        # standalone workspace so progress and navigation stay in one place.
        if slug in {'word_lists', 'flashcards', 'practice-quiz'}:
            return redirect('vocabulary_section_root', slug=slug)

    units = VocabularyUnit.objects.filter(is_active=True).prefetch_related('words').order_by('order', 'id')
    tracking_classroom = classroom if role == 'student' else None

    if slug == 'word_lists':
        context = {
            'units': units,
            'classroom': classroom,
            'unit_rows': build_unit_progress_rows(request.user, classroom=tracking_classroom, units=units, include_words=True),
            'summary': get_vocabulary_summary(request.user, classroom=tracking_classroom),
        }
        context.update(student_workspace_context(request.user, active='vocabulary'))
        return render(request, 'sat/vocabulary_word_lists.html', context)

    if slug == 'flashcards':
        return render(request, 'sat/vocabulary_flashcards.html', _get_vocabulary_flashcards_context(request, classroom=classroom))

    if slug == 'practice-quiz':
        context = {
            'units': units,
            'classroom': classroom,
            'unit_rows': build_unit_progress_rows(request.user, classroom=tracking_classroom, units=units),
            'summary': get_vocabulary_summary(request.user, classroom=tracking_classroom),
            'recent_attempts': VocabularyQuizAttempt.objects.filter(user=request.user, classroom=tracking_classroom)[:5],
        }
        context.update(student_workspace_context(request.user, active='vocabulary'))
        return render(request, 'sat/vocabulary_practice_quiz.html', context)

    raise Http404("Vocabulary section not found")




@login_required(login_url='/login/')
def classroom_vocabulary_practice_quiz_start(request, classroom_id):
    classroom, role, membership, redirect_response = resolve_classroom_and_role(request, classroom_id)
    if redirect_response:
        return redirect_response
    if role is None:
        return classroom_access_denied(request, classroom=classroom, message='You do not have access to this classroom.')
    if role == 'student':
        if not get_membership_section_access_map(membership).get('vocabulary'):
            return classroom_access_denied(request, classroom=classroom, message='You do not have access to Vocabulary.')
        # Preserve POST semantics for an old classroom tab, but save the new
        # attempt into the standalone Vocabulary scope.
        return _start_vocabulary_quiz(request, classroom=None)
    return _start_vocabulary_quiz(request, classroom=classroom)




@login_required(login_url='/login/')
def classroom_vocabulary_practice_quiz_result(request, classroom_id):
    classroom, role, membership, redirect_response = resolve_classroom_and_role(request, classroom_id)
    if redirect_response:
        return redirect_response
    if role is None:
        return classroom_access_denied(request, classroom=classroom, message='You do not have access to this classroom.')
    if role == 'student':
        if not get_membership_section_access_map(membership).get('vocabulary'):
            return classroom_access_denied(request, classroom=classroom, message='You do not have access to Vocabulary.')
        # Preserve submitted answers from legacy tabs while moving the saved
        # attempt out of the classroom scope.
        return _finish_vocabulary_quiz(request, classroom=None)
    return _finish_vocabulary_quiz(request, classroom=classroom)




@login_required(login_url='/login/')
@require_POST
def remove_student_from_classroom(request, classroom_id, user_id):
    classroom = get_object_or_404(Classroom, id=classroom_id)

    if not can_manage_classroom(request.user, classroom):
        return HttpResponseForbidden("You can manage only your own classrooms.")
    if classroom.hollihop_managed:
        messages.error(request, "Hollihop-managed memberships must be changed in Hollihop.")
        return redirect('teacher_classroom_root', classroom_id=classroom.id)

    with transaction.atomic():
        membership = get_object_or_404(
            ClassroomMembership.objects.select_for_update(),
            classroom=classroom, user_id=user_id, role='student',
        )
        if membership.hollihop_managed:
            messages.error(request, "This membership is managed by Hollihop.")
            return redirect('teacher_classroom_root', classroom_id=classroom.id)
        if membership.status == 'removed':
            messages.info(request, "Student is already removed from this classroom.")
            return redirect('teacher_classroom_root', classroom_id=classroom.id)
        if membership.status != 'approved':
            messages.error(request, "Only approved students can be removed.")
            return redirect('teacher_classroom_root', classroom_id=classroom.id)
        membership.status = 'removed'
        membership.approved_at = None
        membership.removed_at = timezone.now()
        membership.left_at = None
        membership.save(update_fields=['status', 'approved_at', 'removed_at', 'left_at'])

    _notify_users(
        [user_id],
        notice_type=MakonNotification.TYPE_CLASSROOM,
        title=f'Removed from {classroom.name}',
        message='Your teacher removed your classroom membership.',
        url=reverse('student_classrooms_root'),
    )
    messages.success(request, "Student removed from classroom.")
    return redirect('teacher_classroom_root', classroom_id=classroom.id)


@login_required(login_url='/login/')
@require_POST
def leave_classroom(request, classroom_id):
    with transaction.atomic():
        membership = get_object_or_404(
            ClassroomMembership.objects.select_for_update().select_related('classroom'),
            classroom_id=classroom_id, user=request.user, role='student',
        )
        if membership.classroom.hollihop_managed or membership.hollihop_managed:
            messages.error(request, "This membership is managed by Hollihop. Ask the administrator to update Hollihop.")
            return redirect('student_dashboard_root')
        if membership.status == 'left':
            messages.info(request, "You already left this classroom.")
            return redirect('student_dashboard_root')
        if membership.status != 'approved':
            messages.error(request, "You are not currently enrolled in this classroom.")
            return redirect('student_dashboard_root')
        membership.status = 'left'
        membership.approved_at = None
        membership.left_at = timezone.now()
        membership.removed_at = None
        membership.save(update_fields=['status', 'approved_at', 'left_at', 'removed_at'])

    messages.success(request, "You left the classroom.")
    return redirect('student_dashboard_root')


@login_required(login_url='/login/')
def _classroom_practice_tests_management_view(request, classroom_id):
    classroom, role, membership, redirect_response = resolve_classroom_and_role(request, classroom_id)

    if redirect_response:
        return redirect_response

    if role is None:
        return classroom_access_denied(
            request,
            classroom=classroom,
            message="You do not have access to this classroom."
        )

    if not classroom.is_sat_classroom:
        return redirect('classroom_ap_tests_root', classroom_id=classroom.id)

    if role in ['teacher', 'admin']:
        tests = _sorted_tests(Test.objects.filter(test_type=Test.TYPE_REGULAR).distinct())
    elif role == 'student':
        access_map = get_membership_section_access_map(membership)
        if not access_map.get('practice_tests'):
            return classroom_access_denied(
                request,
                classroom=classroom,
                message="You do not have access to Practice Tests."
            )

        tests = get_student_allowed_practice_tests_queryset(membership)
    else:
        tests = Test.objects.none()

    # A globally closed MakonBook test must not appear in Classroom Practice
    # Tests at all.  The normal QA override for Manager/Admin/Tester still
    # applies when they open a test from management/direct QA surfaces, but a
    # classroom should reflect exactly what classroom users can actually use.
    # This also prevents a closed Placement Test from looking READY in a
    # teacher/admin classroom view while remaining intentionally available in
    # Guest Mode.
    if hasattr(tests, 'filter'):
        tests = tests.filter(is_available=True)
    else:
        tests = [test for test in tests if test.is_available]
    tests = _sorted_tests(tests, only_available=True)

    active_tests, past_tests = _split_tests_by_user_progress(request.user, tests, classroom=classroom)

    # V54.2.0:
    # The classroom-specific Practice Tests view must decorate every card with
    # the exact classroom Anti-Cheat policy. Without this, the pre-test modal
    # can look editable while the start view later enforces the teacher policy.
    for test_item in {item.pk: item for item in (active_tests + past_tests)}.values():
        test_item.workspace_classroom = classroom
        _decorate_pretest_config_metadata(
            test_item,
            request.user,
            classroom=classroom,
        )

    # The page template lists available_tests / in_progress_tests (V55).
    # _split_tests_by_user_progress has decorated every test in place.
    available_tests = list(tests)
    in_progress_tests = [
        test for test in available_tests
        if getattr(test, 'has_active_attempt', False) or getattr(test, 'stage_complete_without_review', False)
    ]

    context = {
        'available_tests': available_tests,
        'in_progress_tests': in_progress_tests,
        'history_attempts': [],
        'active_tests': active_tests,
        'past_tests': past_tests,
        'classroom': classroom,
        'is_teacher_view': role in ['teacher', 'admin'],
        'purchased': True,
        'active_lessons': [],
        'past_lessons': [],
        'role': role,
        'membership': membership,
        'user': request.user,
        'show_lessons': False,
        'practice_summary': {
            'available': len(available_tests),
            'in_progress': len(in_progress_tests),
            'history': 0,
            'active': len(active_tests),
            'past': len(past_tests),
            'resumable': sum(1 for test in active_tests if test.has_active_attempt),
        },
    }
    context.update(student_workspace_context(request.user, active='tests'))
    if role in ['teacher', 'admin']:
        context['student_workspace_base_template'] = 'sat/staff_workspace.html'
    return render(request, 'sat/practice_tests.html', context)


@login_required(login_url='/login/')
def classroom_vocabulary(request, classroom_id):
    classroom, role, membership, redirect_response = resolve_classroom_and_role(request, classroom_id)

    if redirect_response:
        return redirect_response

    if role is None:
        return classroom_access_denied(
            request,
            classroom=classroom,
            message="You do not have access to this classroom."
        )

    if role == 'student':
        access_map = get_membership_section_access_map(membership)
        if not access_map.get('vocabulary'):
            return classroom_access_denied(
                request,
                classroom=classroom,
                message="You do not have access to Vocabulary."
            )
        return redirect('vocabulary_root')

    units = list(VocabularyUnit.objects.filter(is_active=True).prefetch_related('words').order_by('order', 'id'))
    tracking_classroom = classroom if role == 'student' else None

    personal_decks = list(
        VocabularyDeck.objects.filter(owner=request.user)
        .select_related('source_unit')
        .annotate(word_count=Count('words'))
    )
    personal_decks = _sort_vocabulary_decks(personal_decks)
    _decorate_vocabulary_decks(request.user, personal_decks)
    cloned_unit_ids = set(
        VocabularyDeck.objects.filter(owner=request.user, source_unit__isnull=False)
        .values_list('source_unit_id', flat=True)
    )
    featured_units = list(
        VocabularyUnit.objects.filter(is_active=True, words__is_active=True)
        .exclude(id__in=cloned_unit_ids)
        .annotate(active_word_count=Count('words', filter=Q(words__is_active=True)))
        .distinct()
        .order_by('order', 'id')[:3]
    )
    context = {
        'units': units,
        'classroom': classroom,
        'summary': get_vocabulary_summary(request.user, classroom=tracking_classroom),
        'unit_rows': build_unit_progress_rows(request.user, classroom=tracking_classroom, units=units),
        'recent_attempts': VocabularyQuizAttempt.objects.filter(user=request.user, classroom=tracking_classroom)[:5],
        'personal_decks': personal_decks,
        'focus_deck': personal_decks[0] if personal_decks else None,
        'deck_due_total': sum(deck.due_count for deck in personal_decks),
        'featured_units': featured_units,
        'vocab_activity': _personal_vocabulary_dashboard_stats(request.user),
    }
    context.update(student_workspace_context(request.user, active='vocabulary'))
    return render(request, 'sat/vocabulary.html', context)




@login_required(login_url='/login/')
def classroom_admissions(request, classroom_id):
    classroom, role, membership, redirect_response = resolve_classroom_and_role(request, classroom_id)

    if redirect_response:
        return redirect_response

    if role is None:
        return classroom_access_denied(
            request,
            classroom=classroom,
            message="You do not have access to this classroom."
        )

    if role == 'student':
        access_map = get_membership_section_access_map(membership)
        if not access_map.get('admissions'):
            return classroom_access_denied(
                request,
                classroom=classroom,
                message="You do not have access to Admissions."
            )

    return render(request, 'sat/admissions.html', {
        'sections': ADMISSIONS_SECTIONS,
        'classroom': classroom,
        'role': role,
        'membership': membership,
    })



def _can_manage_classroom_progress(user, classroom):
    return can_manage_classroom(user, classroom)


def _get_classroom_student_membership_or_404(classroom, student_id):
    return get_object_or_404(
        ClassroomMembership.objects.select_related('user', 'classroom').prefetch_related('section_access'),
        classroom=classroom,
        user_id=student_id,
        role='student',
        status='approved'
    )


def _sort_tests_for_progress(tests):
    return _sorted_tests(tests)


def _get_membership_allowed_tests(membership):
    explicit_access = list(
        StudentPracticeTestAccess.objects.filter(
            membership=membership,
            has_access=True
        ).select_related('test')
    )

    if explicit_access:
        tests = [
            item.test for item in explicit_access
            if getattr(item.test, 'test_type', Test.TYPE_REGULAR) == Test.TYPE_REGULAR
        ]
    else:
        tests = list(Test.objects.filter(test_type=Test.TYPE_REGULAR).distinct())

    return _sort_tests_for_progress(tests)


def _build_test_progress_rows(student, tests, classroom=None):
    rows = []
    tests = list(tests)

    if not tests:
        return rows

    test_ids = [test.pk for test in tests]

    # Unified attempts are classroom-neutral. Keep legacy classroom rows visible
    # during the transition so teacher progress does not lose older activity.
    scope_q = Q(classroom__isnull=True)
    if classroom is not None:
        scope_q |= Q(classroom=classroom)
    modules = TestModule.objects.filter(user=student, test_id__in=test_ids).filter(scope_q).select_related('test').order_by('test_id', '-created_at')
    reviews = TestReview.objects.filter(user=student, test_id__in=test_ids).filter(scope_q).select_related('test').order_by('test_id', '-created_at')
    stages = TestStage.objects.filter(user=student, test_id__in=test_ids).filter(scope_q).select_related('test').order_by('test_id', '-created_at')

    latest_review_by_test = _latest_by_test_id(reviews)
    latest_stage_by_test = _latest_by_test_id(stages)

    latest_module_by_test = {}
    latest_by_slot_by_test = defaultdict(dict)

    for module in modules:
        test_id = module.test_id
        if test_id not in latest_module_by_test:
            latest_module_by_test[test_id] = module

        slot = f"{module.section}_{module.module}"
        if slot not in latest_by_slot_by_test[test_id]:
            latest_by_slot_by_test[test_id][slot] = module

    for test in tests:
        review = latest_review_by_test.get(test.pk)
        stage = latest_stage_by_test.get(test.pk)
        latest_module = latest_module_by_test.get(test.pk)
        latest_by_slot = latest_by_slot_by_test.get(test.pk, {})

        answered_questions = 0
        for module in latest_by_slot.values():
            answered_questions += len(_safe_answers_list(module.answers))

        if review and review.score is not None:
            status = 'completed'
        elif latest_module or stage:
            status = 'in_progress'
        else:
            status = 'not_started'

        rows.append({
            'test': test,
            'status': status,
            'score': review.score if review and review.score is not None else None,
            'integrity_mode': getattr(stage, 'integrity_mode', 'standard') if stage else 'standard',
            'integrity_violations': getattr(stage, 'integrity_violation_count', 0) if stage else 0,
            'integrity_max_violations': getattr(stage, 'integrity_max_violations', 3) if stage else 3,
            'integrity_terminated': bool(getattr(stage, 'integrity_terminated_at', None)) if stage else False,
            'review_key': review.key if review and review.score is not None else '',
            'can_open_review': bool(review and review.key and review.score is not None),
            'last_activity_at': latest_module.created_at if latest_module else (review.created_at if review else None),
            'answered_questions': answered_questions,
            'has_stage': bool(stage),
            'stage_value': stage.stage if stage else None,
        })

    return rows


def _build_test_results_context_for_user(test_obj, user, review_key=None, classroom=None):
    questions = {
        'english': {'m1': [], 'm2': []},
        'math': {'m1': [], 'm2': []}
    }

    correct_counts = {
        'english': {'m1': 0, 'm2': 0},
        'math': {'m1': 0, 'm2': 0}
    }

    time_spent_totals = {
        'english': {'m1': 0, 'm2': 0},
        'math': {'m1': 0, 'm2': 0}
    }

    status = {
        'english': False,
        'math': False,
        'total': False
    }

    # New attempts are global; legacy classroom attempts stay reviewable during
    # the transition. A teacher sees both for tests assigned in this classroom.
    _backfill_completed_attempt_reviews(user, test_obj, classroom=None)
    if classroom is not None:
        _backfill_completed_attempt_reviews(user, test_obj, classroom=classroom)
        review_scope = Q(classroom__isnull=True) | Q(classroom=classroom)
    else:
        review_scope = Q(classroom__isnull=True)

    attempts = list(
        TestReview.objects.filter(
            user=user,
            test=test_obj,
            score__isnull=False,
        )
        .filter(review_scope)
        .order_by('-created_at')
    )

    selected_review = None
    if review_key:
        selected_review = next((attempt for attempt in attempts if attempt.key == review_key), None)
    if not selected_review:
        selected_review = attempts[0] if attempts else None

    attempt_scope_classroom = selected_review.classroom if selected_review and selected_review.classroom_id else None
    attempt_id = _resolve_attempt_id(
        user,
        test_obj,
        selected_review=selected_review,
        classroom=attempt_scope_classroom,
    )
    attempt_mode = _attempt_run_mode(
        user,
        test_obj,
        attempt_id,
        classroom=attempt_scope_classroom,
    )
    test_mode = _score_mode_for_run_mode(test_obj, attempt_mode)
    has_english = test_mode in ['full', 'ebrw_only']
    has_math = test_mode in ['full', 'math_only']
    required_modules = _required_modules_for_test(test_obj, mode=attempt_mode)
    latest_modules = _load_latest_modules(user, test_obj, attempt_id=attempt_id, classroom=attempt_scope_classroom)

    missing_modules = []
    for section, module in required_modules:
        key = f"{section}_{module}"
        if key not in latest_modules:
            missing_modules.append(key)

    status.update(_section_submission_status(required_modules, missing_modules))

    if missing_modules:
        return {
            'is_complete': False,
            'missing_modules': missing_modules,
            'status': status,
            'test_mode': test_mode,
            'has_english': has_english,
            'has_math': has_math,
            'questions': questions,
            'attempts': attempts,
            'attempt_options': _build_review_attempt_options(attempts, selected_review, classroom=classroom, student=user),
            'selected_review': selected_review,
            'selected_review_key': selected_review.key if selected_review else '',
            'review_key': review_key,
            'available_slots': {f'{section}_{module}' for section, module in required_modules},
            'has_english_m1': ('english', 'm1') in required_modules,
            'has_english_m2': ('english', 'm2') in required_modules,
            'has_math_m1': ('math', 'm1') in required_modules,
            'has_math_m2': ('math', 'm2') in required_modules,
        }

    modules_to_process = []
    for section, module in required_modules:
        key = f"{section}_{module}"
        module_obj = latest_modules.get(key)
        if module_obj:
            modules_to_process.append(module_obj)

    english_question_map, math_question_map = _build_question_maps(modules_to_process)

    for module in modules_to_process:
        answers_list = _safe_answers_list(module.answers)

        sec = module.section
        mod = module.module

        if sec not in ['english', 'math'] or mod not in ['m1', 'm2']:
            continue

        for answer in answers_list:
            try:
                time_spent = int(answer.get('time_spent', 0) or 0)
                time_spent_totals[sec][mod] += time_spent

                question_id = int(answer['questionID'])
                if sec == 'english':
                    q_obj = english_question_map.get(question_id)
                    is_correct = bool(q_obj and check_english_answer(q_obj, answer.get('answer')))
                    display_answer = answer.get('answer')
                else:
                    q_obj = math_question_map.get(question_id)
                    raw_answer = answer.get('answer')
                    is_correct = bool(q_obj and raw_answer is not None and check_written(raw_answer, q_obj.answer))
                    display_answer = raw_answer.replace('/', '-') if raw_answer else raw_answer

                if not q_obj:
                    continue

                if is_correct:
                    correct_counts[sec][mod] += 1

                questions[sec][mod].append({
                    'id': answer['questionID'],
                    'status': 'correct' if is_correct else 'incorrect',
                    'answer': display_answer,
                    'number': q_obj.number,
                    'time_spent': time_spent
                })
            except Exception:
                continue

    score = _score_from_counts(test_mode, correct_counts, _module_totals_for_run(test_obj, required_modules))

    testreview = selected_review
    if not testreview:
        testreview = (
            TestReview.objects.filter(
                user=user,
                test=test_obj,
                score__isnull=False,
            )
            .filter(review_scope)
            .order_by('-created_at')
            .first()
        )

    english_total_correct = correct_counts['english']['m1'] + correct_counts['english']['m2']
    math_total_correct = correct_counts['math']['m1'] + correct_counts['math']['m2']

    english_total_time = time_spent_totals['english']['m1'] + time_spent_totals['english']['m2']
    math_total_time = time_spent_totals['math']['m1'] + time_spent_totals['math']['m2']

    total_correct = english_total_correct + math_total_correct

    stats = {
        'total': total_correct,
        'test': test_obj.name,
        'english_time': english_total_time,
        'math_time': math_total_time,
        'time_spent': english_total_time + math_total_time,
    }

    return {
        'is_complete': True,
        'status': status,
        'score': score,
        'stats': stats,
        'questions': questions,
        'testreview': testreview,
        'key': testreview.key if testreview else '',
        'test_mode': test_mode,
        'has_english': has_english,
        'has_math': has_math,
        'attempts': attempts,
        'attempt_options': _build_review_attempt_options(attempts, selected_review, classroom=classroom, student=user),
        'selected_review': selected_review,
        'selected_review_key': selected_review.key if selected_review else '',
        'review_key': review_key,
        'available_slots': {f'{section}_{module}' for section, module in required_modules},
        'has_english_m1': ('english', 'm1') in required_modules,
        'has_english_m2': ('english', 'm2') in required_modules,
        'has_math_m1': ('math', 'm1') in required_modules,
        'has_math_m2': ('math', 'm2') in required_modules,
    }


def recalculate_practice_tests_progress(classroom, student):
    membership = ClassroomMembership.objects.filter(
        classroom=classroom,
        user=student,
        role='student',
        status='approved'
    ).first()

    if not membership:
        return

    allowed_tests = _get_membership_allowed_tests(membership)
    allowed_test_ids = [test.pk for test in allowed_tests]
    total_items = len(allowed_test_ids)
    completed_items = TestReview.objects.filter(
        user=student,
        classroom=classroom,
        test_id__in=allowed_test_ids,
    ).exclude(score__isnull=True).count()
    activity_count = TestModule.objects.filter(
        user=student,
        classroom=classroom,
        test_id__in=allowed_test_ids,
    ).count()
    last_module = TestModule.objects.filter(
        user=student,
        classroom=classroom,
        test_id__in=allowed_test_ids,
    ).order_by('-created_at').first()
    last_activity_at = last_module.created_at if last_module else None

    completion_percent = 0
    if total_items > 0:
        completion_percent = round((completed_items / total_items) * 100, 2)

    StudentProgress.objects.update_or_create(
        classroom=classroom,
        student=student,
        section='practice_tests',
        defaults={
            'completion_percent': completion_percent,
            'completed_items': completed_items,
            'total_items': total_items,
            'activity_count': activity_count,
            'last_activity_at': last_activity_at,
        }
    )


def _personal_deck_progress_summary(user):
    """Return the deck-first Vocabulary totals used by the current student UI."""
    total_words = VocabularyDeckWord.objects.filter(deck__owner=user).count()
    progress_qs = VocabularyDeckWordProgress.objects.filter(
        user=user,
        word__deck__owner=user,
    )
    aggregates = progress_qs.aggregate(
        reviews=Sum('times_seen'),
        last_reviewed=Max('last_reviewed_at'),
    )
    mastered_words = progress_qs.filter(
        status=VocabularyDeckWordProgress.STATUS_MASTERED,
    ).count()
    learning_words = progress_qs.filter(
        status=VocabularyDeckWordProgress.STATUS_LEARNING,
    ).count()
    studied_words = progress_qs.filter(times_seen__gt=0).count()
    return {
        'total_words': total_words,
        'studied_words': studied_words,
        'mastered_words': mastered_words,
        'learning_words': learning_words,
        'review_count': int(aggregates['reviews'] or 0),
        'last_activity_at': aggregates['last_reviewed'],
        'completion_percent': round((mastered_words / total_words) * 100, 2) if total_words else 0,
    }


def recalculate_vocabulary_progress(classroom, student, *, summary=None):
    """Mirror account-owned Vocabulary progress into a teacher-visible row.

    V50.2.4 made Vocabulary student/account-owned. The current student flow is
    deck-first, so personal deck reviews are the primary source whenever the
    student owns deck words. Legacy official-unit progress remains a fallback
    for accounts that have not moved to decks yet.
    """
    membership_exists = ClassroomMembership.objects.filter(
        classroom=classroom,
        user=student,
        role='student',
        status='approved',
    ).exists()
    if not membership_exists:
        return None

    legacy_summary = summary or get_vocabulary_summary(student)
    deck_summary = _personal_deck_progress_summary(student)

    if deck_summary['total_words'] > 0:
        total_items = deck_summary['total_words']
        completed_items = deck_summary['mastered_words']
        completion_percent = deck_summary['completion_percent']
        activity_count = deck_summary['review_count'] + legacy_summary['quiz_count']
        last_activity_at = max(
            (value for value in (deck_summary['last_activity_at'], legacy_summary['last_activity_at']) if value),
            default=None,
        )
    else:
        total_items = legacy_summary['total_words']
        completed_items = legacy_summary['mastered_words']
        completion_percent = legacy_summary['completion_percent']
        activity_count = legacy_summary['review_count'] + legacy_summary['quiz_count']
        last_activity_at = legacy_summary['last_activity_at']

    progress, _ = StudentProgress.objects.update_or_create(
        classroom=classroom,
        student=student,
        section='vocabulary',
        defaults={
            'completion_percent': Decimal(str(completion_percent)),
            'completed_items': completed_items,
            'total_items': total_items,
            'activity_count': activity_count,
            'last_activity_at': last_activity_at,
        },
    )
    return progress



def recalculate_admissions_progress(classroom, student):
    membership = ClassroomMembership.objects.filter(
        classroom=classroom,
        user=student,
        role='student',
        status='approved'
    ).first()

    if not membership:
        return

    total_items = len(ADMISSIONS_SECTIONS) if 'ADMISSIONS_SECTIONS' in globals() else 0
    completed_items = 0
    activity_count = 0
    last_activity_at = None

    completion_percent = 0
    if total_items > 0:
        completion_percent = round((completed_items / total_items) * 100, 2)

    StudentProgress.objects.update_or_create(
        classroom=classroom,
        student=student,
        section='admissions',
        defaults={
            'completion_percent': completion_percent,
            'completed_items': completed_items,
            'total_items': total_items,
            'activity_count': activity_count,
            'last_activity_at': last_activity_at,
        }
    )

def recalculate_student_progress_for_classroom(classroom, student):
    recalculate_practice_tests_progress(classroom, student)
    recalculate_vocabulary_progress(classroom, student)
    recalculate_admissions_progress(classroom, student)

@login_required(login_url='/login/')
def classroom_progress_dashboard(request, classroom_id):
    classroom = get_object_or_404(Classroom, id=classroom_id)
    if not _can_manage_classroom_progress(request.user, classroom):
        return HttpResponseForbidden('You can manage only your own classrooms.')

    memberships = list(
        ClassroomMembership.objects.filter(
            classroom=classroom,
            role='student',
            status='approved',
        )
        .select_related('user')
        .prefetch_related('section_access')
        .order_by('user__first_name', 'user__last_name', 'user__username')
    )

    should_refresh = request.GET.get('refresh') == '1'
    for membership in memberships:
        # Vocabulary is cheap and activity-driven, so keep it live on every load.
        recalculate_vocabulary_progress(classroom, membership.user)
        existing_sections = set(
            StudentProgress.objects.filter(
                classroom=classroom,
                student=membership.user,
            ).values_list('section', flat=True)
        )
        if should_refresh or 'practice_tests' not in existing_sections:
            recalculate_practice_tests_progress(classroom, membership.user)
        if should_refresh or 'admissions' not in existing_sections:
            recalculate_admissions_progress(classroom, membership.user)

    records = StudentProgress.objects.filter(
        classroom=classroom,
        student_id__in=[membership.user_id for membership in memberships],
    ).select_related('student')
    records_by_student = defaultdict(dict)
    for record in records:
        records_by_student[record.student_id][record.section] = record

    now_value = timezone.now()
    rows = []
    for membership in memberships:
        section_map = records_by_student.get(membership.user_id, {})
        practice = section_map.get('practice_tests')
        vocabulary = section_map.get('vocabulary')
        admissions = section_map.get('admissions')
        access_map = get_membership_section_access_map(membership)

        trackable = [
            record for record in (practice, vocabulary)
            if record and record.total_items > 0
        ]
        overall_percent = round(
            sum(float(record.completion_percent) for record in trackable) / len(trackable),
            1,
        ) if trackable else 0
        last_activity = max(
            (record.last_activity_at for record in (practice, vocabulary, admissions) if record and record.last_activity_at),
            default=None,
        )
        is_active_recently = bool(last_activity and last_activity >= now_value - timedelta(days=7))
        needs_attention = (
            not last_activity
            or last_activity < now_value - timedelta(days=14)
            or overall_percent < 30
        )
        rows.append({
            'student': membership.user,
            'membership': membership,
            'practice_tests': practice,
            'vocabulary': vocabulary,
            'admissions': admissions,
            'access_map': access_map,
            'overall_percent': overall_percent,
            'last_activity_at': last_activity,
            'is_active_recently': is_active_recently,
            'needs_attention': needs_attention,
        })

    student_count = len(rows)
    average_overall = round(sum(row['overall_percent'] for row in rows) / student_count, 1) if student_count else 0
    average_vocabulary = round(
        sum(float(row['vocabulary'].completion_percent) if row['vocabulary'] else 0 for row in rows) / student_count,
        1,
    ) if student_count else 0
    active_count = sum(1 for row in rows if row['is_active_recently'])
    attention_count = sum(1 for row in rows if row['needs_attention'])

    return render(request, 'sat/classroom_progress_dashboard.html', {
        'classroom': classroom,
        'grouped_progress': rows,
        'refreshed': should_refresh,
        'dashboard_stats': {
            'student_count': student_count,
            'average_overall': average_overall,
            'average_vocabulary': average_vocabulary,
            'active_count': active_count,
            'attention_count': attention_count,
        },
    })


@login_required(login_url='/login/')
def classroom_student_practice_progress(request, classroom_id, student_id):
    classroom = get_object_or_404(Classroom, id=classroom_id)

    if not _can_manage_classroom_progress(request.user, classroom):
        return HttpResponseForbidden("You can manage only your own classrooms.")

    membership = _get_classroom_student_membership_or_404(classroom, student_id)
    student = membership.user

    recalculate_student_progress_for_classroom(classroom, student)

    access_map = get_membership_section_access_map(membership)
    tests = _get_membership_allowed_tests(membership) if access_map.get('practice_tests') else []
    test_rows = _build_test_progress_rows(student, tests, classroom=classroom)
    progress_query = (request.GET.get('q') or '').strip()
    progress_status = (request.GET.get('status') or 'all').strip()
    if progress_query:
        test_rows = [row for row in test_rows if progress_query.casefold() in str(row.get('test').name).casefold()]
    if progress_status in {'completed', 'in_progress', 'not_started'}:
        test_rows = [row for row in test_rows if row.get('status') == progress_status]
    else:
        progress_status = 'all'
    test_page, progress_per_page = _paginate(request, test_rows, default=12, allowed=(12, 24, 48, 60))
    practice_progress = StudentProgress.objects.filter(
        classroom=classroom,
        student=student,
        section='practice_tests'
    ).first()

    return render(request, 'sat/classroom_student_practice_progress.html', {
        'classroom': classroom,
        'membership': membership,
        'student_obj': student,
        'access_map': access_map,
        'practice_progress': practice_progress,
        'test_rows': test_page.object_list,
        'test_page': test_page,
        'progress_query': progress_query,
        'progress_status': progress_status,
        'progress_per_page': progress_per_page,
    })


@login_required(login_url='/login/')
def classroom_student_vocab_progress(request, classroom_id, student_id):
    classroom = get_object_or_404(Classroom, id=classroom_id)
    if not _can_manage_classroom_progress(request.user, classroom):
        return HttpResponseForbidden('You can manage only your own classrooms.')

    membership = _get_classroom_student_membership_or_404(classroom, student_id)
    student = membership.user
    # Vocabulary is student-owned in V50.2.4.  Teachers still see progress for
    # students in their classroom, but the source of truth is now the
    # standalone scope (classroom=None), not a duplicate per-classroom history.
    summary = get_vocabulary_summary(student)
    vocab_progress = recalculate_vocabulary_progress(classroom, student, summary=summary)
    units = list(
        VocabularyUnit.objects.filter(is_active=True)
        .prefetch_related('words')
        .order_by('order', 'id')
    )
    unit_rows = build_unit_progress_rows(student, units=units)
    vocab_query = (request.GET.get('q') or '').strip()
    if vocab_query:
        qfold = vocab_query.casefold()
        unit_rows = [row for row in unit_rows if qfold in str(row.get('unit').title if row.get('unit') else row.get('title', '')).casefold()]
    unit_page, vocab_per_page = _paginate(request, unit_rows, default=12, allowed=(12, 24, 48, 60))
    weak_words = get_weak_words(student, limit=15)
    recent_attempts = VocabularyQuizAttempt.objects.filter(
        user=student,
        classroom__isnull=True,
    )[:10]
    personal_deck_progress = VocabularyDeckWordProgress.objects.filter(
        user=student,
        word__deck__owner=student,
    )
    personal_deck_total = VocabularyDeckWord.objects.filter(deck__owner=student).count()
    personal_deck_mastered = personal_deck_progress.filter(status=VocabularyDeckWordProgress.STATUS_MASTERED).count()
    personal_deck_learning = personal_deck_progress.filter(status=VocabularyDeckWordProgress.STATUS_LEARNING).count()
    personal_deck_reviewed = personal_deck_progress.filter(times_seen__gt=0).count()
    personal_deck_summary = {
        'total_words': personal_deck_total,
        'mastered_words': personal_deck_mastered,
        'learning_words': personal_deck_learning,
        'reviewed_words': personal_deck_reviewed,
        'completion_percent': round((personal_deck_mastered / personal_deck_total) * 100, 1) if personal_deck_total else 0,
    }

    return render(request, 'sat/classroom_student_vocab_progress.html', {
        'classroom': classroom,
        'membership': membership,
        'student_obj': student,
        'access_map': get_membership_section_access_map(membership),
        'vocab_progress': vocab_progress,
        'summary': summary,
        'units': units,
        'unit_rows': unit_page.object_list,
        'unit_page': unit_page,
        'vocab_query': vocab_query,
        'vocab_per_page': vocab_per_page,
        'weak_words': weak_words,
        'recent_attempts': recent_attempts,
        'personal_deck_summary': personal_deck_summary,
        'total_words': summary['total_words'],
    })


@login_required(login_url='/login/')
def classroom_student_admission_progress(request, classroom_id, student_id):
    classroom = get_object_or_404(Classroom, id=classroom_id)

    if not _can_manage_classroom_progress(request.user, classroom):
        return HttpResponseForbidden("You can manage only your own classrooms.")

    membership = _get_classroom_student_membership_or_404(classroom, student_id)
    student = membership.user

    recalculate_student_progress_for_classroom(classroom, student)

    admission_progress = StudentProgress.objects.filter(
        classroom=classroom,
        student=student,
        section='admissions'
    ).first()

    return render(request, 'sat/classroom_student_admission_progress.html', {
        'classroom': classroom,
        'membership': membership,
        'student_obj': student,
        'access_map': get_membership_section_access_map(membership),
        'admission_progress': admission_progress,
        'admission_sections': ADMISSIONS_SECTIONS,
    })


@login_required(login_url='/login/')
def classroom_student_review_results(request, classroom_id, student_id, test_name):
    classroom = get_object_or_404(Classroom, id=classroom_id)

    if not _can_manage_classroom_progress(request.user, classroom):
        return HttpResponseForbidden("You can manage only your own classrooms.")

    membership = _get_classroom_student_membership_or_404(classroom, student_id)
    student = membership.user
    test_obj = get_object_or_404(Test, name=test_name)

    review_key = request.GET.get('review_key')
    result_context = _build_test_results_context_for_user(test_obj, student, review_key=review_key, classroom=classroom)
    if not result_context.get('is_complete'):
        return HttpResponse("Student has not finished all required modules for this test.")

    selected_review = result_context.get('testreview')

    context = {
        'results_base_template': 'sat/staff_workspace.html',
        'staff_workspace_mode': 'teacher',
        'staff_workspace_active': 'progress',
        'user': request.user,
        'display_user': student,
        'classroom': classroom,
        'review_student': student,
        'is_teacher_review': True,
        'key': selected_review.key if selected_review else '',
        'selected_review_key': selected_review.key if selected_review else '',
        'selected_review': selected_review,
        'domains': selected_review.domains if selected_review else False,
    }
    context.update(result_context)

    return render(request, 'test/results.html', context)


@login_required(login_url='/login/')
def classroom_student_review_question(request, classroom_id, student_id, key, section, module, id):
    classroom = get_object_or_404(Classroom, id=classroom_id)

    if not _can_manage_classroom_progress(request.user, classroom):
        return HttpResponseForbidden("You can manage only your own classrooms.")

    membership = _get_classroom_student_membership_or_404(classroom, student_id)
    student = membership.user

    review = TestReview.objects.filter(key=key).select_related('user', 'test', 'makeup_test', 'classroom').first()
    if not review or review.user_id != student.id or review.classroom_id != classroom.id:
        return HttpResponse('This review is no longer available. A new retake may already be in progress.')

    if review.score is None:
        return HttpResponse('Review is unavailable because a retake is currently in progress.')

    module_obj = TestModule.objects.filter(
        test=review.test,
        user=review.user,
        section=section,
        module=module,
        attempt_id=review.attempt_id,
        classroom=classroom,
    ).first()

    if not module_obj:
        return HttpResponse('Review for this section is unavailable because a retake is currently in progress.')
    if not _module_contains_question(module_obj, id):
        raise Http404('This question is not part of the selected attempt module.')

    review_question_model = English_Question if section == 'english' else Math_Question if section == 'math' else None
    if review_question_model:
        prev, answer, new = _review_prev_answer_next(module_obj, review_question_model, id)
    else:
        prev, answer, new = module_obj.find_answer(question_id=id)
    prev = reverse('teacher_classroom_student_review_question_root', args=[classroom.id, student.id, key, section, module, prev]) if prev else ''
    new = reverse('teacher_classroom_student_review_question_root', args=[classroom.id, student.id, key, section, module, new]) if new else ''

    attempts = list(TestReview.objects.filter(
        user=review.user,
        test=review.test,
        score__isnull=False,
        classroom=classroom,
    ).order_by('-created_at'))
    results_url = _review_results_url(review, classroom=classroom, student=student)
    attempt_options = _build_review_attempt_options(
        attempts,
        review,
        section=section,
        module=module,
        question_id=id,
        classroom=classroom,
        student=student,
    )

    if section == 'english':
        question = English_Question.objects.filter(id=id).first()
        if not question:
            return HttpResponse('Question is not found!')
        return render(request, 'test/review/test_eng.html', {
            'question': question,
            'question_payload': _review_question_payload(question, section),
            'review_choices': _review_choices_payload(question, section),
            'answered_choice': '' if question.is_open_text else _normalize_review_choice_letter(answer),
            'correct_choice': '' if question.is_open_text else _normalize_review_choice_letter(question.answer),
            'answered': answer,
            'answer_is_correct': check_english_answer(question, answer),
            'prev': prev,
            'next': new,
            'test': review.test,
            'is_teacher_review': True,
            'classroom': classroom,
            'review_student': student,
            'review': review,
            'results_url': results_url,
            'attempts': attempts,
            'attempt_options': attempt_options,
            'selected_review_key': review.key,
        })

    if section == 'math':
        question = Math_Question.objects.filter(id=id).first()
        if not question:
            return HttpResponse('Question is not found!')
        return render(request, 'test/review/test_math.html', {
            'question': question,
            'question_payload': _review_question_payload(question, section),
            'review_choices': _review_choices_payload(question, section),
            'answered_choice': _normalize_review_choice_letter(answer),
            'correct_choice': _normalize_review_choice_letter(question.answer),
            'answered': answer,
            'answer_is_correct': check_written(answer, question.answer),
            'prev': prev,
            'next': new,
            'test': review.test,
            'is_teacher_review': True,
            'classroom': classroom,
            'review_student': student,
            'review': review,
            'results_url': results_url,
            'attempts': attempts,
            'attempt_options': attempt_options,
            'selected_review_key': review.key,
        })

    return HttpResponse('Invalid section')


def get_classroom_access_for_user(user, classroom_id):
    classroom = get_object_or_404(Classroom, id=classroom_id)

    if user.is_superuser:
        return classroom, 'admin', None

    if can_manage_classroom(user, classroom):
        return classroom, 'teacher', None

    membership = ClassroomMembership.objects.filter(
        classroom=classroom,
        user=user,
        role='student',
        status='approved'
    ).first()

    if membership:
        return classroom, 'student', membership

    return classroom, None, None

@login_required(login_url='/login/')
def _legacy_classroom_chat_v523(request, classroom_id):
    """Legacy classroom-specific chat view retained for staff workflows.

    V523 introduced a student inbox wrapper later in this module. The cleanup
    must keep this implementation under a distinct name because the wrapper
    delegates here for teacher/admin users.
    """
    classroom, role, membership, redirect_response = resolve_classroom_and_role(request, classroom_id)

    if redirect_response:
        return redirect_response

    if role is None:
        return classroom_access_denied(
            request,
            classroom=classroom,
            message="You do not have access to this classroom chat."
        )

    messages_qs = ChatMessage.objects.filter(
        classroom=classroom,
        is_deleted=False
    ).select_related('sender').order_by('created_at')

    last_message = messages_qs.last()
    last_message_id = last_message.id if last_message else 0

    return render(request, 'sat/classroom_chat.html', {
        'classroom': classroom,
        'chat_messages': messages_qs,
        'role': role,
        'last_message_id': last_message_id,
    })


@login_required(login_url='/login/')
def send_classroom_message(request, classroom_id):
    if request.method != 'POST':
        return redirect('classroom_chat', classroom_id=classroom_id)

    classroom, role, membership, redirect_response = resolve_classroom_and_role(request, classroom_id)

    if redirect_response:
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return JsonResponse({'ok': False, 'error': 'Classroom not found.'}, status=404)
        return redirect_response

    if role is None:
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return JsonResponse({'ok': False, 'error': 'Access denied.'}, status=403)
        return classroom_access_denied(
            request,
            classroom=classroom,
            message="You do not have access to this classroom chat."
        )

    message_text = request.POST.get('message', '').strip()
    uploaded_file = request.FILES.get('file')
    sticker_id = (request.POST.get('sticker_id') or '').strip()
    sticker = None
    if sticker_id.isdigit():
        sticker = UserChatSticker.objects.filter(pk=int(sticker_id), user=request.user).first()
        if sticker is None:
            if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                return JsonResponse({'ok': False, 'error': 'Sticker is not available.'}, status=400)
            messages.error(request, "Sticker is not available.")
            return redirect('classroom_chat', classroom_id=classroom.id)

    if uploaded_file:
        max_bytes = 12 * 1024 * 1024
        blocked_extensions = {'.html', '.htm', '.xhtml', '.xht', '.shtml', '.mhtml', '.xml', '.svg', '.svgz', '.js', '.mjs',
                              '.exe', '.bat', '.cmd', '.ps1', '.sh', '.php'}
        suffix = ('.' + uploaded_file.name.rsplit('.', 1)[-1].lower()) if '.' in uploaded_file.name else ''
        if uploaded_file.size > max_bytes:
            error = 'Attachments must be 12 MB or smaller.'
        elif suffix in blocked_extensions:
            error = 'That attachment type is not allowed in classroom chat.'
        else:
            error = ''
        if error:
            if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                return JsonResponse({'ok': False, 'error': error}, status=400)
            messages.error(request, error)
            return redirect('classroom_chat', classroom_id=classroom.id)

    if not message_text and not uploaded_file and sticker is None:
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return JsonResponse({'ok': False, 'error': 'Message, sticker, or file is required.'}, status=400)
        messages.error(request, "Message, sticker, or file is required.")
        return redirect('classroom_chat', classroom_id=classroom.id)

    chat_message = ChatMessage.objects.create(
        classroom=classroom,
        sender=request.user,
        message=message_text if message_text else None,
        file=uploaded_file if uploaded_file else None,
        sticker=sticker,
        is_deleted=False,
    )

    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        full_name = chat_message.sender.get_full_name().strip()
        display_name = full_name if full_name else chat_message.sender.username

        initials = ""
        if chat_message.sender.first_name:
            initials += chat_message.sender.first_name[:1].upper()
        if chat_message.sender.last_name:
            initials += chat_message.sender.last_name[:1].upper()
        if not initials:
            initials = chat_message.sender.username[:1].upper()

        return JsonResponse({
            'ok': True,
            'message': {
                'id': chat_message.id,
                'author': display_name,
                'initials': initials,
                'is_mine': True,
                'created_at': chat_message.created_at.strftime('%Y-%m-%d %H:%M'),
                'text': chat_message.message or '',
                'file_url': chat_message.file.url if chat_message.file else '',
                'file_name': chat_message.file_display_name,
                'sticker_url': chat_message.sticker.image.url if chat_message.sticker_id else '',
                'sticker_title': chat_message.sticker.title if chat_message.sticker_id else '',
                'delete_message_url': reverse('delete_classroom_message_root', args=[classroom.id, chat_message.id]),
                'delete_file_url': reverse('delete_classroom_message_file_root', args=[classroom.id, chat_message.id]) if chat_message.file else '',
                'role': role,
            }
        })

    return redirect('classroom_chat', classroom_id=classroom.id)

@login_required(login_url='/login/')
def delete_classroom_message(request, classroom_id, message_id):
    if request.method != 'POST':
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return JsonResponse({'ok': False, 'error': 'POST method required.'}, status=405)
        messages.error(request, "Deleting chat messages requires POST.")
        return redirect('classroom_chat', classroom_id=classroom_id)

    classroom, role, membership, redirect_response = resolve_classroom_and_role(request, classroom_id)

    if redirect_response:
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return JsonResponse({'ok': False, 'error': 'Classroom not found.'}, status=404)
        return redirect_response

    if role not in ['teacher', 'admin']:
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return JsonResponse({'ok': False, 'error': 'Only teacher can delete messages.'}, status=403)
        return HttpResponseForbidden("Only teacher can delete messages.")

    chat_message = get_object_or_404(
        ChatMessage,
        id=message_id,
        classroom=classroom
    )

    if chat_message.file:
        chat_message.file.delete(save=False)

    chat_message.delete()

    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return JsonResponse({
            'ok': True,
            'message_id': message_id,
            'action': 'delete_message',
        })

    messages.success(request, "Chat message deleted.")
    return redirect('classroom_chat', classroom_id=classroom.id)

@login_required(login_url='/login/')
def delete_classroom(request, classroom_id):
    classroom = get_object_or_404(Classroom, id=classroom_id)

    if not can_manage_classroom(request.user, classroom):
        return HttpResponseForbidden("You can delete only your own classrooms.")
    if classroom.hollihop_managed:
        messages.error(request, "Hollihop-managed classrooms must be removed in Hollihop.")
        return redirect('teacher_classroom_root', classroom_id=classroom.id)

    if request.method != 'POST':
        return redirect('teacher_classroom_root', classroom_id=classroom.id)

    classroom_name = classroom.name
    try:
        classroom.delete()
    except ProtectedError:
        # V73: assessment schedules/obligations protect the classroom so salary
        # and compliance history is never lost. Archive it instead of crashing.
        classroom.is_active = False
        classroom.save(update_fields=['is_active'])
        messages.info(request, f'Classroom "{classroom_name}" has assessment history, so it was archived instead of deleted.')
        return redirect('teacher_dashboard_root')

    messages.success(request, f'Classroom "{classroom_name}" was deleted.')
    return redirect('teacher_dashboard_root')

@login_required(login_url='/login/')
def delete_classroom_message_file(request, classroom_id, message_id):
    if request.method != 'POST':
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return JsonResponse({'ok': False, 'error': 'POST method required.'}, status=405)
        messages.error(request, "Deleting chat files requires POST.")
        return redirect('classroom_chat', classroom_id=classroom_id)

    classroom, role, membership, redirect_response = resolve_classroom_and_role(request, classroom_id)

    if redirect_response:
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return JsonResponse({'ok': False, 'error': 'Classroom not found.'}, status=404)
        return redirect_response

    if role not in ['teacher', 'admin']:
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return JsonResponse({'ok': False, 'error': 'Only teacher can delete files.'}, status=403)
        return HttpResponseForbidden("Only teacher can delete files.")

    chat_message = get_object_or_404(
        ChatMessage,
        id=message_id,
        classroom=classroom
    )

    if chat_message.file:
        chat_message.file.delete(save=False)
        chat_message.file = None
        chat_message.save()

    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return JsonResponse({
            'ok': True,
            'message_id': message_id,
            'action': 'delete_file',
        })

    messages.success(request, "File deleted from message.")
    return redirect('classroom_chat', classroom_id=classroom.id)

@login_required(login_url='/login/')
def edit_classroom(request, classroom_id):
    classroom = get_object_or_404(Classroom, id=classroom_id)

    if not can_manage_classroom(request.user, classroom):
        return HttpResponseForbidden("You can edit only your own classrooms.")
    if classroom.hollihop_managed:
        messages.error(request, "Hollihop-managed classrooms must be edited in Hollihop.")
        return redirect('teacher_classroom_root', classroom_id=classroom.id)

    if request.method != 'POST':
        return redirect('teacher_classroom_root', classroom_id=classroom.id)

    name = request.POST.get('name', '').strip()
    description = request.POST.get('description', '').strip()
    classroom_type = request.POST.get('classroom_type', classroom.classroom_type).strip().lower()

    if classroom_type not in {Classroom.CLASSROOM_TYPE_SAT, Classroom.CLASSROOM_TYPE_AP}:
        messages.error(request, "Choose a valid classroom type.")
        return redirect('teacher_classroom_root', classroom_id=classroom.id)

    if not name:
        messages.error(request, "Classroom name is required.")
        return redirect('teacher_classroom_root', classroom_id=classroom.id)
    if len(name) > Classroom._meta.get_field('name').max_length:
        messages.error(request, "Classroom name is too long.")
        return redirect('teacher_classroom_root', classroom_id=classroom.id)
    if len(description) > 10000:
        messages.error(request, "Description is too long (maximum 10,000 characters).")
        return redirect('teacher_classroom_root', classroom_id=classroom.id)

    classroom.name = name
    classroom.description = description
    classroom.classroom_type = classroom_type
    classroom.save(update_fields=['name', 'description', 'classroom_type'])

    messages.success(request, "Classroom updated successfully.")
    return redirect('teacher_classroom_root', classroom_id=classroom.id)

def resolve_classroom_and_role(request, classroom_id):
    classroom = Classroom.objects.filter(id=classroom_id).first()

    if not classroom:
        messages.error(request, "This classroom does not exist anymore.")
        return None, None, None, redirect('student_dashboard_root')

    if request.user.is_superuser:
        return classroom, 'admin', None, None

    if can_manage_classroom(request.user, classroom):
        return classroom, 'teacher', None, None

    # Inactive classrooms remain visible to their teachers for management and
    # history, but students must not regain access through a bookmarked URL.
    if not classroom.is_active:
        return classroom, None, None, None

    membership = ClassroomMembership.objects.filter(
        classroom=classroom,
        user=request.user,
        role='student',
        status='approved'
    ).prefetch_related('section_access').first()

    if membership:
        return classroom, 'student', membership, None

    return classroom, None, None, None

@login_required(login_url='/login/')
def fetch_classroom_messages(request, classroom_id):
    classroom, role, membership, redirect_response = resolve_classroom_and_role(request, classroom_id)

    if redirect_response:
        return JsonResponse({'ok': False, 'error': 'Classroom not found.'}, status=404)

    if role is None:
        return JsonResponse({'ok': False, 'error': 'Access denied.'}, status=403)

    last_id = request.GET.get('last_id')
    try:
        last_id = int(last_id) if last_id else 0
    except ValueError:
        last_id = 0

    messages_qs = (
        ChatMessage.objects.filter(
            classroom=classroom,
            is_deleted=False,
            id__gt=last_id,
        )
        .select_related('sender', 'sticker')
        .order_by('id')[:100]
    )

    result = []

    for item in messages_qs:
        full_name = item.sender.get_full_name().strip()
        display_name = full_name if full_name else item.sender.username

        initials = ""
        if item.sender.first_name:
            initials += item.sender.first_name[:1].upper()
        if item.sender.last_name:
            initials += item.sender.last_name[:1].upper()
        if not initials:
            initials = item.sender.username[:1].upper()

        result.append({
            'id': item.id,
            'author': display_name,
            'initials': initials,
            'is_mine': item.sender_id == request.user.id,
            'created_at': item.created_at.strftime('%Y-%m-%d %H:%M'),
            'text': item.message or '',
            'file_url': item.file.url if item.file else '',
            'file_name': item.file_display_name,
            'sticker_url': item.sticker.image.url if item.sticker_id else '',
            'sticker_title': item.sticker.title if item.sticker_id else '',
            'delete_message_url': reverse('delete_classroom_message_root', args=[classroom.id, item.id]),
            'delete_file_url': reverse('delete_classroom_message_file_root', args=[classroom.id, item.id]) if item.file else '',
        })

    return JsonResponse({
        'ok': True,
        'messages': result,
    })

@login_required(login_url='/login/')
def teacher_vocabulary_units(request):
    if not is_teacher(request.user):
        return HttpResponseForbidden("Only teachers can manage vocabulary.")

    units = VocabularyUnit.objects.all().order_by('order', 'title')

    return render(request, 'sat/teacher_vocabulary_units.html', {
        'units': units,
    })


@login_required(login_url='/login/')
def create_vocabulary_unit(request):
    if not is_teacher(request.user):
        return HttpResponseForbidden("Only teachers can create vocabulary units.")

    if request.method == 'POST':
        title = request.POST.get('title', '').strip()
        order_raw = request.POST.get('order', '').strip()
        description = request.POST.get('description', '').strip()

        if not title:
            messages.error(request, "Unit title is required.")
            return redirect('create_vocabulary_unit')

        try:
            order = int(order_raw)
        except (TypeError, ValueError):
            messages.error(request, "Unit order must be a valid integer.")
            return redirect('create_vocabulary_unit')
        if not 0 <= order <= 1_000_000:  # V73: negative order broke the DB CHECK constraint (500)
            messages.error(request, "Unit order must be between 0 and 1,000,000.")
            return redirect('create_vocabulary_unit')

        if VocabularyUnit.objects.filter(order=order).exists():
            messages.error(request, "A vocabulary unit with this order already exists.")
            return redirect('create_vocabulary_unit')

        unit = VocabularyUnit.objects.create(
            title=title,
            order=order,
            description=description,
        )

        messages.success(request, "Vocabulary unit created successfully.")
        return redirect('teacher_vocabulary_unit_detail', unit_id=unit.id)

    return render(request, 'sat/create_vocabulary_unit.html')


@login_required(login_url='/login/')
def teacher_vocabulary_unit_detail(request, unit_id):
    if not is_teacher(request.user):
        return HttpResponseForbidden("Only teachers can manage vocabulary.")

    unit = get_object_or_404(VocabularyUnit, id=unit_id)
    words = VocabularyWord.objects.filter(unit=unit).order_by('word')
    questions = VocabularyQuestion.objects.filter(unit=unit).order_by('id')

    return render(request, 'sat/teacher_vocabulary_unit_detail.html', {
        'unit': unit,
        'words': words,
        'questions': questions,
    })


@login_required(login_url='/login/')
def create_vocabulary_word(request, unit_id):
    if not is_teacher(request.user):
        return HttpResponseForbidden("Only teachers can add vocabulary words.")

    unit = get_object_or_404(VocabularyUnit, id=unit_id)

    if request.method == 'POST':
        word = request.POST.get('word', '').strip()
        meaning = request.POST.get('meaning', '').strip()
        example = request.POST.get('example', '').strip()

        if not word:
            messages.error(request, "Word is required.")
            return redirect('create_vocabulary_word', unit_id=unit.id)

        if not meaning:
            messages.error(request, "Meaning is required.")
            return redirect('create_vocabulary_word', unit_id=unit.id)

        VocabularyWord.objects.create(
            unit=unit,
            word=word,
            meaning=meaning,
            example=example,
        )

        messages.success(request, "Vocabulary word added successfully.")
        return redirect('teacher_vocabulary_unit_detail', unit_id=unit.id)

    return render(request, 'sat/create_vocabulary_word.html', {
        'unit': unit,
    })

def parse_bulk_vocabulary_text(raw_text):
    parsed = []
    bad_lines = []

    text = raw_text.replace('\r\n', '\n').replace('\r', '\n')

    # Склеиваем переносы из PDF: новая запись начинается только с "123. ..."
    merged_lines = []
    current = ""

    for raw_line in text.split('\n'):
        line = raw_line.strip()
        if not line:
            continue

        if re.match(r'^\d+\.\s+', line):
            if current:
                merged_lines.append(current.strip())
            current = line
        else:
            current += " " + line

    if current:
        merged_lines.append(current.strip())

    for original in merged_lines:
        line = re.sub(r'^\d+\.\s*', '', original).strip()

        parts = re.split(r'\s+[—–-]\s+', line, maxsplit=1)

        if len(parts) != 2:
            bad_lines.append(original)
            continue

        word = parts[0].strip()
        meaning = parts[1].strip()

        if not word or not meaning:
            bad_lines.append(original)
            continue

        parsed.append({
            'word': word,
            'meaning': meaning,
            'example': '',
        })

    return parsed, bad_lines


@login_required(login_url='/login/')
def bulk_import_vocabulary_words(request):
    if not is_teacher(request.user):
        return HttpResponseForbidden("Only teachers can import vocabulary words.")

    if request.method == 'POST':
        raw_text = request.POST.get('raw_text', '').strip()

        if not raw_text:
            messages.error(request, "Paste the vocabulary text first.")
            return redirect('bulk_import_vocabulary_words')

        parsed_items, bad_lines = parse_bulk_vocabulary_text(raw_text)

        if not parsed_items:
            messages.error(request, "Nothing valid was parsed. Check the text format.")
            return redirect('bulk_import_vocabulary_words')

        # Убираем дубли:
        # 1) уже существующие в базе
        # 2) повторы внутри самого вставленного текста
        existing_words = {
            w.strip().lower()
            for w in VocabularyWord.objects.values_list('word', flat=True)
        }

        cleaned_items = []
        seen_in_import = set()
        skipped_duplicates = 0

        for item in parsed_items:
            key = item['word'].strip().lower()

            if key in existing_words or key in seen_in_import:
                skipped_duplicates += 1
                continue

            cleaned_items.append(item)
            seen_in_import.add(key)

        if not cleaned_items:
            messages.warning(
                request,
                f"All parsed words were duplicates. Bad lines: {len(bad_lines)}."
            )
            request.session['bulk_vocab_bad_lines'] = bad_lines[:100]
            return redirect('bulk_import_vocabulary_words')

        with transaction.atomic():
            # Гарантируем наличие Unit 1..50
            units_by_order = {u.order: u for u in VocabularyUnit.objects.all()}

            taken_titles = set(VocabularyUnit.objects.values_list('title', flat=True))
            for i in range(1, 51):
                if i not in units_by_order:
                    # V73: titles are unique; "Unit 3" may already exist at another order.
                    title = f"Unit {i}"
                    suffix = 2
                    while title in taken_titles:
                        title = f"Unit {i} ({suffix})"
                        suffix += 1
                    taken_titles.add(title)
                    units_by_order[i] = VocabularyUnit.objects.create(
                        order=i,
                        title=title,
                        description=f"Vocabulary Unit {i}",
                        is_active=True,
                    )

            units = [units_by_order[i] for i in range(1, 51)]

            # Сколько слов уже в каждом юните
            unit_counts = {
                row['unit']: row['count']
                for row in VocabularyWord.objects.values('unit').annotate(count=Count('id'))
            }

            to_create = []
            item_index = 0

            for unit in units:
                current_count = unit_counts.get(unit.id, 0)
                free_slots = max(0, 25 - current_count)

                while free_slots > 0 and item_index < len(cleaned_items):
                    item = cleaned_items[item_index]

                    to_create.append(
                        VocabularyWord(
                            unit=unit,
                            word=item['word'],
                            meaning=item['meaning'],
                            example=item['example'],
                            is_active=True,
                        )
                    )

                    item_index += 1
                    free_slots -= 1

                if item_index >= len(cleaned_items):
                    break

            if to_create:
                VocabularyWord.objects.bulk_create(to_create, batch_size=500)

        imported_count = len(to_create)
        not_imported_count = len(cleaned_items) - imported_count

        if bad_lines:
            request.session['bulk_vocab_bad_lines'] = bad_lines[:100]
        else:
            request.session.pop('bulk_vocab_bad_lines', None)

        if not_imported_count > 0:
            messages.warning(
                request,
                f"Imported {imported_count} words. "
                f"Skipped duplicates: {skipped_duplicates}. "
                f"Unparsed lines: {len(bad_lines)}. "
                f"{not_imported_count} words were not imported because all 50 units are full."
            )
        else:
            messages.success(
                request,
                f"Imported {imported_count} words. "
                f"Skipped duplicates: {skipped_duplicates}. "
                f"Unparsed lines: {len(bad_lines)}."
            )

        return redirect('teacher_vocabulary_units')

    bad_lines = request.session.pop('bulk_vocab_bad_lines', [])
    return render(request, 'sat/bulk_import_vocabulary_words.html', {
        'bad_lines': bad_lines,
    })

@login_required(login_url='/login/')
def create_vocabulary_question(request, unit_id):
    if not is_teacher(request.user):
        return HttpResponseForbidden("Only teachers can add vocabulary questions.")

    unit = get_object_or_404(VocabularyUnit, id=unit_id)

    if request.method == 'POST':
        # Determine which content to use based on the mode
        question_rich = request.POST.get('question_rich', '').strip()
        question_latex = request.POST.get('question_latex', '').strip()

        option_a_rich = request.POST.get('option_a_rich', '').strip()
        option_a_latex = request.POST.get('option_a_latex', '').strip()

        option_b_rich = request.POST.get('option_b_rich', '').strip()
        option_b_latex = request.POST.get('option_b_latex', '').strip()

        option_c_rich = request.POST.get('option_c_rich', '').strip()
        option_c_latex = request.POST.get('option_c_latex', '').strip()

        option_d_rich = request.POST.get('option_d_rich', '').strip()
        option_d_latex = request.POST.get('option_d_latex', '').strip()

        correct_answer = request.POST.get('correct_answer', '').strip().upper()

        # Use rich text if available, otherwise use LaTeX
        question_text = question_rich or question_latex
        option_a = option_a_rich or option_a_latex
        option_b = option_b_rich or option_b_latex
        option_c = option_c_rich or option_c_latex
        option_d = option_d_rich or option_d_latex

        if not all([question_text, option_a, option_b, option_c, option_d, correct_answer]):
            messages.error(request, "All fields are required.")
            return redirect('create_vocabulary_question', unit_id=unit.id)

        if correct_answer not in ['A', 'B', 'C', 'D']:
            messages.error(request, "Correct answer must be A, B, C, or D.")
            return redirect('create_vocabulary_question', unit_id=unit.id)

        if any(len(option) > 255 for option in (option_a, option_b, option_c, option_d)):
            messages.error(request, "Each answer option must be 255 characters or fewer.")
            return redirect('create_vocabulary_question', unit_id=unit.id)

        # V73: the model fields are choice_a..choice_d; option_a.. raised TypeError (500) on every save.
        VocabularyQuestion.objects.create(
            unit=unit,
            question=question_text,
            choice_a=option_a,
            choice_b=option_b,
            choice_c=option_c,
            choice_d=option_d,
            correct_answer=correct_answer,
        )

        messages.success(request, "Vocabulary question added successfully.")
        return redirect('teacher_vocabulary_unit_detail', unit_id=unit.id)

    return render(request, 'sat/create_vocabulary_question.html', {
        'unit': unit,
    })

def get_student_allowed_practice_tests_queryset(membership):
    custom_access_items = StudentPracticeTestAccess.objects.filter(
        membership=membership,
        has_access=True
    )

    allowed_test_ids = custom_access_items.values_list('test_id', flat=True)
    # Consumers that render the queryset should pass it through _sorted_tests;
    # avoid a misleading lexicographic DAY1/DAY10/DAY2 ordering here.
    return Test.objects.filter(pk__in=allowed_test_ids, test_type=Test.TYPE_REGULAR).distinct()

def get_test_mode(test):
    has_english = English_Question.objects.filter(test=test).exists()
    has_math = Math_Question.objects.filter(test=test).exists()

    if has_english and has_math:
        return 'full'
    if has_english:
        return 'ebrw_only'
    if has_math:
        return 'math_only'
    return 'empty'


def get_test_sequence(test, mode='full_test'):
    """Return the module sequence selected for this attempt."""
    supported = [('module_1', 'm1'), ('module_2', 'm2')]
    sequence = []
    mode = _normalize_test_run_mode(mode)

    english_modules = set()
    if mode in ('full_test', 'rw_only'):
        english_modules = set(
            English_Question.objects.filter(test=test, module__in=['module_1', 'module_2'])
            .values_list('module', flat=True)
        )
    elif mode == 'single_english_m1':
        english_modules = set(
            English_Question.objects.filter(test=test, module='module_1')
            .values_list('module', flat=True)
        )
    elif mode == 'single_english_m2':
        english_modules = set(
            English_Question.objects.filter(test=test, module='module_2')
            .values_list('module', flat=True)
        )

    math_modules = set()
    if mode in ('full_test', 'math_only'):
        math_modules = set(
            Math_Question.objects.filter(test=test, module__in=['module_1', 'module_2'])
            .values_list('module', flat=True)
        )
    elif mode == 'single_math_m1':
        math_modules = set(
            Math_Question.objects.filter(test=test, module='module_1')
            .values_list('module', flat=True)
        )
    elif mode == 'single_math_m2':
        math_modules = set(
            Math_Question.objects.filter(test=test, module='module_2')
            .values_list('module', flat=True)
        )

    for db_module, runtime_module in supported:
        if db_module in english_modules:
            sequence.append(('english', runtime_module))
    for db_module, runtime_module in supported:
        if db_module in math_modules:
            sequence.append(('math', runtime_module))
    return sequence


def get_makeup_test_sequence(makeup_test):
    """Return only supported Module 1/2 steps in exam order."""
    supported = [('module_1', 'm1'), ('module_2', 'm2')]
    english_modules = set(
        makeup_test.english_questions.filter(module__in=['module_1', 'module_2'])
        .values_list('module', flat=True)
    )
    math_modules = set(
        makeup_test.math_questions.filter(module__in=['module_1', 'module_2'])
        .values_list('module', flat=True)
    )
    sequence = []
    for db_module, runtime_module in supported:
        if db_module in english_modules:
            sequence.append(('english', runtime_module))
    for db_module, runtime_module in supported:
        if db_module in math_modules:
            sequence.append(('math', runtime_module))
    return sequence


def get_current_test_step(test_stage):
    sequence = get_test_sequence(test_stage.test, mode=getattr(test_stage, 'mode', 'full_test'))

    if not sequence:
        return None

    if test_stage.stage < 1 or test_stage.stage > len(sequence):
        return None

    return sequence[test_stage.stage - 1]


def advance_test_stage(test_stage):
    sequence = get_test_sequence(test_stage.test, mode=getattr(test_stage, 'mode', 'full_test'))

    if not sequence:
        return True

    if test_stage.stage >= len(sequence):
        if test_stage.stage == len(sequence):
            test_stage.stage = len(sequence) + 1
            test_stage.save(update_fields=['stage', 'updated_at'])
        return True

    test_stage.stage += 1
    test_stage.save(update_fields=['stage', 'updated_at'])
    return False


def get_section_start_stage(test, section):
    sequence = get_test_sequence(test)

    for index, (seq_section, seq_module) in enumerate(sequence, start=1):
        if seq_section == section:
            return index

    return None


def _locked_integrity_retake_stage(user, test_obj, classroom):
    if not classroom:
        return None
    return (
        TestStage.objects
        .filter(
            user=user,
            test=test_obj,
            classroom=classroom,
            test_type='regular',
            integrity_retake_locked=True,
        )
        .order_by('-updated_at', '-id')
        .first()
    )


@login_required(login_url='/login/')
@require_POST
def classroom_student_integrity_unlock(request, classroom_id, student_id, test_name):
    classroom = get_object_or_404(Classroom, id=classroom_id)
    if not can_manage_classroom(request.user, classroom):
        return HttpResponseForbidden("You cannot manage this classroom.")
    membership = _get_classroom_student_membership_or_404(classroom, student_id)
    test_obj = get_object_or_404(Test, name=test_name)
    stage = (
        TestStage.objects
        .filter(
            user=membership.user,
            test=test_obj,
            test_type='regular',
        )
        .filter(Q(classroom=classroom) | Q(classroom__isnull=True))
        .order_by('-updated_at', '-id')
        .first()
    )
    if stage:
        stage.integrity_retake_locked = False
        stage.save(update_fields=['integrity_retake_locked', 'updated_at'])
        messages.success(request, f"Another attempt is now allowed for {membership.user.username}.")
    return redirect('classroom_student_integrity_history', classroom_id=classroom.id, student_id=membership.user.id, test_name=test_obj.name)


# Removed shadowed legacy definition: classroom_start_practise (clean v5604)


# Removed shadowed legacy definition: classroom_module_test (clean v5604)


@login_required(login_url='/login/')
def lesson_detail(request, lesson_id):
    lesson = get_object_or_404(Lesson.objects.select_related('package', 'question_type'), id=lesson_id)

    has_purchase = PurchasedLessonPackage.objects.filter(
        user=request.user,
        package=lesson.package
    ).exists()

    if not has_purchase and not request.user.is_staff and not request.user.is_superuser and not is_teacher(request.user):
        return HttpResponseForbidden("This lesson is not assigned to your account.")

    progress, _ = LessonProgress.objects.get_or_create(user=request.user, lesson=lesson)
    questions = lesson.get_random_questions()

    context = {
        'lesson': lesson,
        'progress': progress,
        'questions': questions,
    }
    context.update(student_workspace_context(request.user, active='learn'))
    return render(request, 'sat/lesson_detail.html', context)

@login_required(login_url='/login/')
def classroom_ap_tests(request, classroom_id):
    classroom, role, membership, redirect_response = resolve_classroom_and_role(request, classroom_id)

    if redirect_response:
        return redirect_response

    if role is None:
        return classroom_access_denied(
            request,
            classroom=classroom,
            message="You do not have access to this classroom."
        )

    if not classroom.is_ap_classroom:
        messages.error(request, "This is a SAT classroom. Open SAT tests instead.")
        if role == 'student':
            return redirect('student_classroom_home', classroom_id=classroom.id)
        return redirect('teacher_classroom_root', classroom_id=classroom.id)

    if APExamEvent is None:
        messages.error(request, "AP tests are not available in this installation.")
        if role == 'student':
            return redirect('student_classroom_home', classroom_id=classroom.id)
        return redirect('teacher_classroom_root', classroom_id=classroom.id)

    events = APExamEvent.objects.select_related(
        'exam',
        'exam__ap_class',
    ).filter(
        classrooms=classroom,
        is_public=True,
    ).distinct().order_by('-created_at')

    if role == 'student':
        events = events.filter(exam__status='published')
        events = [event for event in events if event.user_can_see(request.user)]

    template_name = 'sat/classroom_ap_tests_staff.html' if role in ['teacher', 'admin'] else 'sat/classroom_ap_tests.html'
    return render(request, template_name, {
        'classroom': classroom,
        'events': events,
        'role': role,
        'membership': membership,
    })


@login_required(login_url='/login/')
def update_classroom_ap_test_access(request, classroom_id):
    classroom = get_object_or_404(Classroom, id=classroom_id)

    if not can_manage_classroom(request.user, classroom):
        return HttpResponseForbidden("You can manage only your own classrooms.")

    if not classroom.is_ap_classroom:
        messages.error(request, "AP tests can be managed only for AP classrooms.")
        return redirect('teacher_classroom_root', classroom_id=classroom.id)

    if APExamEvent is None:
        messages.error(request, "AP tests are not available in this installation.")
        return redirect('teacher_classroom_root', classroom_id=classroom.id)

    events = list(
        APExamEvent.objects.select_related('exam', 'exam__ap_class')
        .filter(is_public=True)
        .order_by('-created_at')
    )

    if request.method == 'POST':
        selected_event_ids = set(request.POST.getlist('events'))
        selected_events = [event for event in events if str(event.pk) in selected_event_ids]
        classroom.ap_exam_events.set(selected_events)
        _notify_classroom_students(
            classroom,
            notice_type=MakonNotification.TYPE_ACCESS,
            title=f'AP access updated: {classroom.name}',
            message='Your teacher changed the AP events available in this classroom.',
            url=reverse('student_classroom_home_root', args=[classroom.id]),
        )
        messages.success(request, f"AP event access updated for {classroom.name}.")
        return redirect('teacher_access_root')

    selected_event_ids = set(str(pk) for pk in classroom.ap_exam_events.values_list('pk', flat=True))

    return render(request, 'sat/update_classroom_ap_test_access.html', {
        'classroom': classroom,
        'events': events,
        'selected_event_ids': selected_event_ids,
    })


@login_required(login_url='/login/')
def update_classroom_practice_test_access(request, classroom_id):
    """Save a persistent classroom SAT-test policy and sync current students."""
    classroom = get_object_or_404(Classroom, id=classroom_id)

    if not can_manage_classroom(request.user, classroom):
        return HttpResponseForbidden("You can manage only your own classrooms.")

    if not classroom.is_sat_classroom:
        messages.error(request, "SAT tests can be managed only for SAT classrooms.")
        return redirect('teacher_classroom_root', classroom_id=classroom.id)

    memberships = list(
        ClassroomMembership.objects.filter(
            classroom=classroom,
            role='student',
            status='approved'
        ).select_related('user').prefetch_related('section_access')
    )

    eligible_memberships = [
        membership
        for membership in memberships
        if get_membership_section_access_map(membership).get('practice_tests')
    ]

    tests = _sorted_tests(Test.objects.filter(test_type=Test.TYPE_REGULAR).distinct())
    all_test_ids = {str(test.pk) for test in tests}

    integrity_by_test = {
        item.test_id: item
        for item in ClassroomPracticeTestIntegrityPolicy.objects.filter(
            classroom=classroom,
            test_id__in=[test.pk for test in tests],
        )
    }
    for test_item in tests:
        integrity_policy = integrity_by_test.get(test_item.pk)
        test_item.integrity_mode = integrity_policy.mode if integrity_policy else 'standard'
        test_item.integrity_max_violations = integrity_policy.max_violations if integrity_policy else 3
        test_item.integrity_fullscreen_required = (
            integrity_policy.fullscreen_required if integrity_policy else True
        )
        test_item.integrity_monitored_events = (
            list(integrity_policy.monitored_events) if integrity_policy and integrity_policy.monitored_events
            else _default_integrity_events(test_item.integrity_mode)
        )

    policy = ClassroomPracticeTestAccessPolicy.objects.filter(classroom=classroom).first()
    if policy:
        access_mode = policy.access_mode
        if access_mode == ClassroomPracticeTestAccessPolicy.ACCESS_MODE_ALL:
            selected_test_ids = set(all_test_ids)
        else:
            selected_test_ids = set(
                str(pk) for pk in policy.selected_tests.values_list('pk', flat=True)
            )
    else:
        selected_test_ids = set()
        access_mode = 'selected'
        if eligible_memberships:
            first_membership = eligible_memberships[0]
            selected_test_ids = set(
                str(pk) for pk in StudentPracticeTestAccess.objects.filter(
                    membership=first_membership,
                    has_access=True
                ).values_list('test__pk', flat=True)
            )
            if selected_test_ids == all_test_ids and all_test_ids:
                access_mode = 'all'

    if request.method == 'POST':
        access_mode = request.POST.get('access_mode', 'selected')
        selected_test_ids = set(request.POST.getlist('tests'))
        if access_mode not in {'all', 'selected'}:
            access_mode = 'selected'

        if access_mode == 'selected' and not selected_test_ids:
            messages.error(request, "Select at least one practice test.")
            return redirect(f"{reverse('teacher_access_root')}?open=practice-{classroom.id}")

        policy, _ = ClassroomPracticeTestAccessPolicy.objects.update_or_create(
            classroom=classroom,
            defaults={'access_mode': access_mode},
        )

        if access_mode == 'all':
            policy.selected_tests.clear()
            selected_tests = tests
            selected_test_ids = set(all_test_ids)
        else:
            selected_tests = [test for test in tests if str(test.pk) in selected_test_ids]
            policy.selected_tests.set(selected_tests)

        selected_test_pk_set = {test.pk for test in selected_tests}
        ClassroomPracticeTestIntegrityPolicy.objects.filter(
            classroom=classroom,
        ).exclude(test_id__in=selected_test_pk_set).delete()

        for test_item in selected_tests:
            mode = _normalize_integrity_mode(
                request.POST.get(f'integrity_mode__{test_item.pk}'),
                'standard',
            )
            try:
                max_violations = int(
                    request.POST.get(f'integrity_max__{test_item.pk}') or 3
                )
            except (TypeError, ValueError):
                max_violations = 3
            max_violations = max(1, min(max_violations, 10))
            fullscreen_required = (
                request.POST.get(f'integrity_fullscreen__{test_item.pk}') == '1'
            )
            if mode == 'off':
                fullscreen_required = False

            event_field = f'integrity_events__{test_item.pk}'
            if request.POST.get(f'integrity_events_present__{test_item.pk}') == '1':
                monitored_events = [
                    value for value in request.POST.getlist(event_field)
                    if value in SAT_INTEGRITY_EVENT_LABELS
                ]
            else:
                monitored_events = _default_integrity_events(mode)
            if mode == 'off':
                monitored_events = []

            ClassroomPracticeTestIntegrityPolicy.objects.update_or_create(
                classroom=classroom,
                test=test_item,
                defaults={
                    'mode': mode,
                    'max_violations': max_violations,
                    'fullscreen_required': fullscreen_required,
                    'monitored_events': monitored_events,
                },
            )

        membership_ids = [membership.id for membership in eligible_memberships]
        if membership_ids:
            StudentPracticeTestAccess.objects.filter(
                membership_id__in=membership_ids
            ).delete()

            bulk_items = []
            for membership in eligible_memberships:
                for test in selected_tests:
                    bulk_items.append(
                        StudentPracticeTestAccess(
                            membership=membership,
                            test=test,
                            has_access=True
                        )
                    )
            if bulk_items:
                StudentPracticeTestAccess.objects.bulk_create(bulk_items)

        mode_label = (
            'all practice tests'
            if access_mode == 'all'
            else f'{len(selected_tests)} selected practice test(s)'
        )
        _notify_classroom_students(
            classroom,
            notice_type=MakonNotification.TYPE_ACCESS,
            title=f'Practice test access updated: {classroom.name}',
            message=f'Your teacher changed the SAT practice test library ({mode_label}).',
            url=reverse('practice_tests_root'),
        )
        messages.success(
            request,
            f"Classroom default saved: {mode_label}. Applied to {len(eligible_memberships)} "
            "current student(s); future approved students will inherit it automatically."
        )
        return redirect('teacher_access_root')

    return render(request, 'sat/update_classroom_practice_test_access.html', {
        'classroom': classroom,
        'tests': tests,
        'eligible_count': len(eligible_memberships),
        'total_students_count': len(memberships),
        'selected_test_ids': selected_test_ids,
        'access_mode': access_mode,
        'has_saved_policy': bool(policy),
        'integrity_event_choices': tuple(SAT_INTEGRITY_EVENT_LABELS.items()),
    })

# ---------------------------------------------------------------------------
# V50.2.3 Student Workspace rebuild
# ---------------------------------------------------------------------------
# Keep this layer additive.  The V50 student shell is allowed to evolve without
# changing teacher/admin operational pages or the immutable SAT test runner.
from django.core.paginator import Paginator
from django.views.decorators.http import require_http_methods


def _v523_student_memberships(user, *, with_access=False):
    queryset = (
        ClassroomMembership.objects.filter(
            user=user,
            role='student',
            status='approved',
            classroom__is_active=True,
        )
        .select_related('classroom', 'classroom__teacher')
        .order_by('-approved_at', '-requested_at', 'classroom__name')
    )
    if with_access:
        queryset = queryset.prefetch_related('section_access')
    return list(queryset)


def _v523_explicit_test_access(memberships):
    """Tests a teacher opened for this student in a classroom.

    Returns {test_id: {"membership": first membership, "classrooms": [...]}}.
    """
    eligible = {
        membership.id: membership
        for membership in memberships
        if get_membership_section_access_map(membership).get('practice_tests')
    }
    if not eligible:
        return {}
    rows = (
        StudentPracticeTestAccess.objects.filter(
            membership_id__in=eligible.keys(),
            has_access=True,
            test__isnull=False,
            test__is_available=True,
            test__test_type=Test.TYPE_REGULAR,
        )
        .select_related('test', 'membership__classroom')
        .order_by('-membership__approved_at', 'test__name')
    )
    explicit = {}
    for row in rows:
        if not _test_in_active_library(row.test):
            continue
        entry = explicit.setdefault(row.test_id, {'membership': eligible[row.membership_id], 'classrooms': []})
        entry['classrooms'].append(row.membership.classroom)
    return explicit


def _practice_test_library():
    """Every available regular practice test in library order (DAY1..DAY60, then named tests)."""
    return _sorted_tests(Test.objects.filter(is_available=True, test_type=Test.TYPE_REGULAR).distinct())


def _v77_practice_access(user, *, memberships=None):
    """V77: (open tests, locked tests, explicit classroom access) for one student.

    Current SATMakon students (active in Hollihop) open the whole library. Everyone
    else opens the first MAKONBOOK_FREE_PRACTICE_TESTS tests plus any test a teacher
    explicitly opened for them in a classroom; the rest is shown locked.
    """
    if not getattr(user, 'is_authenticated', False):
        return [], [], {}
    library = _practice_test_library()
    memberships = memberships if memberships is not None else _v523_student_memberships(user, with_access=True)
    explicit = _v523_explicit_test_access(memberships)
    if _test_library_privileged(user) or is_active_satmakon_student(user):
        open_ids = {test.pk for test in library}
    else:
        open_ids = {test.pk for test in library[:free_practice_test_limit()]} | set(explicit)
    open_tests = [test for test in library if test.pk in open_ids]
    locked_tests = [test for test in library if test.pk not in open_ids]
    for test_obj in open_tests:
        classrooms = explicit.get(test_obj.pk, {}).get('classrooms', [])
        test_obj.access_classrooms = classrooms
        test_obj.access_classroom_count = len(classrooms)
    return open_tests, locked_tests, explicit


def _v523_test_assignments(user, *, memberships=None):
    """One (test, membership-or-None) pair per practice test the student may open."""
    memberships = memberships if memberships is not None else _v523_student_memberships(user, with_access=True)
    open_tests, _locked, explicit = _v77_practice_access(user, memberships=memberships)
    default_membership = memberships[0] if memberships else None
    return [
        (test_obj, explicit.get(test_obj.pk, {}).get('membership', default_membership))
        for test_obj in open_tests
    ]


def _v550_unified_accessible_tests(user, *, memberships=None):
    """The student's practice test library (V77: Hollihop-based, see _v77_practice_access)."""
    if not getattr(user, 'is_authenticated', False):
        return []
    if user.is_superuser or user.is_staff or is_member(user, ['Admin', 'Tester']) or is_teacher(user):
        return _sorted_tests(
            Test.objects.filter(is_available=True, test_type=Test.TYPE_REGULAR).distinct()
        )
    open_tests, _locked, _explicit = _v77_practice_access(user, memberships=memberships)
    return open_tests


def _test_library_privileged(user):
    return bool(
        getattr(user, 'is_authenticated', False)
        and (
            user.is_superuser
            or user.is_staff
            or is_member(user, ['Admin', 'Tester'])
            or is_teacher(user)
        )
    )


def _user_can_open_placement_test(user, test):
    """Placement tests are global student diagnostics.

    If an administrator marks a Test as Placement Test and it is available,
    every authenticated user may open it. Classroom/group assignment is not
    part of placement-test access.
    """
    if not getattr(user, 'is_authenticated', False):
        return False
    if getattr(test, 'test_type', Test.TYPE_REGULAR) != Test.TYPE_PLACEMENT:
        return False
    return bool(getattr(test, 'is_available', True))


def user_has_test_access(user, test):
    """Route access according to the explicit Test.test_type category.

    Regular tests stay classroom-gated. Placement tests are global to every
    authenticated student when available. Event question banks cannot be opened
    through the normal SAT runner by students; GlobalEvent owns their start window.
    """
    if getattr(test, 'test_type', Test.TYPE_REGULAR) == Test.TYPE_EXAM:
        return can_run_exams(user)  # V133: never teachers, managers or students
    if _test_library_privileged(user):
        return True
    if not getattr(user, 'is_authenticated', False):
        return False

    test_type = getattr(test, 'test_type', Test.TYPE_REGULAR)
    if test_type == Test.TYPE_PLACEMENT:
        return _user_can_open_placement_test(user, test)
    if test_type in (Test.TYPE_EVENT, Test.TYPE_EXAM):
        return False  # V117: exam variants are never opened by students
    # GlobalEvent membership is independent from normal Practice access.
    return any(test.pk == assigned.pk for assigned in _v550_unified_accessible_tests(user))


def _v523_question_models_for_tests(test_ids):
    english = English_Question.objects.filter(test_id__in=test_ids).select_related('domain', 'type', 'test')
    math = Math_Question.objects.filter(test_id__in=test_ids).select_related('domain', 'type', 'test')
    return english, math


def _v523_practice_topics(user, *, assignments=None):
    assignments = assignments if assignments is not None else _v523_test_assignments(user)
    test_ids = [test.pk for test, _ in assignments]
    if not test_ids:
        return []
    english, math = _v523_question_models_for_tests(test_ids)
    rows = []
    for section, qs in (('english', english), ('math', math)):
        counts = (
            qs.filter(type__isnull=False)
            .values('type_id', 'type__name', 'type__domain__name')
            .annotate(total=Count('id'))
            .order_by('type__domain__name', 'type__name')
        )
        for row in counts:
            rows.append({
                'section': section,
                'type_id': row['type_id'],
                'name': row['type__name'] or 'Mixed practice',
                'domain': row['type__domain__name'] or ('Reading & Writing' if section == 'english' else 'Math'),
                'count': row['total'],
                'icon': 'bi-book' if section == 'english' else 'bi-calculator',
            })
    return rows


def _v523_due_items(user, limit=6):
    items = []
    for test in _v550_unified_accessible_tests(user)[:8]:
        active_tests, _past_tests = _split_tests_by_user_progress(
            user,
            [test],
            classroom=None,
            unified=True,
        )
        if not active_tests:
            continue
        active_test = active_tests[0]
        source_count = int(getattr(test, 'access_classroom_count', 0) or 0)
        source_label = f'{source_count} classroom' if source_count == 1 else f'{source_count} classrooms'
        if getattr(active_test, 'has_active_attempt', False):
            meta = f'{active_test.progress_percent}% complete · {source_label}'
        else:
            meta = source_label
        items.append({
            'kind': 'SAT test',
            'title': str(test.name),
            'meta': meta,
            'url': reverse('practice_test_start_root', kwargs={'pk': test.name}),
            'icon': 'bi-clipboard2-check',
        })
        if len(items) >= 4:
            break

    decks = list(
        VocabularyDeck.objects.filter(owner=user)
        .select_related('source_unit')
        .annotate(word_count=Count('words'))
    )
    decks = _sort_vocabulary_decks(decks)
    _decorate_vocabulary_decks(user, decks)
    for deck in decks:
        if deck.due_count:
            items.append({
                'kind': 'Vocabulary',
                'title': deck.title,
                'meta': f'{deck.due_count} due',
                'url': reverse('vocabulary_deck_study_root', kwargs={'deck_id': deck.id}),
                'icon': 'bi-journal-bookmark',
            })
        if len(items) >= limit:
            break

    if APExamEvent is not None and len(items) < limit:
        for event in APExamEvent.objects.filter(is_public=True).select_related('exam').order_by('-updated_at')[:12]:
            try:
                visible = event.user_can_see(user)
            except Exception:
                visible = False
            if visible and event.status in {'live', 'scheduled'}:
                items.append({
                    'kind': 'AP',
                    'title': event.title,
                    'meta': 'Live now' if event.is_live_now else 'Scheduled',
                    'url': reverse('apclasses:event_detail', kwargs={'slug': event.slug}),
                    'icon': 'bi-layers',
                })
                if len(items) >= limit:
                    break
    return items[:limit]


def _v523_weak_topics(user, limit=4):
    modules = list(
        TestModule.objects.filter(user=user, test__isnull=False)
        .select_related('test')
        .order_by('-created')[:16]
    )
    english_ids, math_ids = set(), set()
    parsed = []
    for module in modules:
        try:
            payload = json.loads(module.answers or '{"answers": []}')
        except Exception:
            continue
        answers = payload.get('answers') or []
        parsed.append((module.section, answers))
        target = english_ids if str(module.section).lower() == 'english' else math_ids
        for item in answers:
            try:
                target.add(int(item.get('questionID')))
            except (TypeError, ValueError):
                pass
    english_map = English_Question.objects.filter(id__in=english_ids).select_related('type', 'domain').in_bulk()
    math_map = Math_Question.objects.filter(id__in=math_ids).select_related('type', 'domain').in_bulk()
    stats = defaultdict(lambda: {'total': 0, 'wrong': 0, 'section': ''})
    for section, answers in parsed:
        is_english = str(section).lower() == 'english'
        qmap = english_map if is_english else math_map
        for item in answers:
            try:
                question = qmap.get(int(item.get('questionID')))
            except (TypeError, ValueError):
                question = None
            if not question:
                continue
            response = item.get('answer')
            if is_english:
                correct = check_english_answer(question, response)
            elif getattr(question, 'written', False):
                correct = check_written(response, question.answer)
            else:
                correct = str(response or '').strip().upper() == str(question.answer or '').strip().upper()
            label = getattr(getattr(question, 'type', None), 'name', None) or getattr(getattr(question, 'domain', None), 'name', None) or ('Reading & Writing' if is_english else 'Math')
            bucket = stats[label]
            bucket['total'] += 1
            bucket['wrong'] += 0 if correct else 1
            bucket['section'] = 'english' if is_english else 'math'
    result = []
    for name, row in stats.items():
        if not row['total']:
            continue
        accuracy = round(((row['total'] - row['wrong']) / row['total']) * 100)
        result.append({
            'name': name,
            'section': row['section'],
            'total': row['total'],
            'wrong': row['wrong'],
            'accuracy': accuracy,
        })
    result.sort(key=lambda row: (row['accuracy'], -row['wrong'], row['name']))
    return result[:limit]


def _v523_roadmap_snapshot(user, membership):
    if not membership:
        return {'title': 'No active roadmap', 'progress': 0, 'completed': 0, 'total': 0, 'url': reverse('student_classrooms_root')}
    rows = StudentProgress.objects.filter(classroom=membership.classroom, student=user)
    total = sum(int(row.total_items or 0) for row in rows)
    completed = sum(int(row.completed_items or 0) for row in rows)
    progress = round((completed / total) * 100) if total else 0
    return {
        'title': membership.classroom.name,
        'progress': progress,
        'completed': completed,
        'total': total,
        'url': reverse('student_classroom_home_root', kwargs={'classroom_id': membership.classroom_id}),
    }


@login_required(login_url='/login/')
def student_practice(request):
    memberships = _v523_student_memberships(request.user, with_access=True)
    assignments = _v523_test_assignments(request.user, memberships=memberships)
    context = student_workspace_context(request.user, active='practice', approved_memberships=memberships)
    context.update({
        'practice_topics': _v523_practice_topics(request.user, assignments=assignments),
        'practice_locked': not bool(assignments),
        'assigned_test_count': len(assignments),
    })
    return render(request, 'sat/student_practice.html', context)



def _apply_pretest_config_metadata(test_obj, overview, classroom=None):
    mode_stats = {}
    for item in overview.get('test_mode_options', []):
        mode_stats[item.get('mode')] = item
    for item in overview.get('single_module_options', []):
        mode_stats[item.get('mode')] = item

    def apply_mode(prefix, mode):
        item = mode_stats.get(mode) or {}
        question_count = int(item.get('question_count') or 0)
        duration_minutes = int(item.get('duration_minutes') or 0)
        module_count = int(item.get('module_count') or 0)

        setattr(test_obj, f'preconfig_{prefix}_questions', question_count)
        setattr(test_obj, f'preconfig_{prefix}_minutes', duration_minutes)
        setattr(test_obj, f'preconfig_{prefix}_modules', module_count)
        # V55.4.2: keep the pre-test modal contract explicit.  The batched
        # metadata path must expose the same availability flags as the
        # historical per-test decorator.
        setattr(test_obj, f'preconfig_{prefix}_available', module_count > 0)

    apply_mode('full', 'full_test')
    apply_mode('rw', 'rw_only')
    apply_mode('math', 'math_only')
    apply_mode('english_m1', 'single_english_m1')
    apply_mode('english_m2', 'single_english_m2')
    apply_mode('math_m1', 'single_math_m1')
    apply_mode('math_m2', 'single_math_m2')

    classroom_config = _classroom_integrity_config(test_obj, classroom)
    if classroom_config:
        test_obj.preconfig_integrity_locked = True
        test_obj.preconfig_integrity_mode = classroom_config['mode']
        test_obj.preconfig_integrity_max = classroom_config['max_violations']
        test_obj.preconfig_integrity_fullscreen = classroom_config['fullscreen_required']
    else:
        test_obj.preconfig_integrity_locked = False
        test_obj.preconfig_integrity_mode = ''
        test_obj.preconfig_integrity_max = 3
        test_obj.preconfig_integrity_fullscreen = True
    return test_obj


def _decorate_pretest_config_metadata(test_obj, user, classroom=None):
    """Attach accurate mode + integrity metadata used by the pre-test modal."""
    overview = _build_test_start_overview(test_obj, user, mode='full_test')
    return _apply_pretest_config_metadata(test_obj, overview, classroom=classroom)


def _decorate_pretest_config_metadata_batch(tests, user, classroom=None):
    """Decorate an entire test library without doing per-card question queries.

    V55.4.1 reuses inventory already collected by
    ``_split_tests_by_user_progress``.  A standalone caller still gets one
    two-query batch for all missing tests.
    """
    rows = list(tests or [])
    if not rows:
        return rows

    missing_ids = [
        test.pk
        for test in rows
        if getattr(test, '_makon_module_inventory', None) is None
    ]
    fallback_inventory = _test_module_inventory(missing_ids) if missing_ids else {}

    durations = {
        'english': _module_duration_seconds(user, 'english'),
        'math': _module_duration_seconds(user, 'math'),
    }
    for test_obj in rows:
        module_counts = getattr(test_obj, '_makon_module_inventory', None)
        if module_counts is None:
            module_counts = fallback_inventory.get(test_obj.pk, {})
        overview = _build_test_start_overview_from_inventory(
            module_counts, user, mode='full_test', durations=durations
        )
        _apply_pretest_config_metadata(test_obj, overview, classroom=classroom)
    return rows


def _build_unified_attempt_history(user):
    """Return immutable scored attempts, newest first, across all old/new scopes.

    History intentionally ignores current classroom access. Removing a student's
    access to a test must never erase a result they already earned.
    """
    reviews = list(
        TestReview.objects
        .filter(
            user=user,
            test__isnull=False,
            test_type='regular',
            score__isnull=False,
        )
        .select_related('test', 'classroom')
        .only(
            'id', 'key', 'test_id', 'classroom_id', 'score', 'attempt_id', 'created_at',
            'run_mode', 'integrity_mode', 'integrity_violation_count',
            'integrity_fullscreen_required', 'integrity_terminated',
            'test__name', 'classroom__id', 'classroom__name',
        )
        .order_by('created_at', 'id')
    )
    if not reviews:
        return []

    # One history row per attempt. Keep the newest review if legacy data ever
    # contains duplicate scored rows for the same attempt_id.
    deduped = {}
    for review in reviews:
        key = (review.test_id, str(review.attempt_id or review.pk))
        deduped[key] = review
    ordered = list(deduped.values())

    attempt_ids = [review.attempt_id for review in ordered if review.attempt_id]
    module_slots = defaultdict(set)
    if attempt_ids:
        for test_id, attempt_id, section, module in TestModule.objects.filter(
            user=user,
            test_type='regular',
            attempt_id__in=attempt_ids,
        ).values_list('test_id', 'attempt_id', 'section', 'module'):
            module_slots[(test_id, str(attempt_id))].add((
                _normalize_test_section(section),
                _normalize_test_module(module),
            ))

    attempt_numbers = defaultdict(int)
    history = []
    for review in ordered:
        key = (review.test_id, str(review.attempt_id or review.pk))
        slots = module_slots.get(key, set())
        stored_mode = str(getattr(review, 'run_mode', '') or '').strip().lower()
        inferred_mode = _infer_test_run_mode_from_slots(slots)
        if stored_mode in SAT_TEST_RUN_MODES:
            mode = _normalize_test_run_mode(stored_mode, 'full_test')
            # Defensive repair for rows created by old code/defaults before the
            # immutable snapshot was written. A scored full test cannot have
            # only one subject/module in its immutable TestModule set.
            if mode == 'full_test' and slots and inferred_mode != 'full_test':
                mode = inferred_mode
        else:
            mode = inferred_mode
        integrity_mode = str(getattr(review, 'integrity_mode', '') or '').strip().lower()
        if integrity_mode not in {'off', 'standard', 'strict'}:
            integrity_mode = 'unknown'

        attempt_numbers[review.test_id] += 1
        history.append({
            'review': review,
            'test': review.test,
            'name': review.test.name,
            'score': review.score,
            'completed_at': review.created_at,
            'attempt_id': review.attempt_id,
            'attempt_number': attempt_numbers[review.test_id],
            'mode': mode,
            'mode_label': _test_run_mode_label(mode),
            'module_count': len(slots),
            'integrity_mode': integrity_mode,
            'integrity_violation_count': int(getattr(review, 'integrity_violation_count', 0) or 0),
            'integrity_fullscreen_required': bool(getattr(review, 'integrity_fullscreen_required', False)),
            'integrity_terminated': bool(getattr(review, 'integrity_terminated', False)),
            'result_url': _results_url_for_test(review.test, review_key=review.key),
            'legacy_classroom_attempt': bool(review.classroom_id),
        })

    return list(reversed(history))


def _build_unified_tests_stage2(user, tests):
    """Build the V55 Stage 2 Available / In Progress / History workspace."""
    tests = list(tests)
    old_active, old_past = _split_tests_by_user_progress(
        user,
        tests,
        classroom=None,
        unified=True,
    )

    # _split_tests_by_user_progress decorates the original Test objects. Available
    # is therefore the access library itself, not a mixture of access + history.
    available_tests = tests
    history_attempts = _build_unified_attempt_history(user)

    history_count_by_test = defaultdict(int)
    for item in history_attempts:
        history_count_by_test[item['test'].pk] += 1

    in_progress_tests = []
    for test in available_tests:
        test.completed_attempt_count = history_count_by_test.get(test.pk, 0)
        if test.has_active_attempt or test.stage_complete_without_review:
            in_progress_tests.append(test)

    return {
        'available_tests': available_tests,
        'in_progress_tests': in_progress_tests,
        'history_attempts': history_attempts,
        # Compatibility aliases for older tests/temporary integrations.
        'active_tests': old_active,
        'past_tests': old_past,
    }


@login_required(login_url='/login/')
def practice_tests_legacy(request):
    """V78: /tests/ was the shared library address; send each role to its own one."""
    return redirect(practice_library_url(request.user))


@login_required(login_url='/login/')
def practice_tests(request):
    # V55 Stage 2 — access library, live attempts, and immutable attempt history
    # are intentionally three separate concepts.
    # V78: staff have their own library (/teacher/, /manager/, ... practice-tests/).
    if not should_use_student_workspace(request.user):
        return redirect(practice_library_url(request.user))

    memberships = _v523_student_memberships(request.user, with_access=True)
    tests, locked_tests, _explicit = _v77_practice_access(request.user, memberships=memberships)
    context = student_workspace_context(
        request.user,
        active='tests',
        approved_memberships=memberships,
    )
    # V77: no "join a classroom first" lock any more; non-students see the free tests
    # and the rest of the library locked with an explanation.
    context['tests_locked'] = False
    context['tests_unassigned'] = not tests
    context['locked_practice_tests'] = locked_tests
    context['is_current_satmakon_student'] = is_active_satmakon_student(request.user)
    context['free_practice_test_limit'] = free_practice_test_limit()

    workspace = _build_unified_tests_stage2(request.user, tests)
    # V55.4: build all card mode stats in two grouped question queries instead
    # of rebuilding the same overview dozens of times per test card.
    _decorate_pretest_config_metadata_batch(
        workspace['available_tests'], request.user, classroom=None
    )

    history = workspace['history_attempts']
    scores = [item['score'] for item in history if item['score'] is not None]
    context.update({
        **workspace,
        'practice_summary': {
            'available': len(workspace['available_tests']),
            'in_progress': len(workspace['in_progress_tests']),
            'history': len(history),
            'best_score': max(scores) if scores else None,
            # Compatibility counters during the V55 transition.
            'active': len(workspace['available_tests']),
            'past': len(history),
            'resumable': len(workspace['in_progress_tests']),
        },
        'show_lessons': False,
        'unified_tests': True,
        'attempt_history_v55': True,
    })
    return render(request, 'sat/practice_tests.html', context)


@login_required(login_url='/login/')
@ensure_csrf_cookie  # V79: answer checks use fetch(); without the cookie a fresh session got 403
def student_topic_practice(request, section, type_id):
    section = str(section).lower()
    if section not in {'english', 'math'}:
        raise Http404
    assignments = _v523_test_assignments(request.user)
    test_ids = [test.pk for test, _ in assignments]
    if not test_ids:
        return redirect('student_practice_root')
    model = English_Question if section == 'english' else Math_Question
    type_obj = get_object_or_404(QuestionType, pk=type_id)
    pool = list(
        model.objects.filter(test_id__in=test_ids, type_id=type_id)
        .select_related('domain', 'type', 'test')
        .order_by('test_id', 'module', 'number')[:40]
    )
    requested_question = request.GET.get('question')
    pinned = None
    if requested_question and str(requested_question).isdigit():
        pinned = next((item for item in pool if item.pk == int(requested_question)), None)
    if pinned:
        pool = [item for item in pool if item.pk != pinned.pk]
    if len(pool) > (9 if pinned else 10):
        random.shuffle(pool)
        pool = pool[:(9 if pinned else 10)]
    if pinned:
        pool.insert(0, pinned)
    context = student_workspace_context(request.user, active='practice')
    context.update({'practice_questions': pool, 'practice_section': section, 'practice_type': type_obj})
    return render(request, 'sat/student_topic_practice.html', context)


@login_required(login_url='/login/')
@require_POST
def student_topic_check(request):
    try:
        payload = json.loads(request.body.decode('utf-8'))
        section = str(payload.get('section') or '').lower()
        question_id = int(payload.get('question_id'))
        response = payload.get('answer')
    except (TypeError, ValueError, AttributeError, json.JSONDecodeError):  # V73: AttributeError = JSON list body
        return JsonResponse({'ok': False, 'error': 'Invalid answer payload.'}, status=400)
    if section not in {'english', 'math'}:
        return JsonResponse({'ok': False, 'error': 'Invalid section.'}, status=400)
    model = English_Question if section == 'english' else Math_Question
    question = model.objects.filter(pk=question_id).select_related('test').first()
    if not question or not question.test or not user_has_test_access(request.user, question.test):
        return JsonResponse({'ok': False, 'error': 'Question is not assigned to your account.'}, status=403)
    if section == 'english':
        correct = check_english_answer(question, response)
        reference = reference_answer(question)
    elif question.written:
        correct = check_written(response, question.answer)
        reference = question.answer or ''
    else:
        correct = str(response or '').strip().upper() == str(question.answer or '').strip().upper()
        reference = question.answer or ''
    payload = {'ok': True, 'correct': bool(correct), 'answer': reference, 'explanation': question.explained or ''}
    if is_makon(question):
        # Safe HTML rendered on the server; the page inserts it as is.
        payload['explanation_html'] = str(question_display(question, 'explained'))
    return JsonResponse(payload)


@login_required(login_url='/login/')
def student_question_bank(request):
    assignments = _v523_test_assignments(request.user)
    test_ids = [test.pk for test, _ in assignments]
    context = student_workspace_context(request.user, active='question-bank')
    context['question_bank_locked'] = not bool(test_ids)
    query = (request.GET.get('q') or '').strip()
    subject = (request.GET.get('subject') or 'all').lower()
    module = (request.GET.get('module') or 'all').lower()
    type_id = request.GET.get('type')
    cards = []
    accessible_type_ids = set()
    totals = {'english': 0, 'math': 0, 'm1': 0, 'm2': 0}
    if test_ids:
        for sec, model in (('english', English_Question), ('math', Math_Question)):
            qs = model.objects.filter(test_id__in=test_ids).select_related('type', 'domain', 'test')
            totals[sec] = qs.count()
            accessible_type_ids.update(qs.exclude(type_id__isnull=True).values_list('type_id', flat=True))
            totals['m1'] += qs.filter(module='module_1').count()
            totals['m2'] += qs.filter(module='module_2').count()
            if subject != 'all' and sec != subject:
                continue
            if module in {'m1', 'm2'}:
                qs = qs.filter(module='module_1' if module == 'm1' else 'module_2')
            if type_id and str(type_id).isdigit():
                qs = qs.filter(type_id=int(type_id))
            if query:
                qs = qs.filter(Q(question__icontains=query) | Q(passage__icontains=query) | Q(type__name__icontains=query) | Q(domain__name__icontains=query))
            for question in qs.order_by('test_id', 'module', 'number')[:240]:
                cards.append({'section': sec, 'question': question})
        cards.sort(key=lambda row: (str(row['question'].test_id), str(row['question'].module), int(row['question'].number or 0)))
    paginator = Paginator(cards, 24)
    page = paginator.get_page(request.GET.get('page') or 1)
    context.update({
        'question_page': page,
        'question_query': query,
        'question_subject': subject,
        'question_module': module,
        'question_type_id': str(type_id or ''),
        'question_types': QuestionType.objects.filter(pk__in=accessible_type_ids).select_related('domain').order_by('domain__name', 'name'),
        'question_totals': totals,
        'question_total_accessible': totals['english'] + totals['math'],
    })
    return render(request, 'sat/student_question_bank.html', context)


@login_required(login_url='/login/')
def student_classrooms(request):
    context = student_workspace_context(request.user, active='classrooms')
    context.update({
        'pending_memberships': ClassroomMembership.objects.filter(user=request.user, role='student', status='pending').select_related('classroom').order_by('-requested_at'),
        'rejected_memberships': ClassroomMembership.objects.filter(user=request.user, role='student', status='rejected').select_related('classroom').order_by('-requested_at'),
    })
    return render(request, 'sat/student_classrooms.html', context)


def _v524_homework_for_student(user):
    classroom_ids = list(
        ClassroomMembership.objects.filter(
            user=user, role='student', status='approved', classroom__is_active=True
        ).values_list('classroom_id', flat=True)
    )
    if not classroom_ids:
        return ClassroomHomeworkAssignment.objects.none()
    return (
        ClassroomHomeworkAssignment.objects.filter(classroom_id__in=classroom_ids, is_active=True)
        .filter(Q(assign_all=True) | Q(assigned_students=user))
        .select_related('classroom', 'test', 'vocabulary_unit', 'created_by')
        .distinct()
        .order_by('due_at', '-created_at')
    )


def _homework_submission_for_student(assignment, user, *, create=False):
    """Return one student's personal state for an assignment.

    Missing rows intentionally mean NOT_STARTED. This keeps assignment creation
    cheap even for large classrooms and avoids fan-out writes when teachers edit
    target students.
    """
    if not assignment or not getattr(user, 'is_authenticated', False):
        return None
    queryset = ClassroomHomeworkSubmission.objects.filter(
        assignment=assignment,
        student=user,
    )
    if not create:
        return queryset.first()
    submission, _created = ClassroomHomeworkSubmission.objects.get_or_create(
        assignment=assignment,
        student=user,
        defaults={
            'status': ClassroomHomeworkSubmission.STATUS_NOT_STARTED,
            'source': ClassroomHomeworkSubmission.SOURCE_HOMEWORK,
        },
    )
    return submission


def _decorate_homework_submission_state(assignments, user):
    """Attach personal submission state to assignment objects without N+1 queries."""
    rows = list(assignments or [])
    assignment_ids = [row.pk for row in rows if getattr(row, 'pk', None)]
    if not assignment_ids:
        return rows
    submissions = {
        item.assignment_id: item
        for item in ClassroomHomeworkSubmission.objects.filter(
            assignment_id__in=assignment_ids,
            student=user,
        ).select_related('test_review', 'vocabulary_quiz_attempt')
    }
    label_map = dict(ClassroomHomeworkSubmission.STATUS_CHOICES)
    for assignment in rows:
        submission = submissions.get(assignment.pk)
        status = submission.status if submission else ClassroomHomeworkSubmission.STATUS_NOT_STARTED
        assignment.student_submission = submission
        assignment.student_submission_status = status
        assignment.student_submission_label = label_map.get(status, 'Not started')
        assignment.student_submission_started_at = submission.started_at if submission else None
        assignment.student_submission_completed_at = submission.completed_at if submission else None
        assignment.student_submission_submitted_at = submission.submitted_at if submission else None
        verdict = submission.teacher_verdict if submission else ''
        assignment.student_teacher_verdict = verdict
        assignment.student_teacher_verdict_label = dict(ClassroomHomeworkSubmission.VERDICT_CHOICES).get(verdict, '')
        assignment.student_teacher_note = submission.teacher_note if submission else ''
    return rows




# ---------------------------------------------------------------------------
# V55.3 — Homework ↔ unified SAT attempt integration
# ---------------------------------------------------------------------------

_HOMEWORK_INTEGRITY_RANK = {
    'unknown': -1,
    ClassroomHomeworkAssignment.INTEGRITY_OFF: 0,
    ClassroomHomeworkAssignment.INTEGRITY_STANDARD: 1,
    ClassroomHomeworkAssignment.INTEGRITY_STRICT: 2,
}


def _homework_assignment_is_open(assignment, *, at=None):
    if not assignment or not assignment.is_active:
        return False
    at = at or timezone.now()
    return not assignment.due_at or at <= assignment.due_at


def _homework_integrity_config(assignment):
    mode = _normalize_integrity_mode(
        getattr(assignment, 'required_integrity_mode', None),
        ClassroomHomeworkAssignment.INTEGRITY_STANDARD,
    )
    return {
        'mode': mode,
        'max_violations': 3,
        'fullscreen_required': mode != ClassroomHomeworkAssignment.INTEGRITY_OFF,
        'monitored_events': _default_integrity_events(mode),
        'locked': True,
    }


def _homework_attempt_mode_covers(test_obj, attempt_mode, required_mode):
    attempt_slots = {
        (_normalize_test_section(section), _normalize_test_module(module))
        for section, module in get_test_sequence(test_obj, mode=_normalize_test_run_mode(attempt_mode))
    }
    required_slots = {
        (_normalize_test_section(section), _normalize_test_module(module))
        for section, module in get_test_sequence(test_obj, mode=_normalize_test_run_mode(required_mode))
    }
    return bool(required_slots) and required_slots.issubset(attempt_slots)


def _homework_integrity_satisfies(actual_mode, required_mode):
    actual = str(actual_mode or 'unknown').strip().lower()
    required = _normalize_integrity_mode(
        required_mode,
        ClassroomHomeworkAssignment.INTEGRITY_STANDARD,
    )
    return _HOMEWORK_INTEGRITY_RANK.get(actual, -1) >= _HOMEWORK_INTEGRITY_RANK.get(required, 1)


def _attempt_completion_time(user, test_obj, attempt_id):
    if not attempt_id:
        return None
    row = (
        TestModule.objects
        .filter(
            user=user,
            test=test_obj,
            test_type='regular',
            attempt_id=attempt_id,
        )
        .order_by('-created_at', '-created', '-id')
        .values('created_at', 'created')
        .first()
    )
    if not row:
        return None
    return row.get('created_at') or row.get('created')


def _review_attempt_started_at(review):
    if not review or not review.attempt_id:
        return None
    if getattr(review, 'attempt_started_at', None):
        return review.attempt_started_at
    stage = (
        TestStage.objects
        .filter(
            user_id=review.user_id,
            test_id=review.test_id,
            test_type='regular',
            attempt_id=review.attempt_id,
        )
        .order_by('-updated_at', '-id')
        .first()
    )
    if stage:
        return getattr(stage, 'attempt_started_at', None) or stage.created_at
    return None


def _homework_review_matches_assignment(review, assignment, *, require_open_now=False):
    """Return True only when one scored attempt can legitimately satisfy homework."""
    if not review or not assignment or not assignment.test_id:
        return False
    if review.test_id != assignment.test_id or review.user_id is None or review.score is None:
        return False
    if not assignment.is_active:
        return False
    if require_open_now and not _homework_assignment_is_open(assignment):
        return False

    started_at = _review_attempt_started_at(review)
    # Never let an attempt that predates the assignment close newly-created HW.
    if not started_at or started_at < assignment.created_at:
        return False

    completed_at = _attempt_completion_time(review.user, assignment.test, review.attempt_id) or review.created_at
    if assignment.due_at and completed_at and completed_at > assignment.due_at:
        return False

    if not _homework_attempt_mode_covers(
        assignment.test,
        getattr(review, 'run_mode', None),
        assignment.required_test_mode,
    ):
        return False

    if not _homework_integrity_satisfies(
        getattr(review, 'integrity_mode', None),
        assignment.required_integrity_mode,
    ):
        return False

    # A Standard/Strict homework cannot be satisfied by an attempt that the
    # integrity engine forcibly terminated at the strike limit.
    if assignment.required_integrity_mode != ClassroomHomeworkAssignment.INTEGRITY_OFF:
        if bool(getattr(review, 'integrity_terminated', False)):
            return False

    return True


def _matching_homework_for_review(user, review, *, require_open_now=True):
    if not review or not review.test_id:
        return []
    assignments = list(
        _v524_homework_for_student(user)
        .filter(
            assignment_type=ClassroomHomeworkAssignment.TYPE_TEST,
            test_id=review.test_id,
        )
        .select_related('classroom', 'test')
        .order_by('due_at', 'created_at', 'id')
    )
    return [
        assignment for assignment in assignments
        if _homework_review_matches_assignment(
            review,
            assignment,
            require_open_now=require_open_now,
        )
    ]


def _sync_homework_from_scored_review(user, review):
    """Link a scored SAT attempt to homework.

    Homework-launched attempts express submission intent at launch, so a valid
    result is submitted automatically. Ordinary /tests/ attempts are only
    marked COMPLETED and require the student's explicit confirmation.
    """
    if not review or not review.attempt_id:
        return {'auto_submitted': [], 'candidates': []}

    linked_rows = list(
        ClassroomHomeworkSubmission.objects.filter(
            student=user,
            attempt_id=review.attempt_id,
            source=ClassroomHomeworkSubmission.SOURCE_HOMEWORK,
            assignment__assignment_type=ClassroomHomeworkAssignment.TYPE_TEST,
            assignment__test_id=review.test_id,
        ).select_related('assignment__classroom', 'assignment__test')
    )
    linked_ids = {row.assignment_id for row in linked_rows}

    auto_submitted = []
    for submission in linked_rows:
        assignment = submission.assignment
        if submission.status == ClassroomHomeworkSubmission.STATUS_SUBMITTED:
            continue
        if _homework_review_matches_assignment(review, assignment, require_open_now=False):
            submission.mark_submitted(
                source=ClassroomHomeworkSubmission.SOURCE_HOMEWORK,
                attempt_id=review.attempt_id,
                test_review=review,
            )
            auto_submitted.append(assignment)
        else:
            # The work finished, but missed the deadline or violated a required
            # mode/integrity rule. Keep the result linked for teacher/student
            # audit without falsely calling it submitted.
            submission.mark_completed(
                source=ClassroomHomeworkSubmission.SOURCE_HOMEWORK,
                attempt_id=review.attempt_id,
                test_review=review,
            )

    candidates = []
    for assignment in _matching_homework_for_review(user, review, require_open_now=True):
        if assignment.pk in linked_ids:
            continue
        submission = _homework_submission_for_student(assignment, user, create=True)
        if submission.status == ClassroomHomeworkSubmission.STATUS_SUBMITTED:
            continue
        submission.mark_completed(
            source=ClassroomHomeworkSubmission.SOURCE_PRACTICE_TESTS,
            attempt_id=review.attempt_id,
            test_review=review,
        )
        candidates.append(assignment)

    return {'auto_submitted': auto_submitted, 'candidates': candidates}


def _homework_assignment_for_test_request(request, test_obj):
    raw = (request.GET.get('homework') or request.POST.get('homework') or '').strip()
    if not raw.isdigit():
        return None
    assignment = (
        _v524_homework_for_student(request.user)
        .filter(
            pk=int(raw),
            assignment_type=ClassroomHomeworkAssignment.TYPE_TEST,
            test=test_obj,
        )
        .select_related('classroom', 'test')
        .first()
    )
    return assignment


def _homework_stage_matches_assignment(stage, assignment):
    if not stage or not assignment:
        return False
    started_at = getattr(stage, 'attempt_started_at', None) or stage.created_at
    if not started_at or started_at < assignment.created_at:
        return False
    if not _homework_attempt_mode_covers(stage.test, stage.mode, assignment.required_test_mode):
        return False
    if not _homework_integrity_satisfies(stage.integrity_mode, assignment.required_integrity_mode):
        return False
    return True


def _claim_homework_test_stage(user, test_obj, assignment):
    """Claim a canonical attempt for a homework launch without classroom scope."""
    with transaction.atomic():
        User.objects.select_for_update().filter(pk=user.pk).first()

        current = _get_resumable_stage(user, test_obj, classroom=None)
        if current:
            if _homework_stage_matches_assignment(current, assignment):
                return current, None, False
            return None, current, False

        blocked = _find_other_resumable_regular_stage(
            user,
            test_obj=test_obj,
            classroom=None,
        )
        if blocked:
            return None, blocked, False

        stage = _latest_regular_test_stage(user, test_obj, classroom=None)
        if stage:
            if _stage_attempt_is_complete(stage):
                _ensure_scored_review_for_attempt(
                    user, test_obj, stage.attempt_id, classroom=None,
                )
            if not stage.resolve():
                return None, stage, False
            stage.mode = _normalize_test_run_mode(assignment.required_test_mode)
            stage.attempt_started_at = timezone.now()
            stage.save(update_fields=['mode', 'attempt_started_at', 'updated_at'])
            _apply_stage_integrity_config(stage, _homework_integrity_config(assignment), reset_count=True)
            return stage, None, True

        stage = TestStage.objects.create(
            user=user,
            test=test_obj,
            classroom=None,
            test_type='regular',
            stage=1,
            mode=_normalize_test_run_mode(assignment.required_test_mode),
            attempt_started_at=timezone.now(),
        )
        _apply_stage_integrity_config(stage, _homework_integrity_config(assignment), reset_count=True)
        return stage, None, True


def _homework_countdown_payload(assignment):
    if not assignment or not assignment.due_at:
        return None
    return int(assignment.due_at.timestamp() * 1000)

def _v524_ensure_unit_deck(user, unit):
    deck = VocabularyDeck.objects.filter(owner=user, source_unit=unit).first()
    if deck:
        return deck
    active_words = list(unit.words.filter(is_active=True).order_by('id'))
    if not active_words:
        return None
    with transaction.atomic():
        deck = VocabularyDeck.objects.filter(owner=user, source_unit=unit).first()
        if deck:
            return deck
        deck = VocabularyDeck.objects.create(
            owner=user,
            title=unit.title[:180],
            description=(unit.description or 'Assigned by your teacher.')[:500],
            source_unit=unit,
        )
        VocabularyDeckWord.objects.bulk_create([
            VocabularyDeckWord(
                deck=deck, word=item.word, meaning=item.meaning, example=item.example or '',
                part_of_speech=item.part_of_speech or '', image_url=item.image_url or '', order=index,
            )
            for index, item in enumerate(active_words, start=1)
        ])
    return deck


@login_required(login_url='/login/')
@require_POST
def student_join_classroom_request(request):
    code = re.sub(r'\s+', '', (request.POST.get('code') or '')).upper()
    wants_json = request.headers.get('X-Requested-With') == 'XMLHttpRequest'
    def respond(ok, message, status=200):
        if wants_json:
            return JsonResponse({'ok': ok, 'message': message}, status=status)
        (messages.success if ok else messages.error)(request, message)
        return redirect('student_classrooms_root')
    if not classroom_join_codes_enabled():  # V77: memberships come from Hollihop
        return respond(False, 'Classrooms are assigned automatically from your SATMakon groups. Classroom codes are no longer used.', 403)
    if len(code) != 6 or not code.isdigit():
        return respond(False, 'Enter the 6-digit classroom code from your teacher.', 400)
    if is_join_code_rate_limited(request):
        return respond(False, 'Too many classroom-code attempts. Wait a little and try again.', 429)
    join_code = ClassroomJoinCode.objects.filter(
        code=code, is_active=True, classroom__is_active=True, classroom__hollihop_managed=False
    ).select_related('classroom').first()
    if not join_code or not join_code.is_valid():
        register_join_code_attempt(request)
        return respond(False, 'That classroom code is invalid or expired.', 404)
    if role_is_teacher(request.user) or role_is_manager(request.user) or role_is_platform_admin(request.user) or is_support_teacher(request.user):
        return respond(False, 'Staff accounts cannot submit student classroom requests.', 403)
    membership = _v523_request_classroom_membership(request, join_code)
    # _v523_request_classroom_membership writes a Django message for non-AJAX
    # callers; return a concise state to the sheet for AJAX callers.
    if membership.status == 'approved':
        return respond(True, f'You are already enrolled in “{join_code.classroom.name}”.')
    if membership.status == 'pending':
        return respond(True, f'Request sent to “{join_code.classroom.name}”. Your teacher must approve it.')
    return respond(False, 'The classroom request could not be created.', 400)


@login_required(login_url='/login/')
def student_homework(request):
    context = student_workspace_context(request.user, active='homework')
    base_assignments = _v524_homework_for_student(request.user).select_related(
        'classroom', 'test', 'vocabulary_unit'
    ).order_by('-created_at')

    classroom_ids = base_assignments.values_list('classroom_id', flat=True).distinct()
    classrooms = Classroom.objects.filter(
        pk__in=classroom_ids,
        memberships__user=request.user,
        memberships__role='student',
        memberships__status='approved',
    ).distinct().order_by('name')

    assignments, filter_state = _homework_filters(request, base_assignments, teacher=False)
    submitted_ids = ClassroomHomeworkSubmission.objects.filter(
        student=request.user,
        status=ClassroomHomeworkSubmission.STATUS_SUBMITTED,
    ).values_list('assignment_id', flat=True)

    todo_assignments = assignments.exclude(pk__in=submitted_ids)
    completed_assignments = assignments.filter(pk__in=submitted_ids)

    try:
        per_page = int(request.GET.get('per_page') or 12)
    except (TypeError, ValueError):
        per_page = 12
    if per_page not in (12, 24, 48, 60, 96):
        per_page = 12

    todo_page = Paginator(todo_assignments, per_page).get_page(request.GET.get('todo_page') or 1)
    completed_page = Paginator(completed_assignments, per_page).get_page(request.GET.get('completed_page') or 1)

    todo_rows = _decorate_homework_submission_state(list(todo_page.object_list), request.user)
    completed_rows = _decorate_homework_submission_state(list(completed_page.object_list), request.user)
    now_value = timezone.now()
    for assignment in [*todo_rows, *completed_rows]:
        assignment.student_deadline_closed = bool(assignment.due_at and assignment.due_at < now_value)
        assignment.student_due_ms = _homework_countdown_payload(assignment)

    homework_view = (request.GET.get('view') or 'todo').strip().lower()
    if homework_view not in {'todo', 'completed'}:
        homework_view = 'todo'

    # Compatibility aliases for older tests/integrations; V55.4 renders both
    # status panels in the initial HTML so switching tabs never reloads.
    selected_page = completed_page if homework_view == 'completed' else todo_page
    selected_rows = completed_rows if homework_view == 'completed' else todo_rows

    context.update({
        'homework_assignments': selected_rows,
        'homework_page': selected_page,
        'homework_todo_assignments': todo_rows,
        'homework_completed_assignments': completed_rows,
        'homework_todo_page': todo_page,
        'homework_completed_page': completed_page,
        'homework_view': homework_view,
        'homework_todo_count': todo_page.paginator.count,
        'homework_completed_count': completed_page.paginator.count,
        'homework_open_count': assignments.filter(is_active=True).count(),
        'homework_types': ClassroomHomeworkAssignment.TYPE_CHOICES,
        'homework_classrooms': classrooms,
        'per_page': per_page,
        **filter_state,
    })
    return render(request, 'sat/student_homework.html', context)


@login_required(login_url='/login/')
def student_homework_launch(request, assignment_id):
    assignment = get_object_or_404(
        _v524_homework_for_student(request.user), pk=assignment_id
    )
    if assignment.assignment_type == ClassroomHomeworkAssignment.TYPE_TEST and assignment.test_id:
        submission = _homework_submission_for_student(assignment, request.user, create=True)
        if submission.status == ClassroomHomeworkSubmission.STATUS_SUBMITTED and submission.test_review_id:
            return redirect(_results_url_for_test(assignment.test, review_key=submission.test_review.key))
        if submission.status == ClassroomHomeworkSubmission.STATUS_COMPLETED and submission.test_review_id:
            return redirect(_results_url_for_test(assignment.test, review_key=submission.test_review.key))
        if not _homework_assignment_is_open(assignment):
            messages.error(request, 'This homework deadline has passed. You can still open the test from Tests for practice.')
            return redirect('student_homework_root')

        membership = ClassroomMembership.objects.filter(
            classroom=assignment.classroom, user=request.user, role='student', status='approved'
        ).first()
        if not membership:
            raise Http404

        StudentSectionAccess.objects.update_or_create(
            membership=membership,
            section='practice_tests',
            defaults={'has_access': True},
        )
        StudentPracticeTestAccess.objects.update_or_create(
            membership=membership, test=assignment.test, defaults={'has_access': True}
        )

        submission.mark_in_progress(source=ClassroomHomeworkSubmission.SOURCE_HOMEWORK)
        query = urlencode({
            'homework': assignment.pk,
            'configured': '1',
            'test_mode': assignment.required_test_mode,
            'integrity_mode': assignment.required_integrity_mode,
            'integrity_max_violations': 3,
            'integrity_fullscreen_required': '0' if assignment.required_integrity_mode == ClassroomHomeworkAssignment.INTEGRITY_OFF else '1',
        })
        return redirect(reverse('practice_test_start_root', kwargs={'pk': assignment.test.name}) + '?' + query)

    if assignment.assignment_type == ClassroomHomeworkAssignment.TYPE_VOCAB and assignment.vocabulary_unit_id:
        if not _homework_assignment_is_open(assignment):
            messages.error(request, 'This homework deadline has passed.')
            return redirect('student_homework_root')
        deck = _v524_ensure_unit_deck(request.user, assignment.vocabulary_unit)
        if not deck:
            messages.error(request, 'This vocabulary unit has no active words yet.')
            return redirect('student_homework_root')
        submission = _homework_submission_for_student(assignment, request.user, create=True)
        submission.mark_in_progress(source=ClassroomHomeworkSubmission.SOURCE_HOMEWORK)
        query = urlencode({'limit': assignment.question_count, 'homework': assignment.id})
        if assignment.vocabulary_mode == ClassroomHomeworkAssignment.VOCAB_MEMORY:
            return redirect(reverse('vocabulary_deck_study_root', args=[deck.id]) + '?' + query)
        return redirect(reverse('vocabulary_deck_arena_root', args=[deck.id, assignment.vocabulary_mode]) + '?' + query)

    if assignment.assignment_type == ClassroomHomeworkAssignment.TYPE_VOCAB_QUIZ and assignment.vocabulary_unit_id:
        if not _homework_assignment_is_open(assignment):
            messages.error(request, 'This homework deadline has passed.')
            return redirect('student_homework_root')
        unit = VocabularyUnit.objects.filter(pk=assignment.vocabulary_unit_id, is_active=True).prefetch_related('words').first()
        if not unit:
            messages.error(request, 'This vocabulary quiz no longer has an active unit.')
            return redirect('student_homework_root')
        available = [word for word in unit.words.all() if word.is_active]
        if len(available) < 4:
            messages.error(request, 'The assigned vocabulary quiz needs at least 4 active words.')
            return redirect('student_homework_root')
        count = min(max(1, assignment.question_count), len(available))
        questions, _ = _generate_vocabulary_quiz_questions([unit], count, assignment.vocabulary_quiz_mode)
        if not questions:
            messages.error(request, 'Could not build this assigned vocabulary quiz.')
            return redirect('student_homework_root')
        request.session['vocab_quiz_questions'] = questions
        request.session['vocab_quiz_units'] = [unit.title]
        request.session['vocab_quiz_mode'] = assignment.vocabulary_quiz_mode
        request.session['vocab_quiz_started_at'] = timezone.now().isoformat()
        # Vocabulary homework still writes to the student's standalone history.
        # The assignment keeps the classroom relationship; the review record does not.
        request.session.pop('vocab_quiz_classroom_id', None)
        request.session['vocab_quiz_homework_id'] = assignment.id
        submission = _homework_submission_for_student(assignment, request.user, create=True)
        submission.mark_in_progress(source=ClassroomHomeworkSubmission.SOURCE_HOMEWORK)
        context = {
            'questions': questions, 'selected_units': [unit], 'requested_count': len(questions),
            'quiz_mode': assignment.vocabulary_quiz_mode, 'classroom': None, 'homework_assignment': assignment,
        }
        context.update(student_workspace_context(request.user, active='homework'))
        return render(request, 'sat/vocabulary_practice_quiz_test.html', context)

    if assignment.assignment_type == ClassroomHomeworkAssignment.TYPE_FILE and assignment.attachment:
        submission = _homework_submission_for_student(assignment, request.user, create=True)
        if _homework_assignment_is_open(assignment):
            submission.mark_in_progress(source=ClassroomHomeworkSubmission.SOURCE_HOMEWORK)
        _decorate_homework_submission_state([assignment], request.user)
        context = student_workspace_context(request.user, active='homework')
        context.update({
            'assignment': assignment,
            'submission': submission,
            'homework_open': _homework_assignment_is_open(assignment),
            'is_image': assignment.attachment_extension in {'jpg', 'jpeg', 'png'},
        })
        return render(request, 'sat/student_homework_file.html', context)

    messages.error(request, 'This homework assignment is not configured correctly.')
    return redirect('student_homework_root')


@login_required(login_url='/login/')
@require_POST
def student_homework_file_done(request, assignment_id):
    """V100: the student says a file homework is done (or takes it back while it is open)."""
    assignment = get_object_or_404(
        _v524_homework_for_student(request.user),
        pk=assignment_id,
        assignment_type=ClassroomHomeworkAssignment.TYPE_FILE,
    )
    if not _homework_assignment_is_open(assignment):
        messages.error(request, 'This homework deadline has passed. Your teacher marks it after checking.')
        return redirect('student_homework_launch_root', assignment_id=assignment.pk)
    submission = _homework_submission_for_student(assignment, request.user, create=True)
    if submission.teacher_verdict:
        messages.info(request, 'Your teacher has already checked this homework.')
        return redirect('student_homework_launch_root', assignment_id=assignment.pk)
    now_value = timezone.now()
    if request.POST.get('action') == 'undo':
        submission.status = ClassroomHomeworkSubmission.STATUS_IN_PROGRESS
        submission.completed_at = None
        submission.submitted_at = None
        messages.info(request, 'Marked as not done yet.')
    else:
        submission.status = ClassroomHomeworkSubmission.STATUS_SUBMITTED
        submission.source = ClassroomHomeworkSubmission.SOURCE_HOMEWORK
        submission.started_at = submission.started_at or now_value
        submission.completed_at = submission.completed_at or now_value
        submission.submitted_at = now_value
        messages.success(request, 'Marked as done. Your teacher will check it.')
    submission.save(update_fields=['status', 'source', 'started_at', 'completed_at', 'submitted_at', 'updated_at'])
    return redirect('student_homework_launch_root', assignment_id=assignment.pk)


@login_required(login_url='/login/')
def teacher_homework_review(request, assignment_id):
    """V100: the teacher marks each student's file homework after checking it in class."""
    assignment = get_object_or_404(
        ClassroomHomeworkAssignment.objects.select_related('classroom'),
        pk=assignment_id,
        assignment_type=ClassroomHomeworkAssignment.TYPE_FILE,
    )
    if not can_manage_classroom(request.user, assignment.classroom):
        return HttpResponseForbidden('You can manage only your own classrooms.')
    memberships = _homework_target_memberships(assignment)
    student_ids = [row.user_id for row in memberships]
    submissions = {
        row.student_id: row
        for row in ClassroomHomeworkSubmission.objects.filter(assignment=assignment, student_id__in=student_ids)
    }
    valid = {value for value, _label in ClassroomHomeworkSubmission.VERDICT_CHOICES}

    if request.method == 'POST':
        now_value = timezone.now()
        changed, notify = 0, []
        for membership in memberships:
            verdict = (request.POST.get(f'verdict_{membership.user_id}') or '').strip()
            note = (request.POST.get(f'note_{membership.user_id}') or '').strip()[:300]
            if verdict and verdict not in valid:
                continue
            submission = submissions.get(membership.user_id)
            if submission is None:
                if not verdict:
                    continue
                submission = ClassroomHomeworkSubmission(assignment=assignment, student_id=membership.user_id)
            if submission.pk and verdict == submission.teacher_verdict and note == submission.teacher_note:
                continue
            submission.teacher_verdict = verdict
            submission.teacher_note = note if verdict else ''
            submission.reviewed_by = request.user if verdict else None
            submission.reviewed_at = now_value if verdict else None
            if verdict in {ClassroomHomeworkSubmission.VERDICT_DONE, ClassroomHomeworkSubmission.VERDICT_PARTIAL}:
                submission.status = ClassroomHomeworkSubmission.STATUS_SUBMITTED
                submission.started_at = submission.started_at or now_value
                submission.completed_at = submission.completed_at or now_value
                submission.submitted_at = submission.submitted_at or now_value
            elif verdict == ClassroomHomeworkSubmission.VERDICT_NOT_DONE:
                submission.status = ClassroomHomeworkSubmission.STATUS_NOT_STARTED
                submission.completed_at = None
                submission.submitted_at = None
            submission.save()
            changed += 1
            if verdict in {ClassroomHomeworkSubmission.VERDICT_PARTIAL, ClassroomHomeworkSubmission.VERDICT_NOT_DONE}:
                notify.append((membership.user_id, verdict))
        for verdict in (ClassroomHomeworkSubmission.VERDICT_PARTIAL, ClassroomHomeworkSubmission.VERDICT_NOT_DONE):
            users = [user_id for user_id, value in notify if value == verdict]
            if users:
                _notify_users(
                    users,
                    notice_type=MakonNotification.TYPE_HOMEWORK,
                    title=f'{assignment.title}: {dict(ClassroomHomeworkSubmission.VERDICT_CHOICES)[verdict].lower()}',
                    message=f'{assignment.classroom.name} · checked by your teacher',
                    url=reverse('student_homework_launch_root', args=[assignment.pk]),
                )
        messages.success(request, f'Saved {changed} change{"" if changed == 1 else "s"}.' if changed else 'Nothing changed.')
        return redirect('teacher_homework_review_root', assignment_id=assignment.pk)

    rows = []
    counts = {'done': 0, 'pending': 0}
    for membership in memberships:
        submission = submissions.get(membership.user_id)
        student_done = bool(submission and submission.status == ClassroomHomeworkSubmission.STATUS_SUBMITTED)
        counts['done' if student_done else 'pending'] += 1
        rows.append({'membership': membership, 'user': membership.user, 'submission': submission, 'student_done': student_done})
    return render(request, 'sat/teacher_homework_review.html', {
        'assignment': assignment,
        'rows': rows,
        'counts': counts,
        'verdict_choices': ClassroomHomeworkSubmission.VERDICT_CHOICES,
    })


@login_required(login_url='/login/')
@require_POST
def student_homework_submit_attempt(request):
    review_key = (request.POST.get('review_key') or '').strip()
    review = TestReview.objects.filter(
        user=request.user,
        key=review_key,
        score__isnull=False,
    ).select_related('test').first()
    if not review:
        messages.error(request, 'The selected test attempt was not found.')
        return redirect('student_homework_root')

    raw_ids = request.POST.getlist('assignment_ids')
    assignment_ids = {int(value) for value in raw_ids if str(value).isdigit()}
    if not assignment_ids:
        messages.error(request, 'Choose at least one homework assignment to submit.')
        return redirect(_results_url_for_test(review.test, review_key=review.key))

    assignments = list(
        _v524_homework_for_student(request.user)
        .filter(
            pk__in=assignment_ids,
            assignment_type=ClassroomHomeworkAssignment.TYPE_TEST,
            test=review.test,
        )
        .select_related('classroom', 'test')
    )

    submitted = []
    rejected = []
    with transaction.atomic():
        for assignment in assignments:
            if not _homework_review_matches_assignment(review, assignment, require_open_now=True):
                rejected.append(assignment.title)
                continue
            submission = _homework_submission_for_student(assignment, request.user, create=True)
            submission.mark_submitted(
                source=ClassroomHomeworkSubmission.SOURCE_PRACTICE_TESTS,
                attempt_id=review.attempt_id,
                test_review=review,
            )
            submitted.append(assignment.title)

    if submitted:
        messages.success(request, f'Submitted to {len(submitted)} homework assignment(s).')
    if rejected:
        messages.warning(request, 'Some assignments could not be submitted because their deadline or requirements no longer match this attempt.')
    return redirect(_results_url_for_test(review.test, review_key=review.key))


@login_required(login_url='/login/')
@require_POST
def student_homework_vocab_quiz_result(request, assignment_id):
    """Finish a teacher-assigned vocabulary quiz without reintroducing classroom vocab gating."""
    assignment = get_object_or_404(_v524_homework_for_student(request.user), pk=assignment_id)
    if assignment.assignment_type != ClassroomHomeworkAssignment.TYPE_VOCAB_QUIZ:
        raise Http404
    if request.session.get('vocab_quiz_homework_id') != assignment.id:
        messages.error(request, 'This homework quiz session expired. Start it again from Homework.')
        return redirect('student_homework_root')
    return _finish_vocabulary_quiz(request, classroom=None)


@login_required(login_url='/login/')
def student_progress(request):
    context = student_workspace_context(request.user, active='progress')
    context.update(_student_global_goal_context(request.user))
    context['weak_topics'] = _v523_weak_topics(request.user, limit=8)
    context['vocabulary_summary'] = get_vocabulary_summary(request.user)
    context['classroom_progress_rows'] = StudentProgress.objects.filter(student=request.user, classroom__is_active=True).select_related('classroom').order_by('classroom__name', 'section')
    context['recent_reviews'] = TestReview.objects.filter(user=request.user, score__isnull=False).select_related('test').order_by('-created_at')[:8]
    from .score_forecast import forecast  # V124
    context['score_forecast'] = forecast(request.user)
    return render(request, 'sat/student_progress.html', context)


@login_required(login_url='/login/')
def student_mentors(request):
    # Mentors are the complete active teaching directory, not only users who
    # happen to be bookable support teachers.  Either authoritative teaching
    # group is enough to appear; profile fields remain optional until the
    # teacher publishes them from their own cabinet.
    teachers = (
            User.objects.filter(
                Q(groups__name__iexact='Teacher') | Q(groups__name__iexact='Support Teacher'),
                is_active=True,
            )
            .select_related('support_teacher_profile')
            .prefetch_related('groups')
            .annotate(
                active_classrooms=Count('owned_classrooms', filter=Q(owned_classrooms__is_active=True), distinct=True),
                mentor_avg_rating=Avg(
                    'support_teacher_profile__reviews__rating',
                    filter=Q(support_teacher_profile__reviews__booking__status='completed'),
                ),
                mentor_reviews_count=Count(
                    'support_teacher_profile__reviews',
                    filter=Q(support_teacher_profile__reviews__booking__status='completed'),
                    distinct=True,
                ),
            )
            .order_by('first_name', 'last_name', 'username')
            .distinct()
        )
    mentor_cards = []
    for teacher in teachers:
        try:
            profile = teacher.support_teacher_profile
        except SupportTeacherProfile.DoesNotExist:
            profile = None
        group_names = {group.name.casefold() for group in teacher.groups.all()}
        mentor_cards.append({
            'user': teacher,
            'profile': profile,
            'main_enabled': 'teacher' in group_names,
            'support_enabled': bool(profile and profile.is_active and 'support teacher' in group_names),
            'average_rating': round(float(teacher.mentor_avg_rating), 1) if teacher.mentor_avg_rating is not None else None,
            'reviews_count': int(teacher.mentor_reviews_count or 0),
        })
    context = student_workspace_context(request.user, active='mentors')
    context['mentor_cards'] = mentor_cards
    context['main_mentor_cards'] = [card for card in mentor_cards if card['main_enabled']]
    context['support_mentor_cards'] = [card for card in mentor_cards if card['support_enabled']]
    context['is_teacher_account'] = request.user.groups.filter(Q(name__iexact='Teacher') | Q(name__iexact='Support Teacher')).exists()
    return render(request, 'sat/student_mentors.html', context)


_V526_CHAT_EMOJI_GROUPS = (
    ('Smileys', ('😀','😃','😄','😁','😆','😅','😂','🤣','🥲','🥹','😊','😇','🙂','🙃','😉','😌','😍','🥰','😘','😋','😛','😜','🤪','🤨','🧐','🤓','😎','🥸','🤩','🥳','😏','😒','😔','😢','😭','😤','😡','🤬','🤯','😳','🥵','🥶','😱','😴','🤤','🤔','🫡','🫠')),
    ('Hands & reactions', ('👋','🤚','🖐️','✋','🫶','👌','🤌','🤏','✌️','🤞','🫰','🤟','🤘','🤙','👈','👉','👆','👇','☝️','👍','👎','✊','👊','🤛','🤜','👏','🙌','👐','🤝','🙏','💪','🫵','❤️','🧡','💛','💚','💙','💜','🖤','🤍','💯','🔥','✨')),
    ('Study & symbols', ('⭐','🌟','⚡','✅','❌','❗','❓','🎯','📚','📖','📝','✏️','📌','📎','🧠','💡','🔬','🧮','📐','📊','📈','🏆','🥇','🎓','🚀','🎉','🎊','⏰','⌛','☕','🎧','💻','📱','🌍','🌙','☀️','🐼','🍀','💬','🔔','🧩','🎨')),
)

@login_required(login_url='/login/')
def student_messages(request):
    memberships = _v523_student_memberships(request.user)
    selected = None
    selected_id = request.GET.get('classroom')
    if selected_id and str(selected_id).isdigit():
        selected = next((m for m in memberships if m.classroom_id == int(selected_id)), None)
    if not selected and memberships:
        # Prefer the classroom with the newest chat message.
        latest_by_classroom = {
            row['classroom_id']: row['latest']
            for row in ChatMessage.objects.filter(classroom_id__in=[m.classroom_id for m in memberships], is_deleted=False)
            .values('classroom_id').annotate(latest=Max('created_at'))
        }
        memberships.sort(key=lambda m: latest_by_classroom.get(m.classroom_id) or (timezone.now() - timedelta(days=36500)), reverse=True)
        selected = memberships[0]
    chat_messages = []
    if selected:
        # Keep the inbox fast even for long-running classrooms.  The initial
        # screen only needs the latest conversation window; polling continues
        # from the newest rendered id.
        recent_messages = list(
            ChatMessage.objects.filter(classroom=selected.classroom, is_deleted=False)
            .select_related('sender', 'sticker')
            .order_by('-id')[:120]
        )
        chat_messages = list(reversed(recent_messages))
    sticker_packs = list(
        UserChatStickerPack.objects.filter(user=request.user)
        .prefetch_related(Prefetch('stickers', queryset=UserChatSticker.objects.order_by('-created_at', '-id')))
    )
    loose_stickers = list(
        UserChatSticker.objects.filter(user=request.user, pack__isnull=True).order_by('-created_at', '-id')
    )
    custom_sticker_count = len(loose_stickers) + sum(len(pack.stickers.all()) for pack in sticker_packs)
    context = student_workspace_context(request.user, active='messages', approved_memberships=memberships)
    context.update({
        'message_memberships': memberships,
        'selected_membership': selected,
        'selected_classroom': selected.classroom if selected else None,
        'chat_messages': chat_messages,
        'last_message_id': chat_messages[-1].id if chat_messages else 0,
        'emoji_groups': _V526_CHAT_EMOJI_GROUPS,
        'sticker_packs': sticker_packs,
        'loose_stickers': loose_stickers,
        'custom_sticker_count': custom_sticker_count,
    })
    return render(request, 'sat/student_messages.html', context)


@login_required(login_url='/login/')
def classroom_chat(request, classroom_id):
    # Students now get an inbox instead of being trapped in a single classroom.
    if should_use_student_workspace(request.user):
        classroom, role, membership, redirect_response = resolve_classroom_and_role(request, classroom_id)
        if redirect_response:
            return redirect_response
        if role != 'student':
            return classroom_access_denied(request, classroom=classroom, message='You do not have access to this classroom chat.')
        return redirect(f"{reverse('student_messages_root')}?classroom={classroom_id}")
    return _legacy_classroom_chat_v523(request, classroom_id)


@login_required(login_url='/login/')
@require_POST
def student_chat_sticker_upload(request):
    if not should_use_student_workspace(request.user):
        return JsonResponse({'ok': False, 'error': 'Student workspace only.'}, status=403)
    if UserChatSticker.objects.filter(user=request.user).count() >= 80:
        return JsonResponse({'ok': False, 'error': 'You can keep up to 80 custom stickers.'}, status=400)
    uploaded = request.FILES.get('sticker')
    if not uploaded:
        return JsonResponse({'ok': False, 'error': 'Choose an image first.'}, status=400)
    if uploaded.size > 2 * 1024 * 1024:
        return JsonResponse({'ok': False, 'error': 'Sticker images must be 2 MB or smaller.'}, status=400)
    content_type = (getattr(uploaded, 'content_type', '') or '').lower()
    if content_type not in {'image/png', 'image/jpeg', 'image/webp', 'image/gif'}:
        return JsonResponse({'ok': False, 'error': 'Use PNG, JPG, WEBP, or GIF for stickers.'}, status=400)
    try:
        dimensions = get_image_dimensions(uploaded)
        uploaded.seek(0)
    except Exception:
        dimensions = None
    if not dimensions or not dimensions[0] or not dimensions[1]:
        return JsonResponse({'ok': False, 'error': 'That file is not a valid image.'}, status=400)
    if dimensions[0] > 2048 or dimensions[1] > 2048:
        return JsonResponse({'ok': False, 'error': 'Sticker dimensions must be 2048×2048 or smaller.'}, status=400)
    title = (request.POST.get('title') or uploaded.name.rsplit('.', 1)[0])[:80].strip()
    from apps.base.upload_safety import rename_verified_image
    if not rename_verified_image(uploaded):  # V73: stored name/extension now follow the real image format
        return JsonResponse({'ok': False, 'error': 'That file is not a valid image.'}, status=400)
    pack = None
    pack_id = (request.POST.get('pack_id') or '').strip()
    if pack_id:
        if not pack_id.isdigit():
            return JsonResponse({'ok': False, 'error': 'Invalid sticker pack.'}, status=400)
        pack = UserChatStickerPack.objects.filter(pk=int(pack_id), user=request.user).first()
        if pack is None:
            return JsonResponse({'ok': False, 'error': 'Sticker pack is not available.'}, status=400)
    sticker = UserChatSticker.objects.create(user=request.user, pack=pack, image=uploaded, title=title)
    return JsonResponse({'ok': True, 'sticker': {
        'id': sticker.id,
        'url': sticker.image.url,
        'title': sticker.title,
        'pack_id': sticker.pack_id,
        'is_gif': str(sticker.image.name).lower().endswith('.gif'),
    }})


@login_required(login_url='/login/')
@require_POST
def student_chat_sticker_pack_create(request):
    if not should_use_student_workspace(request.user):
        return JsonResponse({'ok': False, 'error': 'Student workspace only.'}, status=403)
    if UserChatStickerPack.objects.filter(user=request.user).count() >= 8:
        return JsonResponse({'ok': False, 'error': 'You can keep up to 8 sticker packs.'}, status=400)
    title = re.sub(r'\s+', ' ', (request.POST.get('title') or '').strip())[:80]
    if len(title) < 2:
        return JsonResponse({'ok': False, 'error': 'Pack name must contain at least 2 characters.'}, status=400)
    try:
        pack = UserChatStickerPack.objects.create(user=request.user, title=title)
    except IntegrityError:
        return JsonResponse({'ok': False, 'error': 'You already have a sticker pack with that name.'}, status=400)
    return JsonResponse({'ok': True, 'pack': {'id': pack.id, 'title': pack.title}})


@login_required(login_url='/login/')
@require_POST
def student_chat_sticker_pack_delete(request, pack_id):
    pack = get_object_or_404(UserChatStickerPack, pk=pack_id, user=request.user)
    # Keep the images as reusable loose stickers instead of destroying user data.
    pack.stickers.update(pack=None)
    pack.delete()
    return JsonResponse({'ok': True, 'pack_id': pack_id})


@login_required(login_url='/login/')
@require_POST
def student_chat_sticker_delete(request, sticker_id):
    sticker = get_object_or_404(UserChatSticker, pk=sticker_id, user=request.user)
    # Messages keep working; SET_NULL removes the relation when the reusable
    # library item is deleted. Delete the stored image explicitly.
    if sticker.image:
        sticker.image.delete(save=False)
    sticker.delete()
    return JsonResponse({'ok': True, 'sticker_id': sticker_id})


@login_required(login_url='/login/')
def student_events(request):
    # v5568: persist the five-hour automatic close before discovery/code lookup.
    # The cutoff also applies when Always live is checked.
    GlobalEvent.close_expired()

    if request.method == 'POST':
        code = re.sub(r'\s+', '', (request.POST.get('code') or '')).upper()
        if len(code) != 6 or not code.isalnum():
            messages.error(request, 'Enter a valid 6-character access code.')
            return redirect('events')

        # Classroom codes stay safe: they create an approval request, not test access.
        # V77: only while manual join codes are enabled.
        if code.isdigit() and classroom_join_codes_enabled():
            join_code = ClassroomJoinCode.objects.filter(
                code=code, is_active=True, classroom__is_active=True, classroom__hollihop_managed=False
            ).select_related('classroom').first()
            if join_code and join_code.is_valid():
                _v523_request_classroom_membership(request, join_code)
                return redirect('student_classrooms_root')

        secret_code = SecretCode.objects.filter(code=code).select_related('group', 'test', 'makeup_test').first()
        if secret_code:
            if secret_code.test:
                assignment = next(((test, membership) for test, membership in _v523_test_assignments(request.user) if test.pk == secret_code.test_id), None)
                if assignment:
                    return redirect('practice_test_start_root', pk=secret_code.test.name)
                messages.error(request, 'That test code exists, but the test is not assigned through your classroom.')
                return redirect('events')
            if secret_code.makeup_test:
                return redirect('makeup_test_start_root', pk=secret_code.makeup_test.name)

        # Code-only/private events are allowed even when they are not listed.
        # Availability is centralized in GlobalEvent.is_live_now, including the
        # five-hour grace window after the nominal end time.
        code_event = next(
            (
                event
                for event in GlobalEvent.objects.filter(
                    access_code__iexact=code,
                    status='live',
                )
                .select_related('test')
                .order_by('-updated_at', '-pk')[:20]
                if event.is_live_now
            ),
            None,
        )
        if code_event:
            # v5564: is_public controls discoverability only. A private live event
            # is intentionally reachable through its access code. Persist the
            # verification so the student does not have to enter the same code
            # again on the event detail/start page.
            request.session[f'global_event_{code_event.pk}_secret_ok'] = True
            request.session.modified = True
            return redirect('global_event_detail_root', slug=code_event.slug)

        if APExamEvent is not None:
            event = APExamEvent.objects.filter(access_code__iexact=code, is_public=True).order_by('-updated_at').first()
            if event and event.is_live_now:
                request.session[f'ap_event_{event.pk}_secret_ok'] = True
                request.session.modified = True
                return redirect('apclasses:start_event', slug=event.slug)

        messages.error(request, 'No active classroom, mock, global event, or AP event matches that code.')
        return redirect('events')

    # Student Events hub lists only PUBLIC events that are actually open.
    # Private/code-only events stay out of discovery but still work through the
    # access-code box above. Closed events disappear immediately; scheduled live
    # events stay open for five hours after end_at, then close automatically.
    event_candidates = (
        GlobalEvent.objects.filter(
            event_type=GlobalEvent.TYPE_EVENT,
            status='live',
            is_public=True,
        )
        .select_related('test')
        .order_by('-always_live', 'end_at', 'title')[:60]
    )
    active_events = [event for event in event_candidates if event.is_live_now][:30]

    registration_candidates = (
        GlobalEvent.objects.filter(
            event_type=GlobalEvent.TYPE_EVENT,
            registration_enabled=True,
            is_public=True,
            status__in=['scheduled', 'live'],
        ).select_related('test').order_by('start_at', 'title')[:30]
    )
    registration_events = []
    from .event_registration import event_confirmed_count, event_pending_hold_count, registration_for_request, registration_window, seats_left
    for event in registration_candidates:
        state = registration_window(event)
        event.student_registration_window = state
        event.student_confirmed_count = event_confirmed_count(event)
        event.student_pending_hold_count = event_pending_hold_count(event)
        event.student_seats_left = seats_left(event)
        event.student_registration = registration_for_request(request, event)
        if state.state in {'open', 'upcoming', 'full'} or event.student_registration:
            registration_events.append(event)

    # V5583: a registration-enabled mock event must appear only once on the
    # student Events page. It belongs to the verified-registration block, not
    # to the generic Live now list as a duplicate card.
    registration_event_ids = {event.pk for event in registration_events}
    active_events = [event for event in active_events if event.pk not in registration_event_ids]
    live_registration_count = sum(1 for event in registration_events if event.is_live_now)

    context = student_workspace_context(request.user, active='events')
    context['public_events'] = active_events
    context['registration_events'] = registration_events
    context['active_event_count'] = len(active_events) + live_registration_count
    return render(request, 'sat/student_events.html', context)


@login_required(login_url='/login/')
def student_placement_tests(request):
    GlobalEvent.close_expired()
    context = student_workspace_context(request.user, active='placement')

    # v5567 final rule: Placement Tests is driven by GlobalEvent.event_type,
    # not by standalone Test.test_type rows. A source Test can remain a normal
    # Practice Test while a specific GlobalEvent publishes it as Placement.
    #
    # Only public, currently-open Placement GlobalEvents are discoverable here.
    # Private placement sessions can still be opened through the Events access
    # code flow.
    placement_candidates = (
        GlobalEvent.objects.filter(
            event_type=GlobalEvent.TYPE_PLACEMENT,
            status='live',
            is_public=True,
        )
        .select_related('test')
        .order_by('-always_live', 'end_at', 'title')[:60]
    )
    placement_events = [event for event in placement_candidates if event.is_live_now][:30]

    rows = []
    for event in placement_events:
        description = event.description.strip() if event.description else ''
        if not description:
            description = 'This placement session is live and ready to start.'
        rows.append({
            'kind': 'event',
            'test': event.test,
            'event': event,
            'display_name': event.title,
            'available': True,
            'state': 'locked' if event.access_code else 'live',
            'state_label': 'Code required' if event.access_code else 'Live',
            'cta': 'Open placement',
            'url': reverse('global_event_detail_root', kwargs={'slug': event.slug}),
            'description': description,
            'latest_score': None,
        })

    context['placement_tests'] = rows
    context['placement_total'] = len(rows)
    context['placement_available'] = len(rows)
    return render(request, 'sat/student_placement_tests.html', context)


@login_required(login_url='/login/')
def workspace_search(request):
    query = (request.GET.get('q') or '').strip()
    if len(query) < 2:
        return JsonResponse({'ok': True, 'groups': []})
    needle = query[:80]
    groups = []
    static_pages = [
        ('Home', reverse('student_dashboard_root'), 'bi-house-door'),
        ('Mistakes', reverse('student_mistakes_root'), 'bi-arrow-repeat'),
        ('Practice', reverse('student_practice_root'), 'bi-lightning-charge'),
        ('Homework', reverse('student_homework_root'), 'bi-list-check'),
        ('Calendar', reverse('student_calendar_root'), 'bi-calendar3'),
        ('Exams', reverse('student_exams_root'), 'bi-journal-check'),
        ('Tests', reverse('practice_tests_root'), 'bi-clipboard2-check'),
        ('Classrooms', reverse('student_classrooms_root'), 'bi-people'),
        ('Vocabulary', reverse('vocabulary_root'), 'bi-journal-bookmark'),
        ('AP Classes', reverse('apclasses:event_list'), 'bi-layers'),
        ('Progress', reverse('student_progress_root'), 'bi-graph-up-arrow'),
        ('Question Bank', reverse('student_question_bank_root'), 'bi-card-checklist'),
        ('Messages', reverse('student_messages_root'), 'bi-chat-left-text'),
        ('Mentors', reverse('mentors'), 'bi-person-badge'),
        ('Ranking', reverse('rating_home'), 'bi-trophy'),
        ('Events', reverse('events'), 'bi-calendar-event'),
        ('Placement Tests', reverse('placement_tests'), 'bi-ui-checks-grid'),
        ('Admissions', reverse('admissions_root'), 'bi-mortarboard'),
        ('Universities', reverse('universities_root'), 'bi-bank'),
        ('Profile', reverse('edit_profile'), 'bi-person-circle'),
        ('Settings', reverse('settings_page'), 'bi-gear'),
    ]
    page_rows = [
        {'title': title, 'subtitle': 'Page', 'url': url, 'icon': icon, 'type': 'PAGE'}
        for title, url, icon in static_pages if needle.casefold() in title.casefold()
    ][:6]
    if page_rows:
        groups.append({'label': 'Pages', 'items': page_rows})

    memberships = _v523_student_memberships(request.user, with_access=True)
    assignments = _v523_test_assignments(request.user, memberships=memberships)

    classroom_rows = []
    for membership in memberships:
        if needle.casefold() in membership.classroom.name.casefold():
            classroom_rows.append({'title': membership.classroom.name, 'subtitle': 'Classroom', 'url': reverse('student_classroom_home_root', kwargs={'classroom_id': membership.classroom_id}), 'icon': 'bi-people', 'type': 'CLASSROOM'})
    if classroom_rows:
        groups.append({'label': 'Classrooms', 'items': classroom_rows[:6]})

    test_rows = []
    for test, membership in assignments:
        if needle.casefold() in str(test.name).casefold():
            test_rows.append({'title': str(test.name), 'subtitle': membership.classroom.name if membership else 'Practice test', 'url': reverse('practice_test_start_root', kwargs={'pk': test.name}), 'icon': 'bi-clipboard2-check', 'type': 'TEST'})
    if test_rows:
        groups.append({'label': 'Assessments', 'items': test_rows[:8]})

    # Search the actual assigned question bank, but keep the response compact.
    test_ids = [test.pk for test, _membership in assignments]
    question_rows = []
    if test_ids:
        bank_url = reverse('student_question_bank_root') + '?' + urlencode({'q': needle})
        for section, model in (('R&W', English_Question), ('Math', Math_Question)):
            matches = (
                model.objects.filter(test_id__in=test_ids)
                .filter(Q(question__icontains=needle) | Q(passage__icontains=needle) | Q(type__name__icontains=needle) | Q(domain__name__icontains=needle))
                .select_related('test', 'type')
                .order_by('test_id', 'module', 'number')[:4]
            )
            for question in matches:
                raw = strip_tags(question.question or question.passage or '').replace('\n', ' ').strip()
                snippet = (raw[:92] + '…') if len(raw) > 92 else raw
                question_rows.append({
                    'title': f'{section} · {question.test.name} · #{question.number or "—"}',
                    'subtitle': snippet or (question.type.name if question.type else 'Assigned question'),
                    'url': bank_url,
                    'icon': 'bi-card-checklist',
                    'type': 'QUESTION',
                })
        if question_rows:
            groups.append({'label': 'Questions', 'items': question_rows[:8]})

    deck_rows = []
    for deck in VocabularyDeck.objects.filter(owner=request.user, title__icontains=needle).order_by('title')[:5]:
        deck_rows.append({
            'title': deck.title,
            'subtitle': 'Vocabulary deck',
            'url': reverse('vocabulary_deck_detail_root', kwargs={'deck_id': deck.id}),
            'icon': 'bi-journal-bookmark',
            'type': 'DECK',
        })
    if deck_rows:
        groups.append({'label': 'Vocabulary', 'items': deck_rows})

    mentor_rows = []
    mentor_matches = (
        User.objects.filter(
            Q(groups__name__iexact='Teacher') | Q(groups__name__iexact='Support Teacher'),
            is_active=True,
        )
        .filter(Q(first_name__icontains=needle) | Q(last_name__icontains=needle) | Q(username__icontains=needle))
        .distinct()[:5]
    )
    for teacher in mentor_matches:
        mentor_rows.append({'title': teacher.get_full_name() or teacher.username, 'subtitle': 'Mentor', 'url': reverse('mentors'), 'icon': 'bi-person-badge', 'type': 'MENTOR'})
    if mentor_rows:
        groups.append({'label': 'Mentors', 'items': mentor_rows})

    return JsonResponse({'ok': True, 'groups': groups})


@login_required(login_url='/login/')
@ensure_csrf_cookie
def classroom_entry(request):
    if is_teacher(request.user):
        return redirect('teacher_dashboard_root')
    if is_manager(request.user):
        return redirect('manager_dashboard_root')
    if role_is_platform_admin(request.user):
        return redirect('admin_dashboard')
    if can_run_exams(request.user):  # V133: the Exam Coordinator works in the exam office
        return redirect('manager_exams_root')
    if is_support_teacher(request.user) or _ensure_support_profile_for_role(request.user):
        return redirect('support_teacher_dashboard_root')

    approved = _v523_student_memberships(request.user)
    primary = approved[0] if approved else None
    submitted_homework_ids = ClassroomHomeworkSubmission.objects.filter(
        student=request.user,
        status=ClassroomHomeworkSubmission.STATUS_SUBMITTED,
    ).values_list('assignment_id', flat=True)
    homework_rows = list(_v524_homework_for_student(request.user).exclude(pk__in=submitted_homework_ids)[:5])
    due_items = []
    for assignment in homework_rows:
        due_items.append({
            'kind': assignment.get_assignment_type_display(),
            'title': assignment.title,
            # V127: Django's formatter, so the month name follows the interface language.
            'meta': (dateformat.format(assignment.due_at, 'M d · H:i') if assignment.due_at else assignment.classroom.name),
            'url': reverse('student_homework_launch_root', args=[assignment.id]),
            'icon': 'bi-clipboard-check' if assignment.assignment_type == ClassroomHomeworkAssignment.TYPE_TEST else 'bi-journal-bookmark',
            'due_at': assignment.due_at,
        })
    context = {
        'approved_memberships': approved,
        'dashboard_primary_membership': primary,
        'student_workspace_active': 'home',
        'dashboard_due_items': due_items,
        'dashboard_weak_topics': _v523_weak_topics(request.user, limit=3),
        'dashboard_roadmap': _v523_roadmap_snapshot(request.user, primary),
        'dashboard_vocabulary': get_vocabulary_summary(request.user),
        'dashboard_continue': due_items[0] if due_items else ({
            'kind': 'Classroom', 'title': primary.classroom.name, 'meta': gettext('Open your classroom'),
            'url': reverse('student_classroom_home_root', kwargs={'classroom_id': primary.classroom_id}), 'icon': 'bi-play-circle'
        } if primary else {
            'kind': 'Start here', 'title': gettext('Join a classroom'), 'meta': gettext('Tests unlock after classroom approval'),
            'url': reverse('events'), 'icon': 'bi-calendar-event'
        }),
    }
    context.update(_student_global_goal_context(request.user))
    context.update(gamification_context(request.user))
    context.update(_student_goal_form_context(request.user, next_url=request.get_full_path()))
    # Only auto-launch once per login session; unfinished goals remain
    # accessible from the Goal button and can be resumed on next login.
    first_goal_setup = not context['goal'].is_configured
    auto_goal = first_goal_setup and not request.session.get('mb_goal_prompted')
    # The wizard's own first step asks for a missing name, so it replaces the
    # global name gate here (otherwise the name was asked twice) and must open.
    name_missing = not (request.user.first_name and request.user.last_name)
    context['open_goal_modal'] = request.GET.get('goal') == '1' or auto_goal or name_missing
    context['goal_modal_handles_name'] = True
    context['first_goal_setup'] = first_goal_setup
    if auto_goal:
        request.session['mb_goal_prompted'] = True
    # V50.5 Mako: derived from the context above, no extra queries.
    from apps.gamification.mako import mako_state
    context['mako'] = mako_state(
        gamification=context.get('gamification'),
        due_items=due_items,
        weak_topics=context['dashboard_weak_topics'],
        vocabulary=context['dashboard_vocabulary'],
        goal=context.get('goal'),
        has_classroom=bool(primary),
    )
    from .score_forecast import forecast  # V124
    context['score_forecast'] = forecast(request.user)
    return render(request, 'sat/classroom_join.html', context)


def _v523_request_classroom_membership(request, join_code):
    classroom = join_code.classroom
    with transaction.atomic():
        membership = ClassroomMembership.objects.select_for_update().filter(
            classroom=classroom, user=request.user
        ).first()
        if membership is None:
            membership = ClassroomMembership.objects.create(
                classroom=classroom, user=request.user, role='student', status='pending'
            )
            messages.success(request, f'Join request sent to classroom "{classroom.name}".')
            return membership
        if membership.role != 'student':
            messages.error(request, 'This account already has a staff role in that classroom.')
            return membership
        if membership.status == 'approved':
            messages.info(request, f'You are already enrolled in "{classroom.name}".')
            return membership
        if membership.status == 'pending':
            messages.info(request, f'Your request for "{classroom.name}" is already pending.')
            return membership
        if membership.hollihop_managed:
            messages.error(request, 'This membership is managed by Hollihop and cannot be requested manually.')
            return membership
        membership.status = 'pending'
        membership.requested_at = timezone.now()
        membership.approved_at = None
        membership.left_at = None
        membership.removed_at = None
        membership.save(update_fields=['status', 'requested_at', 'approved_at', 'left_at', 'removed_at'])
        messages.success(request, f'Join request sent again to "{classroom.name}".')
        return membership


@login_required(login_url='/login/')
def enter_secret_code(request):
    if request.method == 'POST':
        raw = (request.POST.get('code') or '').strip()
        if not raw:
            raw = ''.join((request.POST.get(f'code_{i}') or '').strip() for i in range(1, 7))
        code = re.sub(r'\s+', '', raw).upper()
        if len(code) != 6 or not code.isalnum():
            messages.error(request, 'Enter a valid 6-character code.')
        else:
            # Classroom codes are intentionally checked first because Tests are
            # classroom-gated in the V50 student workspace. Track a failed
            # numeric attempt once; do not double-count expired join codes.
            join_attempt_recorded = False
            if code.isdigit() and classroom_join_codes_enabled():  # V77
                if is_join_code_rate_limited(request):
                    messages.error(request, 'Too many classroom-code attempts. Please wait and try again later.')
                    return redirect('enter_secret_code')
                join_code = ClassroomJoinCode.objects.filter(
                    code=code, is_active=True, classroom__is_active=True, classroom__hollihop_managed=False
                ).select_related('classroom').first()
                if join_code and join_code.is_valid():
                    if role_is_teacher(request.user) or role_is_manager(request.user) or role_is_platform_admin(request.user) or is_support_teacher(request.user):
                        messages.error(request, 'Staff accounts cannot submit student classroom requests.')
                    else:
                        _v523_request_classroom_membership(request, join_code)
                        return redirect('student_classrooms_root')
                elif join_code is not None:
                    register_join_code_attempt(request)
                    join_attempt_recorded = True

            secret_code = SecretCode.objects.filter(code=code).select_related('group', 'test', 'makeup_test').first()
            if secret_code:
                if secret_code.test:
                    # Tests remain classroom-gated; a legacy group code must not
                    # silently grant a group before the classroom assignment is
                    # verified. That would recreate a side-door around V50.2.3.
                    assignment = next(((test, membership) for test, membership in _v523_test_assignments(request.user) if test.pk == secret_code.test_id), None)
                    if assignment:
                        if secret_code.group_id and not request.user.groups.filter(pk=secret_code.group_id).exists():
                            request.user.groups.add(secret_code.group)
                        return redirect('practice_test_start_root', pk=secret_code.test.name)
                    messages.error(request, 'This test code is valid, but the test is not assigned through one of your classrooms.')
                    return redirect('enter_secret_code')
                if secret_code.group_id and not request.user.groups.filter(pk=secret_code.group_id).exists():
                    request.user.groups.add(secret_code.group)
                if secret_code.makeup_test:
                    return redirect('makeup_test_start_root', pk=secret_code.makeup_test.name)
                messages.success(request, 'Code accepted.')
                return redirect('student_dashboard_root')
            now = timezone.now()
            GlobalEvent.close_expired(now)
            global_event = next(
                (
                    event
                    for event in GlobalEvent.objects.filter(access_code__iexact=code, status='live')
                    .select_related('test')
                    .order_by('-updated_at', '-pk')[:20]
                    if event.is_live_now
                ),
                None,
            )
            if global_event:
                request.session[f'global_event_{global_event.pk}_secret_ok'] = True
                request.session.modified = True
                return redirect('global_event_detail_root', slug=global_event.slug)

            if APExamEvent is not None:
                event = APExamEvent.objects.filter(access_code__iexact=code, is_public=True).order_by('-updated_at').first()
                if event and event.is_live_now:
                    request.session[f'ap_event_{event.pk}_secret_ok'] = True
                    request.session.modified = True
                    return redirect('apclasses:start_event', slug=event.slug)
            if code.isdigit() and not join_attempt_recorded:
                register_join_code_attempt(request)
            messages.error(request, 'Invalid or inactive classroom, test, or AP code.')
    context = student_workspace_context(request.user, active='enter_code')
    return render(request, 'sat/enter_code.html', context)


# ---------------------------------------------------------------------------
# V55 Stage 1 — legacy classroom SAT URLs
# ---------------------------------------------------------------------------
# Keep old URLs alive for bookmarks/notifications for one transition release,
# but never render or execute a classroom-scoped SAT attempt from them.
@login_required(login_url='/login/')
def classroom_practice_tests(request, classroom_id):
    """Compatibility route for old classroom Test-library URLs.

    Students are always redirected to the canonical unified ``/tests/`` library.
    Teacher/admin access remains available as an operational classroom summary so
    existing staff management workflows are not broken by the student URL cleanup.
    """
    classroom, role, membership, redirect_response = resolve_classroom_and_role(request, classroom_id)
    if redirect_response:
        return redirect_response
    if role == 'student':
        return redirect('practice_tests_root')
    if role in {'teacher', 'admin'}:
        return _classroom_practice_tests_management_view(request, classroom_id)
    return classroom_access_denied(
        request,
        classroom=classroom,
        message='You do not have access to this classroom.',
    )


def _v550_preserve_query_redirect(request, route_name, **kwargs):
    target = reverse(route_name, kwargs=kwargs)
    if request.GET:
        target = f"{target}?{request.GET.urlencode()}"
    return redirect(target)


@login_required(login_url='/login/')
def classroom_start_practise(request, classroom_id, pk):
    classroom, role, membership, redirect_response = resolve_classroom_and_role(request, classroom_id)
    if redirect_response:
        return redirect_response
    test_obj = get_object_or_404(Test, name=pk)
    if not _test_attempts_open(test_obj, request.user):
        return redirect('practice_tests_root')
    if role == 'student':
        allowed = user_has_test_access(request.user, test_obj) or _lesson_test_session_authorized(request, classroom, test_obj)
        if not allowed:
            return HttpResponseForbidden('This test is not available in your unified Tests library.')
    elif role not in {'teacher', 'admin'}:
        return HttpResponseForbidden('Access denied.')
    return _v550_preserve_query_redirect(request, 'practice_test_start_root', pk=test_obj.name)


@login_required(login_url='/login/')
def classroom_module_test(request, classroom_id, pk):
    classroom, role, membership, redirect_response = resolve_classroom_and_role(request, classroom_id)
    if redirect_response:
        return redirect_response
    test_obj = get_object_or_404(Test, name=pk)
    if not _test_attempts_open(test_obj, request.user):
        return redirect('practice_tests_root')
    if role == 'student':
        allowed = user_has_test_access(request.user, test_obj) or _lesson_test_session_authorized(request, classroom, test_obj)
        if not allowed:
            return HttpResponseForbidden('This test is not available in your unified Tests library.')
    elif role not in {'teacher', 'admin'}:
        return HttpResponseForbidden('Access denied.')
    return _v550_preserve_query_redirect(request, 'practice_test_module_root', pk=test_obj.name)
