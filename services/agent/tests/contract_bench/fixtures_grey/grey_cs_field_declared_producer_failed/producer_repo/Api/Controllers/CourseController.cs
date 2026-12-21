using Api.DTOs;
using Api.Services;
using Microsoft.AspNetCore.Mvc;

namespace Api.Controllers
{
    [ApiController]
    [Route("api/courses")]
    public class CourseController : ControllerBase
    {
        private readonly CourseService _service;

        public CourseController(CourseService service)
        {
            _service = service;
        }

        [HttpPost("course")]
        public IActionResult AddOrModifyCourse([FromBody] CourseDTO dto)
        {
            var saved = _service.AddOrModifyCourse(dto);
            return Ok(new { id = saved.Id, name = saved.Name });
        }
    }
}
