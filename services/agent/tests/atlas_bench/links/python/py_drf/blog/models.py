from django.contrib.auth.models import User
from django.db import models


class Article(models.Model):
    author = models.ForeignKey(User, on_delete=models.CASCADE)
    title = models.CharField(max_length=200)
    published = models.BooleanField(default=False)


class Comment(models.Model):
    article = models.ForeignKey(Article, related_name="comments", on_delete=models.CASCADE)
    body = models.TextField()


class AuditEntry(models.Model):
    action = models.CharField(max_length=40)

    class Meta:
        db_table = "audit_log"
