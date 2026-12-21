using MAS.Services.DTO.user;

namespace MAS.Services.Services
{
    public class APIService
    {
        public UserActivityDto MapActivity(dynamic a)
        {
            return new UserActivityDto { Type = a.Type, Title = a.Title, CaseStudy = a.CaseStudy };
        }
    }
}
