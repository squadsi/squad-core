import { HttpClient } from '@angular/common/http';
import { environment } from '../environments/environment';

export class BadgesService {
  constructor(private http: HttpClient) {}
  list() {
    return this.http.get(`${environment.forumApiUrl}/api/badges`);
  }
}
