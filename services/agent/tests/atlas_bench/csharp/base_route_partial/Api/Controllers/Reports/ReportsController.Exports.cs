using Microsoft.AspNetCore.Mvc;
namespace Api.Controllers.Reports
{
    public partial class ReportsController
    {
        [HttpGet("export/{format}")]
        public IActionResult Export(string format) => Ok();

        [HttpPost("export/schedule")]
        public async Task<IActionResult> ScheduleExportAsync([FromBody] ScheduleDto dto) => Ok();
    }
}
