import { HttpClient } from '@angular/common/http';
import { Injectable } from '@angular/core';
import { environment } from '../../environments/environment';

export const GRANTED_BY_COURSE = '/api/reports/granted-list/{certificateId}';

@Injectable()
export class ReportsService {
  apiUrl = environment.apiUrl;

  constructor(private http: HttpClient) {}

  getGranted(certificateId: string, courseId?: string) {
    const url = this.apiUrl + GRANTED_BY_COURSE.replace('{certificateId}', certificateId);
    const options: any = {};
    if (courseId) {
      options.params = { courseId };
    }
    return this.http.get(url, options);
  }
}
