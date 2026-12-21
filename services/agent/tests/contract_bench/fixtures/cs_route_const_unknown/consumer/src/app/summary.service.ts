import { HttpClient } from '@angular/common/http';

export interface CourseSummaryResponse {
  courseId: number;
  title: string;
}

export class SummaryService {
  constructor(private http: HttpClient) {}
  get(id: number) {
    return this.http.get<CourseSummaryResponse>(`/api/courses/${id}/summary`);
  }
}
