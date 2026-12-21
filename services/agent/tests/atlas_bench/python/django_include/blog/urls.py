from django.urls import path

from . import views

urlpatterns = [path("", views.index)]
urlpatterns += [path("<slug:slug>/", views.post)]
