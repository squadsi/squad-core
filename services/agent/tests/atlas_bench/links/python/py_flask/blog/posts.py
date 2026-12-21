from flask import Blueprint, jsonify, request
from sqlalchemy import text

from .extensions import db
from .models import BlogPost
from .service import PostService

bp = Blueprint("posts", __name__)


@bp.route("/", methods=["GET"])
def list_posts():
    return jsonify([p.id for p in BlogPost.query.order_by(BlogPost.id).all()])


@bp.route("/", methods=["POST"])
def create_post():
    post = BlogPost(title=request.json["title"])
    db.session.add(post)
    db.session.commit()
    return jsonify({"id": post.id})


@bp.route("/<int:post_id>", methods=["DELETE"])
def delete_post(post_id):
    post = BlogPost.query.get_or_404(post_id)
    db.session.delete(post)
    db.session.commit()
    db.session.execute(text("UPDATE tags SET hits = hits - 1"))
    return "", 204


@bp.route("/<int:post_id>/title", methods=["PUT"])
def rename(post_id):
    PostService().rename(post_id, request.json["title"])
    return "", 204


@bp.get("/version")
def version():
    return jsonify({"v": 1})
