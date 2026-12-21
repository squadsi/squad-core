import { HttpClient } from '@angular/common/http';

export class NotesService {
  constructor(private http: HttpClient) {}
  create(title: string, body: string) {
    return this.http.post('/api/notes', { title, body });
  }
}
