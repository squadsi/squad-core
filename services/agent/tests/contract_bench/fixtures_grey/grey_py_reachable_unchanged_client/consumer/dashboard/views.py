from clients import reports_client
from django.http import JsonResponse


def learner_dashboard(request, user_id):
    summary = reports_client.fetch_summary(user_id)
    return JsonResponse({"summary": summary, "user": user_id})
