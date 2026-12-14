from django.shortcuts import render
from django.shortcuts import get_object_or_404
from rest_framework.decorators import action
from rest_framework import mixins, filters, status, viewsets
from rest_framework.exceptions import APIException, PermissionDenied, ValidationError
from rest_framework.permissions import IsAdminUser, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from .import services
from .models import Question, Quiz, Attempt
from .serializers import QuestionAdminSerializer, QuizSerializer

from .serializers import (
    AttemptDetailSerializer, AttemptInProgressSerializer, AttemptSerializer, 
    CertificateSerializer,
    QuestionAdminSerializer, QuizSerializer, SubmitAnswersSerializer,
)

class QuizLocked(APIException):
    status_code = status.HTTP_409_CONFLICT
    default_detail = "This quiz already has attempts, so it can't be changed this way."

def get_limit(request, default=10, maximum=100):
    try:
        value = int(request.query_params.get("limit", default))
    except ValueError:
        raise ValidationError({"limit": "Must be a number."})
    return max(1, min(value, maximum))

class QuizViewSet(viewsets.ModelViewSet):
    serializer_class = QuizSerializer
    filter_backends = [filters.SearchFilter]
    search_fields = ["title", "description"]

    @action(detail=True, methods=["post"])
    def start(self, request, pk=None):
        quiz = self.get_object()      # participants get 404 for unpublished quizzes
        attempt, created = services.start_attempt(request.user, quiz)
        return Response(AttemptInProgressSerializer(attempt).data,
                        status=201 if created else 200)

    @action(detail=True, methods=["get"])
    def leaderboard(self, request, pk=None):
        quiz = self.get_object()
        entries = services.quiz_leaderboard(quiz, get_limit(request))
        return Response({"quiz": quiz.id, "title": quiz.title, "entries": entries})

    @action(detail=True, methods=["get"])        # admin only (the default branch of get_permissions)
    def stats(self, request, pk=None):
        return Response(services.quiz_stats(self.get_object()))

    def get_permissions(self): 
        if self.action in ("list", "retrieve", "start", "leaderboard"):
            return [IsAuthenticated()]
        return [IsAdminUser()]

    def get_queryset(self):
        qs = Quiz.objects.order_by("-created_at")
        if not self.request.user.is_staff:
            qs = qs.filter(is_published=True)     
        return qs

    def perform_create(self, serializer):
        serializer.save(created_by=self.request.user)

    def perform_destroy(self, instance):
        if instance.attempts.exists():
            raise QuizLocked("This quiz has attempts and can't be deleted. Unpublish it instead.")
        instance.delete()


class QuestionViewSet(viewsets.ModelViewSet):
    serializer_class = QuestionAdminSerializer
    permission_classes = [IsAdminUser]        

    def get_quiz(self):
        return get_object_or_404(Quiz, pk=self.kwargs["quiz_pk"])

    def get_queryset(self):
        return Question.objects.filter(quiz=self.get_quiz()).prefetch_related("options")

    def _check_editable(self):
        if self.get_quiz().attempts.exists():
            raise QuizLocked("This quiz already has attempts, so its questions can't be changed.")

    def perform_create(self, serializer):
        self._check_editable()
        serializer.save(quiz=self.get_quiz())

    def perform_update(self, serializer):
        self._check_editable()
        serializer.save()

    def perform_destroy(self, instance):
        self._check_editable()
        instance.delete()


class AttemptViewSet(mixins.ListModelMixin, mixins.RetrieveModelMixin, viewsets.GenericViewSet):
    permission_classes = [IsAuthenticated]

    def get_serializer_class(self):
        return AttemptDetailSerializer if self.action == "retrieve" else AttemptSerializer

    def get_queryset(self):
        return (Attempt.objects.filter(user=self.request.user)
                .select_related("quiz")
                .prefetch_related("answers__question__options", "answers__selected_option")
                .order_by("-started_at"))

    def retrieve(self, request, *args, **kwargs):
        attempt = self.get_object()
        if attempt.status == Attempt.Status.IN_PROGRESS:
            return Response(AttemptInProgressSerializer(attempt).data)   
        return Response(AttemptDetailSerializer(attempt).data)

    @action(detail=True, methods=["post"])
    def submit(self, request, pk=None):
        attempt = self.get_object()
        serializer = SubmitAnswersSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        services.submit_attempt(attempt, serializer.validated_data["answers"])
        graded = self.get_queryset().get(pk=attempt.pk)                  # reload with answers
        return Response(AttemptDetailSerializer(graded).data)        

    @action(detail=True, methods=["get"])
    def certificate(self, request, pk=None):
        attempt = self.get_object()
        if not attempt.certificate_eligible:
            raise PermissionDenied("This attempt is not eligible for a certificate.")
        return Response(CertificateSerializer(attempt).data)

class GlobalLeaderboardView(APIView):
    def get(self, request):
        return Response(services.global_leaderboard(get_limit(request)))


class MyStatsView(APIView):
    def get(self, request):
        return Response(services.user_stats(request.user)) 
