import { HttpClient } from '@angular/common/http';
import { Injectable } from '@angular/core';
import { environment } from '../../../environments/environment';
import { Course } from '../models/course';

@Injectable({ providedIn: 'root' })
export class CourseService {
  constructor(private http: HttpClient) {}

  save(course: Course, file?: File) {
    const formData = new FormData();
    if (file) {
      formData.append('file', file);
    }
    formData.append('jsonData', JSON.stringify(course));
    return this.http.post<{ id: number }>(environment.apiUrl + '/api/Courses/course', formData);
  }
}
