using Microsoft.AspNetCore.Mvc;
using MAS.Services.Services;

namespace MAS.APII.Controllers
{
    [Route("v1")]
    public class APIController : Controller
    {
        private readonly APIService _api;
        public APIController(APIService api) { _api = api; }

        [HttpPost("mylecture")]
        public IActionResult Mylecture([FromBody] object req)
        {
            return Ok();
        }

        [HttpPost("mylecturevideo")]
        public IActionResult Mylecturevideo([FromBody] object req)
        {
            return Ok();
        }

        [HttpPost("mycourses")]
        public IActionResult Mycourses([FromBody] object req)
        {
            return Ok();
        }

        [HttpPost("mycertificates")]
        public IActionResult Mycertificates([FromBody] object req)
        {
            return Ok();
        }

        [HttpPost("myprofile")]
        public IActionResult Myprofile([FromBody] object req)
        {
            return Ok();
        }

        [HttpPost("mynotifications")]
        public IActionResult Mynotifications([FromBody] object req)
        {
            return Ok();
        }

        [HttpPost("mybadges")]
        public IActionResult Mybadges([FromBody] object req)
        {
            return Ok();
        }

        [HttpPost("myquizzes")]
        public IActionResult Myquizzes([FromBody] object req)
        {
            return Ok();
        }

        [HttpPost("myassignments")]
        public IActionResult Myassignments([FromBody] object req)
        {
            return Ok();
        }

        [HttpPost("mygrades")]
        public IActionResult Mygrades([FromBody] object req)
        {
            return Ok();
        }

        [HttpPost("mycalendar")]
        public IActionResult Mycalendar([FromBody] object req)
        {
            return Ok();
        }

        [HttpPost("mymessages")]
        public IActionResult Mymessages([FromBody] object req)
        {
            return Ok();
        }

        [HttpPost("mylecturecontents")]
        public IActionResult MyLectureContents([FromBody] object req)
        {
            return Ok(new { contents = new object[0] });
        }
    }
}
