using Microsoft.AspNetCore.Mvc;

namespace Api.Controllers
{
    [ApiController]
    [Route("api/v2/reports")]
    public class ReportsController : ControllerBase
    {
        [HttpGet("monthly")]
        public IActionResult Monthly()
        {
            return Ok(_reports.Monthly());
        }
    }
}
