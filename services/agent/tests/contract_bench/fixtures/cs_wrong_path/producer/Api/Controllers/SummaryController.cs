using Microsoft.AspNetCore.Mvc;

namespace Api.Controllers
{
    [ApiController]
    [Route("api/course")]
    public class SummaryController : ControllerBase
    {
        [HttpGet("{id:int}/overview")]
        public IActionResult Summary(int id)
        {
            var c = _repo.Get(id);
            var courseId = c.Id;
            var title = c.Title;
            return Ok(new { courseId, title });
        }
    }
}
