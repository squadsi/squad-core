import { HttpClient } from '@angular/common/http';
import { Injectable } from '@angular/core';
import { environment } from '../../environments/environment';
import { LECTURE_CARDS } from './lecture-cards.const';

@Injectable({ providedIn: 'root' })
export class AccountService {
  apiUrl = environment.apiUrl;

  constructor(private http: HttpClient) {}

  lectureCards(attrs: any) {
    return this.http.post<any>(this.apiUrl + LECTURE_CARDS, attrs);
  }
}
