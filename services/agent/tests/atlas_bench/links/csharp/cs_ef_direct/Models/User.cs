using System.Collections.Generic;
using System.ComponentModel.DataAnnotations.Schema;

namespace Shop.Models
{
    [Table("tbl_users")]
    public class User
    {
        public int Id { get; set; }
        public string Name { get; set; }
        public virtual ICollection<Order> Orders { get; set; }
    }

    public class Order
    {
        public int Id { get; set; }
        public int UserId { get; set; }
        public decimal Total { get; set; }
        public User User { get; set; }
    }

    public class AuditLog
    {
        public int Id { get; set; }
        public string Message { get; set; }
    }
}
