import { HttpClient } from '@angular/common/http';

export class ArchiveService {
  constructor(private http: HttpClient) {}
  archive(id: number) {
    return this.http.post(`/api/courses/${id}/archive`, {});
  }
}
