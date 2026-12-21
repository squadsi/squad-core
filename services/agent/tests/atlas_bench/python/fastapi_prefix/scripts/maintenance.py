from unittest import mock


@mock.patch("os.getcwd")
def run(_m):
    cache = {}
    return cache.get("/not/a/route")
