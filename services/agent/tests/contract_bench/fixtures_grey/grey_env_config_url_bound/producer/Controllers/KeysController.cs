using Microsoft.AspNetCore.Mvc;

namespace Api.Controllers
{
    [ApiController]
    public class KeysController : ControllerBase
    {
        [HttpGet(".well-known/jwks.json")]
        public IActionResult Jwks()
        {
            return Ok(new { ok = true });
        }
    }
}
