from django.http import JsonResponse
from django.views import View
from django.views.decorators.http import require_http_methods, require_POST


@require_http_methods(["GET", "POST"])
def item_list(request):
    return JsonResponse({})


class ItemDetail(View):
    def get(self, request, pk):
        return JsonResponse({})

    def delete(self, request, pk):
        return JsonResponse({})


def orders(request):
    return JsonResponse({})


@require_POST
def cancel_order(request, id):
    return JsonResponse({})


def legacy(request, code):
    return JsonResponse({})
