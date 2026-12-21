import { HttpClient } from '@angular/common/http';
import { Injectable, inject } from '@angular/core';
import { map } from 'rxjs';
import { environment } from '../../../environments/environment';
import { GET_ALL_COURSES, SEARCH_USERS } from './users.endpoints';

@Injectable({ providedIn: 'root' })
export class UsersApiService {
  private readonly http = inject(HttpClient);
  private readonly base = environment.apiUrl;

  searchUsers(q: string) {
    return this.http.get(`${this.base}${SEARCH_USERS}`, { params: { q } });
  }

  getAllCourses() {
    return this.http.get<unknown>(`${this.base}${GET_ALL_COURSES}`).pipe(map(res => res as any[]));
  }
}
