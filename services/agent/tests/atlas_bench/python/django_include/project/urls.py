from django.contrib import admin
from django.urls import include, path, re_path
from shop import views as shop_views

urlpatterns = [
    path("admin/", admin.site.urls),
    path("api/", include("shop.urls")),
    re_path(r"^legacy/(?P<code>[A-Z]{3})/$", shop_views.legacy),
    path("blog/", include(("blog.urls", "blog"), namespace="blog")),
]
