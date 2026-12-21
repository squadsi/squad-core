import { Component, OnInit, inject, signal } from '@angular/core';
import { UsersApiService } from '../users-api.service';

@Component({ selector: 'app-bulk-enroll', template: '' })
export class BulkEnrollComponent implements OnInit {
  private readonly usersApi = inject(UsersApiService);
  readonly courses = signal<any[]>([]);

  ngOnInit(): void {
    this.usersApi.getAllCourses().subscribe({
      next: courses => this.courses.set(courses),
    });
  }
}
