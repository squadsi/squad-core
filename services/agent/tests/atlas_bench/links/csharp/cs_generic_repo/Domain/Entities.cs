namespace Crm.Domain
{
    public abstract class BaseEntity { public Guid Id { get; set; } }
    public class Customer : BaseEntity { public string Name { get; set; } public ICollection<Invoice> Invoices { get; set; } }
    public class Invoice : BaseEntity { public decimal Amount { get; set; } public Guid CustomerId { get; set; } }
    public class Note : BaseEntity { public string Text { get; set; } }
}
