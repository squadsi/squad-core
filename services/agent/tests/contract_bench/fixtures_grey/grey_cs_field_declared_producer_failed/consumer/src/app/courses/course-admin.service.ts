import { HttpClient } from '@angular/common/http';
import { Injectable } from '@angular/core';
import { environment } from '../../environments/environment';

@Injectable({ providedIn: 'root' })
export class CourseAdminService {
  constructor(private http: HttpClient) {}

  saveCourse(id: number | null, name: string, englishName: string) {
    return this.http.post<{ id: number }>(`${environment.apiUrl}/api/courses/course`, { id, name, englishName });
  }
}
