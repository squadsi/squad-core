import axios from 'axios';

export async function invite(mail: string) {
  const res = await axios.post('/api/invites', { mail, role: 'student' });
  return res.data;
}
