using Microsoft.AspNetCore.Mvc;

namespace Api.Controllers
{
    [ApiController]
    [Route("v1/payments")]
    public class PaymentsSyncController : ControllerBase
    {
        [HttpPost("sync")]
        public IActionResult Sync()
        {
            return Ok(new { ok = true });
        }
    }
}
