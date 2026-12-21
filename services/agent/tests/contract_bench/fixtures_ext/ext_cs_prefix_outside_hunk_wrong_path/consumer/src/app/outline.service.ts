import { HttpClient } from '@angular/common/http';

export class OutlineService {
  constructor(private http: HttpClient) {}
  get(id: number) {
    return this.http.get(`/api/course/${id}/outline`);
  }
}
