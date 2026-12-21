import axios from 'axios';

export async function catalog() {
  return (await axios.get('/api/courses/catalog')).data;
}
