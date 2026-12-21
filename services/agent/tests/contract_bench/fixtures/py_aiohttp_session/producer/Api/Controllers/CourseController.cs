using Microsoft.AspNetCore.Mvc;

namespace Api.Controllers
{
    [ApiController]
    [Route("api/courses")]
    public class CourseController : ControllerBase
    {
        [HttpPost("{courseId:int}/generated-content")]
        public IActionResult SaveGenerated(int courseId, [FromBody] SaveDto dto)
        {
            return Ok(new { success = true });
        }
    }
}
