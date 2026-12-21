using Microsoft.AspNetCore.Mvc;
namespace Api.Controllers.Reports
{
    [ApiController, Route("api/reports")]
    public partial class ReportsController : ControllerBase
    {
        [HttpGet("summary")]
        public IActionResult Summary() => Ok();
    }
}
