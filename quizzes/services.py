import random
import uuid
from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal
from collections import defaultdict

from django.db.models import Avg, Count, DurationField, ExpressionWrapper, F, Max, Min, Q
from django.db import transaction
from django.utils import timezone
from rest_framework import status
from rest_framework.exceptions import APIException, ValidationError

from .models import Attempt, AttemptAnswer, Question

GRACE = timedelta(seconds=5)   # leeway for network delay after the timer ends


class QuizUnavailable(APIException):
    status_code = status.HTTP_409_CONFLICT
    default_detail = "This quiz has no questions yet."


class AttemptFinished(APIException):
    status_code = status.HTTP_409_CONFLICT
    default_detail = "This attempt is already finished."


class TimeExpired(APIException):
    status_code = status.HTTP_400_BAD_REQUEST
    default_detail = "Time is up. This attempt was not scored."


def _expired(attempt):
    return attempt.expires_at is not None and timezone.now() > attempt.expires_at + GRACE


def start_attempt(user, quiz):
    for old in Attempt.objects.filter(user=user, quiz=quiz, status=Attempt.Status.IN_PROGRESS):
        if _expired(old):
            old.status = Attempt.Status.EXPIRED
            old.submitted_at = timezone.now()
            old.save()

    open_attempt = Attempt.objects.filter(
        user=user, quiz=quiz, status=Attempt.Status.IN_PROGRESS
    ).first()
    if open_attempt:
        return open_attempt, False

    rows = list(quiz.questions.values_list("id", "marks"))
    if not rows:
        raise QuizUnavailable()
    if quiz.random_question_count:                       # random question generation
        rows = random.sample(rows, min(quiz.random_question_count, len(rows)))

    now = timezone.now()
    attempt = Attempt.objects.create(
        user=user,
        quiz=quiz,
        started_at=now,
        expires_at=now + timedelta(minutes=quiz.duration_minutes) if quiz.duration_minutes else None,
        question_ids=[qid for qid, _ in rows],
        max_score=sum(marks for _, marks in rows),
    )
    return attempt, True


def submit_attempt(attempt, answers):
    if attempt.status != Attempt.Status.IN_PROGRESS:
        raise AttemptFinished()
    if _expired(attempt):                                # timer check
        attempt.status = Attempt.Status.EXPIRED
        attempt.submitted_at = timezone.now()
        attempt.save()
        raise TimeExpired()
    grade(attempt, answers)
    return attempt


@transaction.atomic
def grade(attempt, answers):
    allowed = set(attempt.question_ids)
    questions = {
        q.id: q for q in Question.objects.filter(id__in=allowed).prefetch_related("options")
    }

    # ---- 1. validate every answer before touching the database
    errors, chosen, seen = [], {}, set()
    for i, ans in enumerate(answers):
        qid, oid = ans["question"], ans.get("option")
        if qid not in allowed:
            errors.append(f"answers[{i}]: question {qid} is not part of this attempt.")
            continue
        if qid in seen:
            errors.append(f"answers[{i}]: question {qid} was answered more than once.")
            continue
        seen.add(qid)
        if oid is None:                                  # skipped on purpose
            continue
        option = next((o for o in questions[qid].options.all() if o.id == oid), None)
        if option is None:
            errors.append(f"answers[{i}]: option {oid} does not belong to question {qid}.")
            continue
        chosen[qid] = option
    if errors:
        raise ValidationError({"answers": errors})

    # ---- 2. score
    negative = attempt.quiz.negative_marking
    total = Decimal("0")
    rows = []
    for qid in attempt.question_ids:
        question = questions[qid]
        option = chosen.get(qid)
        if option is None:                               # skipped: 0 marks, no penalty
            rows.append(AttemptAnswer(attempt=attempt, question=question))
            continue
        marks = Decimal(question.marks)
        awarded = marks if option.is_correct else -(marks * negative)
        total += awarded
        rows.append(AttemptAnswer(
            attempt=attempt, question=question, selected_option=option,
            is_correct=option.is_correct, marks_awarded=awarded,
        ))
    AttemptAnswer.objects.bulk_create(rows)

    score = max(total, Decimal("0"))                     # never below zero
    max_score = Decimal(attempt.max_score)
    percentage = (score / max_score * 100).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    attempt.score = score
    attempt.percentage = percentage
    attempt.passed = percentage >= attempt.quiz.pass_percentage
    attempt.certificate_eligible = percentage >= attempt.quiz.certificate_percentage
    if attempt.certificate_eligible:
        attempt.certificate_id = uuid.uuid4()
    attempt.status = Attempt.Status.SUBMITTED
    attempt.submitted_at = timezone.now()
    attempt.save()

