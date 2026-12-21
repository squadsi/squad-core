from django.urls import path

from . import views

urlpatterns = [
    path("orders/", views.order_list),
    path("orders/<int:pk>/", views.order_detail),
    path("orders/new/", views.create_order),
    path("orders/<int:pk>/pay/", views.pay_order),
    path("customers/<int:pk>/orders/", views.customer_orders),
    path("products/<int:pk>/restock/", views.restock),
    path("products/low-stock/", views.low_stock),
    path("health/", views.health),
]
