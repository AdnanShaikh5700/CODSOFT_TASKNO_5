from django.db import transaction
from rest_framework import serializers
from .models import Attempt, AttemptAnswer, Option, Question, Quiz


class QuizSerializer(serializers.ModelSerializer):
    question_count = serializers.SerializerMethodField()

    class Meta:
        model = Quiz
        fields = [
            "id", "title", "description", "is_published", "duration_minutes",
            "negative_marking", "random_question_count",
            "pass_percentage", "certificate_percentage",
            "question_count", "created_at",
        ]
        read_only_fields = ["id", "question_count", "created_at"]

    def get_question_count(self, obj):
        return obj.questions.count()

    def validate_negative_marking(self, value):
        if not 0 <= value <= 1:
            raise serializers.ValidationError("Must be between 0 and 1.")
        return value

    def validate_duration_minutes(self, value):
        if value is not None and value < 1:
            raise serializers.ValidationError("Must be at least 1 minute.")
        return value

    def validate(self, attrs):
        # can't publish a quiz that has no questions
        if attrs.get("is_published"):
            if not (self.instance and self.instance.questions.exists()):
                raise serializers.ValidationError(
                    {"is_published": "Add at least one question before publishing."}
                )
        return attrs


class OptionAdminSerializer(serializers.ModelSerializer):
    class Meta:
        model = Option
        fields = ["id", "text", "is_correct"]
        read_only_fields = ["id"]


class QuestionAdminSerializer(serializers.ModelSerializer):
    options = OptionAdminSerializer(many=True)   # nested: options are sent with the question

    class Meta:
        model = Question
        fields = ["id", "text", "marks", "options"]
        read_only_fields = ["id"]

    def validate_marks(self, value):
        if value < 1:
            raise serializers.ValidationError("Marks must be at least 1.")
        return value

    def validate_options(self, options):
        if len(options) < 2:
            raise serializers.ValidationError("A question needs at least 2 options.")
        if sum(1 for o in options if o["is_correct"]) != 1:
            raise serializers.ValidationError("Exactly one option must be correct.")
        texts = [o["text"].strip().lower() for o in options]
        if len(set(texts)) != len(texts):
            raise serializers.ValidationError("Option texts must be unique.")
        return options

    @transaction.atomic
    def create(self, validated_data):
        options = validated_data.pop("options")
        question = Question.objects.create(**validated_data)
        Option.objects.bulk_create([Option(question=question, **o) for o in options])
        return question

    @transaction.atomic
    def update(self, instance, validated_data):
        options = validated_data.pop("options", None)
        for field, value in validated_data.items():
            setattr(instance, field, value)
        instance.save()
        if options is not None:            # replace all options
            instance.options.all().delete()
            Option.objects.bulk_create([Option(question=instance, **o) for o in options])
        return instance

class OptionPublicSerializer(serializers.ModelSerializer):
    class Meta:
        model = Option
        fields = ["id", "text"]


class AttemptQuestionSerializer(serializers.ModelSerializer):
    options = OptionPublicSerializer(many=True, read_only=True)

    class Meta:
        model = Question
        fields = ["id", "text", "marks", "options"]


class AttemptInProgressSerializer(serializers.ModelSerializer):
    quiz_title = serializers.CharField(source="quiz.title", read_only=True)
    deadline = serializers.DateTimeField(source="expires_at", read_only=True)
    questions = serializers.SerializerMethodField()

    class Meta:
        model = Attempt
        fields = ["id", "quiz", "quiz_title", "status", "started_at",
                  "deadline", "max_score", "questions"]

    def get_questions(self, attempt):
        by_id = {
            q.id: q
            for q in Question.objects.filter(id__in=attempt.question_ids).prefetch_related("options")
        }
        ordered = [by_id[i] for i in attempt.question_ids if i in by_id]
        return AttemptQuestionSerializer(ordered, many=True).data


# -- submitting --
class AnswerInputSerializer(serializers.Serializer):
    question = serializers.IntegerField(min_value=1)
    option = serializers.IntegerField(min_value=1, allow_null=True, required=False, default=None)


class SubmitAnswersSerializer(serializers.Serializer):
    answers = AnswerInputSerializer(many=True, allow_empty=True)


# -- results --
class AttemptSerializer(serializers.ModelSerializer):
    quiz_title = serializers.CharField(source="quiz.title", read_only=True)

    class Meta:
        model = Attempt
        fields = ["id", "quiz", "quiz_title", "status", "started_at", "submitted_at",
                  "score", "max_score", "percentage", "passed", "certificate_eligible"]


class AttemptAnswerSerializer(serializers.ModelSerializer):
    question_text = serializers.CharField(source="question.text", read_only=True)
    selected_option_text = serializers.CharField(source="selected_option.text", read_only=True, default=None)
    correct_option = serializers.SerializerMethodField()

    class Meta:
        model = AttemptAnswer
        fields = ["question", "question_text", "selected_option", "selected_option_text",
                  "correct_option", "is_correct", "marks_awarded"]

    def get_correct_option(self, obj):
        option = next((o for o in obj.question.options.all() if o.is_correct), None)
        return {"id": option.id, "text": option.text} if option else None


class AttemptDetailSerializer(AttemptSerializer):
    answers = AttemptAnswerSerializer(many=True, read_only=True)

    class Meta(AttemptSerializer.Meta):
        fields = AttemptSerializer.Meta.fields + ["answers"]

class CertificateSerializer(serializers.ModelSerializer):
    holder = serializers.SerializerMethodField()
    quiz_title = serializers.CharField(source="quiz.title", read_only=True)
    issued_on = serializers.DateTimeField(source="submitted_at", read_only=True)

    class Meta:
        model = Attempt
        fields = ["certificate_id", "holder", "quiz_title", "score", "max_score", "percentage", "issued_on"]

    def get_holder(self, obj):
        return obj.user.get_full_name() or obj.user.username        