import { HttpClient } from '@angular/common/http';
import { Injectable } from '@angular/core';
import { environment } from '../../../environments/environment';

@Injectable()
export class ReportsService {
  apiUrl = environment.apiUrl;

  constructor(private http: HttpClient) {}

  getTotalCourses() {
    return this.http.get(this.apiUrl + '/api/report/totalcourses');
  }

  getGrantedCertificates(certificateId) {
    return this.http.get(this.apiUrl + '/api/report/grantedcertificates/' + certificateId);
  }
}
