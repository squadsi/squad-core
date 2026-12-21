using Microsoft.AspNetCore.Mvc;

namespace Api.Controllers
{
    [ApiController]
    [Route("v1")]
    public class ApiController : ControllerBase
    {
        [HttpPost("exportpdf")]
        public IActionResult ExportPdf()
        {
            return Ok(new { ok = true });
        }
    }
}
