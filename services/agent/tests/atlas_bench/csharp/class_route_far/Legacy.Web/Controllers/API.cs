using System;
using Microsoft.AspNetCore.Mvc;

namespace Legacy.Web.Controllers
{
    /// <summary>
    /// Line 0 of a long XML doc comment describing the legacy API surface.
    /// Line 1 of a long XML doc comment describing the legacy API surface.
    /// Line 2 of a long XML doc comment describing the legacy API surface.
    /// Line 3 of a long XML doc comment describing the legacy API surface.
    /// Line 4 of a long XML doc comment describing the legacy API surface.
    /// Line 5 of a long XML doc comment describing the legacy API surface.
    /// Line 6 of a long XML doc comment describing the legacy API surface.
    /// Line 7 of a long XML doc comment describing the legacy API surface.
    /// Line 8 of a long XML doc comment describing the legacy API surface.
    /// Line 9 of a long XML doc comment describing the legacy API surface.
    /// Line 10 of a long XML doc comment describing the legacy API surface.
    /// Line 11 of a long XML doc comment describing the legacy API surface.
    /// Line 12 of a long XML doc comment describing the legacy API surface.
    /// Line 13 of a long XML doc comment describing the legacy API surface.
    /// </summary>
    [Route("v1")]
    [ApiController]
    [Authorize(Roles = "Admin,Teacher")]
    [ProducesResponseType(typeof(ErrorDto), 400)]
    [ProducesResponseType(typeof(ErrorDto), 401)]
    [ProducesResponseType(typeof(ErrorDto), 500)]
    [EnableCors("Default")]
    public class API : ControllerBase
    {
        #region Lectures
        [HttpPost("mylecturecontents")]
        public IActionResult MyLectureContents([FromBody] LectureQuery q)
        {
            if (q == null) { return BadRequest(); }
            return Ok();
        }

        [HttpGet("lectures/{id}")]
        public IActionResult Lecture(long id) { return Ok(); }
        #endregion

        #region Quizzes
        [HttpGet]
        [Route("myquizzinfo")]
        public IActionResult MyQuizzInfo() { return Ok(); }

        [HttpPost, Route("quizz/{id}/submit")]
        public IActionResult SubmitQuizz(int id) { return Ok(); }
        #endregion

        public class LectureQuery { public int Page { get; set; } }

        [HttpDelete("lectures/{id}")]
        public IActionResult DeleteLecture(long id) { return Ok(); }
    }
}
