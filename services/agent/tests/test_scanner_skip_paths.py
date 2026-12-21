"""R4 (2026-07-16) — indexer skip-paths. Vendored/minified/lock trees must be
excluded (that day bower_components/jquery got indexed), and — critically —
legit source paths must NOT false-match (substring matching, so short tokens
like bin/obj/out are banned).
"""
from indexer.scanner import SKIP_PATHS


def _skipped(rel_path: str) -> bool:
    # mirrors the walk predicate (2026-10-29: matched by SHAPE — dir segment /
    # file name / generated marker — not by substring; see indexer/skip_paths.py)
    from indexer.skip_paths import is_skipped
    return is_skipped(rel_path, SKIP_PATHS)


def test_todays_culprit_bower_is_skipped():
    assert _skipped("src/assets/bower_components/jquery/src/effects.js")
    assert _skipped("src/assets/bower_components/jquery/dist/jquery.min.js")


def test_vendored_and_generated_skipped():
    for p in [
        "app/vendor/lib.js",
        "dist/main.js",
        "node_modules/lodash/index.js",
        "web/js/jquery.min.js",
        "web/css/app.min.css",
        "bundle/app.bundle.js",
        "composer.lock",
        "ios/Podfile.lock",
        ".angular/cache/x.js",
        "coverage/lcov.js",
    ]:
        assert _skipped(p), f"expected skip: {p}"


def test_legit_source_not_false_matched():
    # these MUST index (bin/out stay out of SKIP_PATHS; "obj" is a dir-only entry)
    for p in [
        "src/app/about.ts",            # contains 'out' — must NOT skip
        "src/cabin/binaryTree.ts",     # contains 'bin' — must NOT skip
        "src/models/object.ts",        # contains 'obj' — must NOT skip
        "src/admin.js",                # NOT '.min.js'
        "src/components/Button.tsx",
        "src/services/payment.service.ts",
        "src/routes/output.ts",        # contains 'out'
    ]:
        assert not _skipped(p), f"legit path wrongly skipped: {p}"
