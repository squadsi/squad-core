import { HttpClient } from '@angular/common/http';

export interface ApiResponse<T> { success: boolean; data: T; }
export interface Track { id: number; name: string; }

export class TracksService {
  constructor(private http: HttpClient) {}
  list() {
    return this.http.get<ApiResponse<Track[]>>('/api/tracks');
  }
}
