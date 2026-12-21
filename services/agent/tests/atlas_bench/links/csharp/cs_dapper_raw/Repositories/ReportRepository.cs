using Dapper;
using System.Data;

namespace Reports.Repositories
{
    public interface IReportRepository
    {
        Task<IEnumerable<ReportRow>> Monthly(int year);
        Task Archive(int id);
        Task<int> Purge();
    }

    public class ReportRepository : IReportRepository
    {
        private const string PurgeSql = "DELETE FROM report_cache WHERE created_at < now()";
        private readonly IDbConnection _conn;

        public ReportRepository(IDbConnection conn) { _conn = conn; }

        public Task<IEnumerable<ReportRow>> Monthly(int year)
        {
            const string sql = @"SELECT r.id, r.total, u.name
                                 FROM dbo.[Reports] r
                                 INNER JOIN Users u ON u.id = r.user_id
                                 WHERE r.year = @year";
            return _conn.QueryAsync<ReportRow>(sql, new { year });
        }

        public Task Archive(int id)
        {
            return _conn.ExecuteAsync("UPDATE Reports SET archived = 1 WHERE id = @id; " +
                                      "INSERT INTO report_audit (report_id) VALUES (@id)", new { id });
        }

        public Task<int> Purge() => _conn.ExecuteAsync(PurgeSql);
    }
}
