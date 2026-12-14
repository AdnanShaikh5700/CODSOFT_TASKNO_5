from django.urls import path
from rest_framework.routers import DefaultRouter

from .views import AttemptViewSet ,QuestionViewSet, QuizViewSet, GlobalLeaderboardView, MyStatsView

router = DefaultRouter()
router.register("quizzes", QuizViewSet, basename="quiz")
router.register("attempts", AttemptViewSet, basename="attempt")

urlpatterns = [
    path("quizzes/<int:quiz_pk>/questions/",
         QuestionViewSet.as_view({"get": "list", "post": "create"})),
         
    path("quizzes/<int:quiz_pk>/questions/<int:pk>/",
         QuestionViewSet.as_view({"get": "retrieve", "put": "update",
                                  "patch": "partial_update", "delete": "destroy"})),

    path("leaderboard/", GlobalLeaderboardView.as_view()),
    path("stats/me/", MyStatsView.as_view()),                             
] + router.urls