using System.ComponentModel.DataAnnotations;
using Microsoft.AspNetCore.Mvc;

namespace Api.Controllers
{
    public class CreateAnnouncementDto
    {
        [Required]
        public string Title { get; set; }
        [Required]
        public string Body { get; set; }
        public bool Pinned { get; set; }
    }

    [ApiController]
    [Route("api/announcements")]
    public class AnnouncementsController : ControllerBase
    {
        [HttpPost]
        public IActionResult Create([FromBody] CreateAnnouncementDto dto)
        {
            var id = _svc.Create(dto);
            return Ok(new { id });
        }
    }
}
