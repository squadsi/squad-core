import axios from 'axios';

export async function listShortCourses() {
  const res = await axios.post('/api/short-courses', {});
  return res.data;
}
