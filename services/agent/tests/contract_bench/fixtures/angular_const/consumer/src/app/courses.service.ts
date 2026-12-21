import { HttpClient } from '@angular/common/http';
import { environment } from '../environments/environment';
import { API } from './api.constants';

export class CoursesService {
  constructor(private http: HttpClient) {}
  list() {
    return this.http.get<any[]>(`${environment.apiUrl}${API.SHORT_COURSES}`);
  }
}
