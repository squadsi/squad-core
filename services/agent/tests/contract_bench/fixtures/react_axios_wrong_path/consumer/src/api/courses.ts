import axios from 'axios';

export async function listShortCourses() {
  const res = await axios.get('/api/shortcourses');
  return res.data;
}
