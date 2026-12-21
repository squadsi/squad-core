export async function loadShortCourses() {
  const res = await fetch('/api/short-courses');
  return res.json();
}
