from rest_framework import mixins, viewsets
from rest_framework.decorators import action, api_view


class UserViewSet(viewsets.ModelViewSet):
    lookup_field = "uuid"

    @action(detail=True, methods=["post"], url_path="set-password")
    def set_password(self, request, uuid=None):
        return None

    @action(detail=False)
    def recent(self, request):
        return None


class TagViewSet(mixins.ListModelMixin, mixins.RetrieveModelMixin, viewsets.GenericViewSet):
    pass


@api_view(["GET"])
def health(request):
    return None
