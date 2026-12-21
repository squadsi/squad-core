using Microsoft.AspNetCore.Mvc;

namespace Api.Controllers
{
    [ApiController]
    [Route("v1")]
    public class LecturesController : ControllerBase
    {
        [HttpGet("nextlecture/{lectureId}")]
        public IActionResult Next()
        {
            return Ok(new { ok = true });
        }
    }
}
