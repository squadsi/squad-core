using Microsoft.AspNetCore.Mvc;
namespace Web.Areas.Admin.Controllers
{
    [Area("Admin")]
    public class DashboardController : Controller
    {
        public IActionResult Index() => View();
        public async Task<IActionResult> StatsAsync() => View();
    }
}
