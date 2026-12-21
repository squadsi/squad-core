import { HttpClient } from '@angular/common/http';

export class GenericService {
  constructor(private http: HttpClient, private config: any) {}
  call(key: string) {
    return this.http.get(this.config.endpoints[key]);
  }
}
