import { HttpClient } from '@angular/common/http';
import { Observable } from 'rxjs';

export interface Course { id: number; title: string; }

export class FeaturedService {
  constructor(private http: HttpClient) {}
  featured(): Observable<Course[]> {
    return this.http.get<Course[]>('/api/courses/featured');
  }
}
