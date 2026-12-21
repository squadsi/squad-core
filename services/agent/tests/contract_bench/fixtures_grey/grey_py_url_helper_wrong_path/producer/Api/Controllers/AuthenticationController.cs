using Microsoft.AspNetCore.Mvc;

namespace Api.Controllers
{
    [ApiController]
    [Route("api/Authentication")]
    public class AuthenticationController : ControllerBase
    {
        [HttpPost("service-token")]
        public IActionResult ServiceToken()
        {
            return Ok(new { ok = true });
        }
    }
}
