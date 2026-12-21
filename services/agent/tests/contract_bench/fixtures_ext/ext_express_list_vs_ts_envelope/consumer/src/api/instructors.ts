import axios from 'axios';

export interface ApiResponse<T> { success: boolean; data: T; }
export interface Instructor { id: number; name: string; }

export async function listInstructors(): Promise<Instructor[]> {
  const res = await axios.get<ApiResponse<Instructor[]>>('/api/instructors');
  return res.data.data;
}
