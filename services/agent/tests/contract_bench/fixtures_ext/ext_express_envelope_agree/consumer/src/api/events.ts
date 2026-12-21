import axios from 'axios';

type Envelope<T> = { success: boolean; data: T };
interface EventItem { id: number; title: string; }

export async function events() {
  const res = await axios.get<Envelope<EventItem[]>>('/api/events');
  return res.data.data;
}
