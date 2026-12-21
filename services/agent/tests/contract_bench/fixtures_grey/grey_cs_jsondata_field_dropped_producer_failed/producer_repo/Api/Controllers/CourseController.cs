using System.Threading.Tasks;
using Api.DTO;
using Api.Services;
using Microsoft.AspNetCore.Http;
using Microsoft.AspNetCore.Mvc;
using Newtonsoft.Json;

namespace Api.Controllers
{
    [ApiController]
    [Route("api/Courses")]
    public class CourseController : Controller
    {
        private readonly CourseService _course;

        public CourseController(CourseService course)
        {
            _course = course;
        }

        [HttpPost("course")]
        public async Task<IActionResult> AddOrModifyCourse([FromForm] IFormFile? file, [FromForm] string jsonData)
        {
            var material = JsonConvert.DeserializeObject<CourseDTO>(jsonData);
            var data = await _course.AddOrModifyCourse(material, file);
            return Ok(new { id = data.Id });
        }
    }
}