def _round(value):
 return None if value is None else round(float(value), 2)


# -- leaderboards --

def quiz_leaderboard(quiz, limit=10):
    """Each user's BEST submitted attempt, ranked by % then score then fastest time."""
    duration = ExpressionWrapper(F("submitted_at") - F("started_at"), output_field=DurationField())
    attempts = (
        Attempt.objects.filter(quiz=quiz, status=Attempt.Status.SUBMITTED)
        .select_related("user")
        .annotate(duration=duration)
        .order_by("-percentage", "-score", "duration", "id")
    )
    seen, entries = set(), []
    for a in attempts:
        if a.user_id in seen:              # we already listed this user's best attempt
            continue
        seen.add(a.user_id)
        entries.append({
            "rank": len(entries) + 1,
            "username": a.user.username,
            "score": a.score,
            "max_score": a.max_score,
            "percentage": a.percentage,
            "time_taken_seconds": int((a.submitted_at - a.started_at).total_seconds()),
        })
        if len(entries) >= limit:
            break
    return entries


def global_leaderboard(limit=10):
    """Rank users by the average of their best % on each quiz they completed."""
    rows = (
        Attempt.objects.filter(status=Attempt.Status.SUBMITTED)
        .order_by()
        .values("user_id", "user__username", "quiz_id")
        .annotate(best=Max("percentage"))
    )
    per_user, names = defaultdict(list), {}
    for r in rows:
        per_user[r["user_id"]].append(r["best"])
        names[r["user_id"]] = r["user__username"]

    entries = [
        {"username": names[uid], "quizzes_completed": len(bests),
         "average_percentage": _round(sum(bests) / len(bests))}
        for uid, bests in per_user.items()
    ]
    entries.sort(key=lambda e: (-e["average_percentage"], -e["quizzes_completed"], e["username"]))
    entries = entries[:limit]
    for rank, e in enumerate(entries, start=1):
        e["rank"] = rank
    return entries


# -- statistics --

def user_stats(user):
    submitted = Attempt.objects.filter(user=user, status=Attempt.Status.SUBMITTED)
    agg = submitted.aggregate(
        total=Count("id"),
        average=Avg("percentage"),
        best=Max("percentage"),
        passed=Count("id", filter=Q(passed=True)),
        certificates=Count("id", filter=Q(certificate_eligible=True)),
    )
    per_quiz = (
        submitted.order_by()
        .values("quiz_id", "quiz__title")
        .annotate(attempts=Count("id"), best=Max("percentage"), average=Avg("percentage"))
        .order_by("quiz__title")
    )
    return {
        "attempts_submitted": agg["total"],
        "attempts_expired": Attempt.objects.filter(user=user, status=Attempt.Status.EXPIRED).count(),
        "average_percentage": _round(agg["average"]),
        "best_percentage": _round(agg["best"]),
        "attempts_passed": agg["passed"],
        "certificates_earned": agg["certificates"],
        "per_quiz": [
            {"quiz_id": r["quiz_id"], "quiz_title": r["quiz__title"], "attempts": r["attempts"],
             "best_percentage": _round(r["best"]), "average_percentage": _round(r["average"])}
            for r in per_quiz
        ],
    }


def quiz_stats(quiz):
    submitted = Attempt.objects.filter(quiz=quiz, status=Attempt.Status.SUBMITTED)
    agg = submitted.aggregate(
        total=Count("id"),
        participants=Count("user", distinct=True),
        average=Avg("percentage"),
        high=Max("percentage"),
        low=Min("percentage"),
        passed=Count("id", filter=Q(passed=True)),
        certificates=Count("id", filter=Q(certificate_eligible=True)),
    )
    per_question = (
        AttemptAnswer.objects.filter(attempt__quiz=quiz, attempt__status=Attempt.Status.SUBMITTED)
        .order_by()
        .values("question_id", "question__text")
        .annotate(times_asked=Count("id"), correct=Count("id", filter=Q(is_correct=True)))
        .order_by("question_id")
    )
    total = agg["total"]
    return {
        "quiz_id": quiz.id,
        "title": quiz.title,
        "total_attempts": total,
        "unique_participants": agg["participants"],
        "average_percentage": _round(agg["average"]),
        "highest_percentage": _round(agg["high"]),
        "lowest_percentage": _round(agg["low"]),
        "pass_rate": _round(agg["passed"] / total * 100) if total else None,
        "certificates_issued": agg["certificates"],
        "questions": [
            {"question_id": r["question_id"], "text": r["question__text"],
             "times_asked": r["times_asked"],
             "accuracy_percentage": _round(r["correct"] / r["times_asked"] * 100)}
            for r in per_question
        ],
    }