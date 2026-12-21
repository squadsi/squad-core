import { HttpClient } from '@angular/common/http';

export class AnnouncementsService {
  constructor(private http: HttpClient) {}
  create(title: string, text: string) {
    return this.http.post<{ id: number }>('/api/announcements', { title, text, pinned: false });
  }
}
