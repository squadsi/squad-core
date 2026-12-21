namespace Reports.Controllers
{
    [ApiController]
    [Route("api/reports")]
    public class ReportsController : ControllerBase
    {
        private readonly IReportRepository _repo;
        private readonly ReportsDb _db;

        public ReportsController(IReportRepository repo, ReportsDb db)
        {
            _repo = repo;
            _db = db;
        }

        [HttpGet("{year}")]
        public async Task<IActionResult> Monthly(int year) => Ok(await _repo.Monthly(year));

        [HttpPost("{id}/archive")]
        public async Task<IActionResult> Archive(int id)
        {
            await _repo.Archive(id);
            return NoContent();
        }

        [HttpDelete("cache")]
        public async Task<IActionResult> Purge() => Ok(await _repo.Purge());

        [HttpGet("top")]
        public IActionResult Top()
        {
            var rows = _db.Kpis.FromSqlRaw("SELECT * FROM kpi_snapshots WHERE rank <= 10").ToList();
            _db.Database.ExecuteSqlRaw("UPDATE kpi_views SET hits = hits + 1");
            return Ok(rows);
        }
    }

    public class ReportsDb : DbContext
    {
        public DbSet<Kpi> Kpis { get; set; }
    }

    [Table("kpi_snapshots")]
    public class Kpi { public int Id { get; set; } }
}
