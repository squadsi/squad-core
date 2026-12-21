using Microsoft.AspNetCore.Mvc;

namespace Api.Controllers
{
    [ApiController]
    [Route("api/courses")]
    public class OutlineController : ControllerBase
    {
        [HttpGet("{id:int}/outline")]
        public IActionResult Outline(int id)
        {
            var o = _repo.Outline(id);
            return Ok(o);
        }
    }
}
