from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.views.decorators.http import require_GET, require_POST

from . import services
from .forms import OrderForm
from .models import Customer, Order
from .services import Reporting


@require_GET
def order_list(request):
    orders = Order.objects.select_related("customer").filter(status="open")
    return JsonResponse({"orders": [o.id for o in orders]})


@require_GET
def order_detail(request, pk):
    order = get_object_or_404(Order, pk=pk)
    items = order.orderitem_set.all()
    return JsonResponse({"items": len(items)})


@require_POST
def create_order(request):
    form = OrderForm(request.POST)
    if form.is_valid():
        form.save()
    return JsonResponse({"ok": True})


@require_POST
def pay_order(request, pk):
    order = Order.objects.get(pk=pk)
    order.mark_paid()
    return JsonResponse({"ok": True})


@require_GET
def customer_orders(request, pk):
    customer = Customer.objects.get(pk=pk)
    return JsonResponse({"count": customer.orders.count()})


@require_POST
def restock(request, pk):
    services.restock(pk, int(request.POST["qty"]))
    return JsonResponse({"ok": True})


@require_GET
def low_stock(request):
    return JsonResponse({"skus": Reporting().low_stock()})


@require_GET
def health(request):
    return JsonResponse({"status": "ok"})
