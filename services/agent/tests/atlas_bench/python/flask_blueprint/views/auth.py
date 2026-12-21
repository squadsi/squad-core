from flask import Blueprint

bp = Blueprint("auth", __name__, url_prefix="/ignored")


@bp.route("/login", methods=["GET", "POST"])
def login():
    return ""


@bp.post("/logout")
def logout():
    return ""
