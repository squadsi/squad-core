using Microsoft.AspNetCore.Mvc;
using Microsoft.EntityFrameworkCore;
using Shop.Data;
using Shop.Models;

namespace Shop.Controllers
{
    [ApiController]
    [Route("api/users")]
    public class UsersController : ControllerBase
    {
        private readonly AppDbContext _db;
        private readonly ILogger<UsersController> _logger;

        public UsersController(AppDbContext db, ILogger<UsersController> logger)
        {
            _db = db;
            _logger = logger;
        }

        [HttpGet]
        public async Task<IActionResult> List()
        {
            _logger.LogInformation("listing users");
            var users = await _db.Users.AsNoTracking().OrderBy(u => u.Name).ToListAsync();
            return Ok(users);
        }

        [HttpGet("{id}")]
        public async Task<IActionResult> Get(int id)
        {
            var user = await _db.Users.Include(u => u.Orders).FirstOrDefaultAsync(u => u.Id == id);
            if (user == null) return NotFound();
            return Ok(user);
        }

        [HttpPost]
        public async Task<IActionResult> Create([FromBody] User user)
        {
            _db.Users.Add(user);
            _db.AuditLogs.Add(new AuditLog { Message = "created" });
            await _db.SaveChangesAsync();
            return Ok(user);
        }

        [HttpPut("{id}")]
        public async Task<IActionResult> Rename(int id, [FromBody] string name)
        {
            var user = await _db.Users.FirstOrDefaultAsync(u => u.Id == id);
            user.Name = name;
            await _db.SaveChangesAsync();
            return NoContent();
        }

        [HttpDelete("{id}")]
        public async Task<IActionResult> Delete(int id)
        {
            var user = await _db.Users.FindAsync(id);
            _db.Remove(user);
            await _db.SaveChangesAsync();
            return NoContent();
        }

        [HttpGet("{id}/orders/count")]
        public IActionResult CountOrders(int id) => Ok(_db.Orders.Count(o => o.UserId == id));

        [HttpGet("ping")]
        public IActionResult Ping()
        {
            _logger.LogInformation("ping");
            return Ok("pong");
        }
    }
}
