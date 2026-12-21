from flask import Flask

from .extensions import db
from .posts import bp


def create_app():
    app = Flask(__name__)
    db.init_app(app)
    app.register_blueprint(bp, url_prefix="/posts")
    return app
