from django.conf import settings
from django.http import HttpResponseRedirect


def login_redirect(request):
    return HttpResponseRedirect(settings.SSO_LOGIN_URL)
