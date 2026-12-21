using Microsoft.AspNetCore.Mvc;

namespace Api.Controllers
{
    [ApiController]
    [Route("api/report")]
    public class ReportsController : ControllerBase
    {
        [HttpGet("granted/{certificateId}")]
        public IActionResult Granted()
        {
            return Ok(new { ok = true });
        }
    }
}
