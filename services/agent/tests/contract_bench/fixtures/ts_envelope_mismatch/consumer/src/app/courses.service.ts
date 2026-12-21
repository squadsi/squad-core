import { HttpClient } from '@angular/common/http';
import { environment } from '../environments/environment';

export class CoursesService {
  constructor(private http: HttpClient) {}
  list() {
    return this.http.get<any[]>(`${environment.apiUrl}/api/short-courses`);
  }
}
