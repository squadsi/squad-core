import axios from 'axios';

export async function listCourses() {
  const res = await axios.get('/api/courses/');
  return res.data;
}
