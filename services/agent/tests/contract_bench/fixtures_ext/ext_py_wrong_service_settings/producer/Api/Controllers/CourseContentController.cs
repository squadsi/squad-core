using Microsoft.AspNetCore.Mvc;

namespace Api.Controllers
{
    [ApiController]
    [Route("api/courses")]
    public class CourseContentController : ControllerBase
    {
        [HttpPost("{courseId:int}/generated-content")]
        public IActionResult Save(int courseId, [FromBody] GeneratedContentDto dto)
        {
            _svc.Save(courseId, dto);
            return Ok(new { courseId });
        }
    }

    public class GeneratedContentDto
    {
        public string Description { get; set; }
    }
}
