from rest_framework import serializers
from rest_framework.decorators import api_view
from rest_framework.response import Response


class FeedbackSerializer(serializers.Serializer):
    course_id = serializers.IntegerField()
    rating = serializers.IntegerField()
    comment = serializers.CharField(required=False, allow_blank=True)


@api_view(["POST"])
def create_feedback(request):
    ser = FeedbackSerializer(data=request.data)
    ser.is_valid(raise_exception=True)
    obj = ser.save()
    return Response({"id": obj.id}, status=201)
