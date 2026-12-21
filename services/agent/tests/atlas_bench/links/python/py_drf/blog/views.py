from django.db import connection
from rest_framework import generics, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.views import APIView

from .models import Article, AuditEntry, Comment
from .serializers import ArticleSerializer, CommentSerializer


class ArticleViewSet(viewsets.ModelViewSet):
    queryset = Article.objects.all()
    serializer_class = ArticleSerializer

    def perform_create(self, serializer):
        serializer.save()
        AuditEntry.objects.create(action="article.create")

    @action(detail=True, methods=["post"])
    def publish(self, request, pk=None):
        article = self.get_object()
        article.published = True
        article.save()
        return Response({"ok": True})


class CommentList(generics.ListCreateAPIView):
    serializer_class = CommentSerializer

    def get_queryset(self):
        return Comment.objects.filter(article_id=self.kwargs["pk"])


class StatsView(APIView):
    def get(self, request):
        with connection.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM blog_comment c JOIN blog_article a ON a.id = c.article_id")
            n = cur.fetchone()[0]
        return Response({"articles": Article.objects.count(), "comments": n})


class PingView(APIView):
    def get(self, request):
        return Response({"pong": True})
