"""V123: words from vocabulary units come back on the same rhythm as mistakes (1 → 3 → 7 days)."""
from datetime import timedelta
from unittest import mock

from django.contrib.auth.models import User
from django.db import transaction
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.sat.models import VocabularyUnit, VocabularyWord, VocabularyWordProgress
from apps.sat.vocabulary_progress import due_words, record_word_review


class WordReviewTests(TestCase):
    def setUp(self):
        self.kid = User.objects.create_user("v123_vocab", password="x")
        self.unit = VocabularyUnit.objects.create(title="Unit 1")
        self.word = VocabularyWord.objects.create(unit=self.unit, word="ubiquitous", meaning="found everywhere")
        self.t0 = timezone.now()

    def review(self, days, outcome):
        with mock.patch("django.utils.timezone.now", return_value=self.t0 + timedelta(days=days)), transaction.atomic():
            return record_word_review(user=self.kid, word=self.word, outcome=outcome)

    def days_until_due(self, progress):
        return round((progress.due_at - self.t0).total_seconds() / 86400) if progress.due_at else None

    def test_rhythm(self):
        self.assertEqual(self.days_until_due(self.review(0, "again")), 1)      # missed: tomorrow
        self.assertEqual(self.days_until_due(self.review(1, "known")), 4)      # first right: +3 days
        mastered = self.review(4, "known")                                     # second right: mastered, last check
        self.assertEqual((mastered.status, self.days_until_due(mastered)), ("mastered", 11))
        self.assertIsNone(self.review(11, "known").due_at)                     # last check passed
        again = self.review(20, "again")                                       # forgotten later: back tomorrow
        self.assertEqual((again.status, self.days_until_due(again)), ("learning", 21))

    def test_due_list_and_pages(self):
        self.review(0, "again")
        VocabularyWordProgress.objects.update(due_at=timezone.now() - timedelta(minutes=1))
        self.assertEqual([p.word_id for p in due_words(self.kid)], [self.word.pk])
        self.client.force_login(self.kid)
        home = self.client.get(reverse("vocabulary_root"))
        self.assertContains(home, "word from units to review today")
        cards = self.client.get(reverse("vocabulary_section_root", args=["flashcards"]), {"review": "1"})
        self.assertTrue(cards.context["review_mode"])
        self.assertEqual([row["word"].pk for row in cards.context["flashcard_words"]], [self.word.pk])
        self.assertContains(cards, "Review for today")
