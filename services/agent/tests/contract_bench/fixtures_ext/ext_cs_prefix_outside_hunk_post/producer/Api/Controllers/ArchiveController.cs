using Microsoft.AspNetCore.Mvc;

namespace Api.Controllers
{
    [ApiController]
    [Route("api/courses")]
    public class ArchiveController : ControllerBase
    {
        [HttpPost("{id:int}/archive")]
        public IActionResult Archive(int id)
        {
            _svc.Archive(id);
            return Ok(new { archived = true });
        }
    }
}
