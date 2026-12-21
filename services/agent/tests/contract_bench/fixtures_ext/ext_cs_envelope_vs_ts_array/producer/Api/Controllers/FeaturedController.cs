using Microsoft.AspNetCore.Mvc;

namespace Api.Controllers
{
    [ApiController]
    [Route("api/courses")]
    public class FeaturedController : ControllerBase
    {
        [HttpGet("featured")]
        public IActionResult Featured()
        {
            var items = _db.Courses.Where(c => c.Featured).Select(c => new { c.Id, c.Title }).ToList();
            return Ok(new { success = true, data = items });
        }
    }
}
