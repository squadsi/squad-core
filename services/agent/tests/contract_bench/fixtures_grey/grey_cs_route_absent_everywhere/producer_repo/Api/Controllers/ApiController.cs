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

        [HttpGet("mylecturevideo")]
        public IActionResult Video()
        {
            return Ok(new { ok = true });
        }
    }
}
