namespace Api.Services
{
    public class LectureService
    {
        public object GetCards(int lectureId, int userId)
        {
            return new { lectureId, userId, cards = new object[0] };
        }
    }
}
