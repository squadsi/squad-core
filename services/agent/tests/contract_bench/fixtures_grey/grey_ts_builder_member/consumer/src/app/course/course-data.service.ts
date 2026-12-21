import { HttpClient } from '@angular/common/http';
import { Injectable } from '@angular/core';
import { COURSE_ENDPOINTS } from './course-endpoints.const';

@Injectable({ providedIn: 'root' })
export class CourseDataService {
  constructor(private http: HttpClient) {}

  nextLecture(id: number) {
    return this.http.get<{ nextId: number }>(COURSE_ENDPOINTS.nextLecture(id));
  }
}
