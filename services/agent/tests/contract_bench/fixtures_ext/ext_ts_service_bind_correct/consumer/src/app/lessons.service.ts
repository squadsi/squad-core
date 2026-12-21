import { HttpClient } from '@angular/common/http';
import { environment } from '../environments/environment';

export class LessonsService {
  constructor(private http: HttpClient) {}
  get(id: number) {
    return this.http.get(`${environment.lmsApiUrl}/api/lessons/${id}`);
  }
}
