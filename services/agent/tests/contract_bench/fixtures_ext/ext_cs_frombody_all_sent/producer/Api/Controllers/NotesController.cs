using System.ComponentModel.DataAnnotations;
using Microsoft.AspNetCore.Mvc;

namespace Api.Controllers
{
    public class CreateNoteDto
    {
        [Required]
        public string Title { get; set; }
        public string Body { get; set; }
    }

    [ApiController]
    [Route("api/notes")]
    public class NotesController : ControllerBase
    {
        [HttpPost]
        public IActionResult Create([FromBody] CreateNoteDto dto)
        {
            return Ok(new { id = _svc.Create(dto) });
        }
    }
}
