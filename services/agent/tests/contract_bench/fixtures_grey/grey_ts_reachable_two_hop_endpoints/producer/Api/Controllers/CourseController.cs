using Microsoft.AspNetCore.Mvc;

namespace Api.Controllers
{
    [ApiController]
    [Route("api/courses")]
    public class CourseController : ControllerBase
    {
        [HttpGet("all")]
        public IActionResult All()
        {
            return Ok(new { ok = true });
        }
    }
}
