from .extensions import db
from .models import BlogPost


class PostService:
    def rename(self, post_id, title):
        post = BlogPost.query.get_or_404(post_id)
        post.title = title
        db.session.commit()
        return post
