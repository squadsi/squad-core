using Microsoft.AspNetCore.Mvc;

namespace Api.Controllers
{
    [ApiController]
    [Route("api/tracks")]
    public class TracksController : ControllerBase
    {
        [HttpGet]
        public IActionResult List()
        {
            var tracks = _db.Tracks.Select(t => new { t.Id, t.Name }).ToList();
            return Ok(new { success = true, data = tracks });
        }
    }
}
