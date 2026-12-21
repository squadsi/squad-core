using Microsoft.AspNetCore.Mvc;

namespace Api.Controllers
{
    [ApiController]
    [Route("v1")]
    public class ApiController : ControllerBase
    {
        [HttpGet("courses")]
        public IActionResult Courses()
        {
            return Ok(new { ok = true });
        }

        [HttpPost("mylecturecards")]
        public IActionResult LectureCards()
        {
            return Ok(new { ok = true });
        }
    }
}
