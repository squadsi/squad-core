import { HttpClient } from '@angular/common/http';

export class ReportsService {
  constructor(private http: HttpClient) {}
  monthly() {
    return this.http.get('/api/v2/reports/monthly');
  }
}
