import { HttpClient } from '@angular/common/http';
import { environment } from '../environments/environment';

export class InvoicesService {
  constructor(private http: HttpClient) {}
  get(id: number) {
    return this.http.get(`${environment.paymentsApiUrl}/api/invoices/${id}`);
  }
}
