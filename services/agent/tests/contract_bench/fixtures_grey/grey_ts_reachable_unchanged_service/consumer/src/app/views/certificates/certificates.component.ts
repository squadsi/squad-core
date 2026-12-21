import { Component, OnInit } from '@angular/core';
import { ReportsService } from '../../core/services/reports.service';

@Component({ selector: 'app-certificates', templateUrl: './certificates.component.html' })
export class CertificatesComponent implements OnInit {
  id: any;
  granted: any[] = [];
  grantedEmpty = false;

  constructor(private _report: ReportsService) {}

  ngOnInit(): void {
    this._report.getGrantedCertificates(this.id).subscribe((data: any) => {
      this.granted = Array.isArray(data) ? data : [];
      this.grantedEmpty = this.granted.length === 0;
    });
  }
}
