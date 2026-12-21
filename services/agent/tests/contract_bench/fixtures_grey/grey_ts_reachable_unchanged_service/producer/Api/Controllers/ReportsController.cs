using Microsoft.AspNetCore.Mvc;

namespace Api.Controllers
{
    [ApiController]
    [Route("api/report")]
    public class ReportsController : ControllerBase
    {
        [HttpGet("grantedcertificates/{certificateId}")]
        public IActionResult Granted()
        {
            return Ok(new { ok = true });
        }
    }
}
