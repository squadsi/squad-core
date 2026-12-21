"""C# endpoint dead-marking (Phase B, 2026-06-28).

A retired endpoint — `[Obsolete]` on the method or the controller, or a
`// superseded by` marker — is tagged `attrs.dead=True` so grounding
(producer_routes_for) excludes it as live evidence and can't resurrect the
dual-path / 404 drift the contract work fixes.
"""
from __future__ import annotations

from atlas.extractors.csharp import extract


def _endpoints(src: str) -> dict:
    return {
        n["attrs"]["path"]: n["attrs"]
        for n in extract("CoursesController.cs", src)
        if n.get("kind") == "endpoint"
    }


def test_method_level_obsolete_marks_dead():
    src = """
[ApiController]
[Route("api/v1/[controller]")]
public class CoursesController : ControllerBase
{
    [HttpGet("filterCourses")]
    public IActionResult FilterCourses() { return Ok(); }

    [Obsolete("superseded by FilterCourses")]
    [HttpPost("filterCoursesOld")]
    public IActionResult FilterCoursesOld() { return Ok(); }
}
"""
    eps = _endpoints(src)
    live = [p for p, a in eps.items() if "filterCourses" in p and "Old" not in p]
    deadp = [p for p, a in eps.items() if "Old" in p]
    assert live and eps[live[0]]["dead"] is False
    assert deadp and eps[deadp[0]]["dead"] is True


def test_class_level_obsolete_marks_all_endpoints_dead():
    src = """
[Obsolete]
[Route("api/legacy")]
public class LegacyController : ControllerBase
{
    [HttpGet("x")]
    public IActionResult X() { return Ok(); }
}
"""
    eps = _endpoints(src)
    assert eps, "expected at least one endpoint"
    assert all(a["dead"] is True for a in eps.values())


def test_superseded_comment_marks_dead():
    src = """
[Route("api/v1/[controller]")]
public class ReportsController : ControllerBase
{
    // superseded by /api/v1/analytics
    [HttpGet("reports")]
    public IActionResult Reports() { return Ok(); }
}
"""
    eps = _endpoints(src)
    assert eps and all(a["dead"] is True for a in eps.values())


def test_normal_endpoint_is_not_dead():
    src = """
[Route("api/v1/[controller]")]
public class OrdersController : ControllerBase
{
    [HttpGet("orders")]
    public IActionResult Orders() { return Ok(); }
}
"""
    eps = _endpoints(src)
    assert eps and all(a["dead"] is False for a in eps.values())


def test_producer_routes_for_skips_dead():
    """Source-pin: producer_routes_for excludes dead routes from grounding."""
    import inspect

    from atlas import db
    src = inspect.getsource(db.producer_routes_for)
    assert 'attrs.get("dead")' in src and "continue" in src
