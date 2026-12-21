import { HttpClient } from '@angular/common/http';
import { Injectable } from '@angular/core';
import { environment } from '../../../environments/environment';
import { LECTURE_ACTIVITIES_CONTENTS } from '../../shared/constant/endpoints';

@Injectable({ providedIn: 'root' })
export class AccountService {
  constructor(private http: HttpClient) {}

  getLectureContents(lectureId: number) {
    return this.http.post<any>(environment.apiUrl + LECTURE_ACTIVITIES_CONTENTS, { lectureId });
  }
}
