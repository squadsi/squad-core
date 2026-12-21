from django.urls import include, path

from . import views

order_patterns = [
    path("", views.orders),
    path("<uuid:id>/cancel/", views.cancel_order),
]

urlpatterns = [
    path("items/", views.item_list, name="items"),
    path("items/<int:pk>/", views.ItemDetail.as_view()),
    path("orders/", include(order_patterns)),
]
