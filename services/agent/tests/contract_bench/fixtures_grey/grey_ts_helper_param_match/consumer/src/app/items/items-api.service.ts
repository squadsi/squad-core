import { HttpClient } from '@angular/common/http';
import { Injectable } from '@angular/core';
import { environment } from '../../environments/environment';
import { ITEM_UPDATE, withItemId } from './items.endpoints';

@Injectable({ providedIn: 'root' })
export class ItemsApiService {
  private readonly base = environment.apiUrl;

  constructor(private http: HttpClient) {}

  update(id: string, payload: unknown) {
    return this.http.patch(
      `${this.base}${withItemId(ITEM_UPDATE, id)}`,
      payload,
    );
  }
}
