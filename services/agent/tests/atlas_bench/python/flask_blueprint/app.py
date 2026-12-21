from flask import Flask
from views.auth import bp as auth_bp

app = Flask(__name__)
app.register_blueprint(auth_bp, url_prefix="/auth")


@app.route("/")
def index():
    return "hi"
