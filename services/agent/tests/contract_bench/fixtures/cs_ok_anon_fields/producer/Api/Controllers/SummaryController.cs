using Microsoft.AspNetCore.Mvc;

namespace Api.Controllers
{
    [ApiController]
    [Route("api/courses")]
    public class SummaryController : ControllerBase
    {
        [HttpGet("{id:int}/summary")]
        public IActionResult Summary(int id)
        {
            var c = _repo.Get(id);
            var courseId = c.Id;
            var title = c.Title;
            return Ok(new { courseId = c.Id, title = c.Title });
        }
    }
}
