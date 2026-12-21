import { Component } from '@angular/core';
import { FormBuilder, Validators } from '@angular/forms';
import { Store } from '@ngrx/store';
import { saveCourse } from '../../core/state/course.actions';

@Component({ selector: 'app-new-course', templateUrl: './new-course.component.html' })
export class NewCourseComponent {
  form = this.fb.group({
    name: ['', Validators.required],
    englishName: ['', Validators.required],
    description: [''],
  });

  constructor(private fb: FormBuilder, private store: Store) {}

  submit() {
    this.store.dispatch(saveCourse({ course: this.form.value }));
  }
}
