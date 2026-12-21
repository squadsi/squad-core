import { environment } from '../../environments/environment';

const BASE_URL = environment.apiUrl;

export const NEXT_LECTURE = '/v1/next-lessons/{lectureId}';

export const COURSE_ENDPOINTS = {
  certificates: (userId: number) => `${BASE_URL}/v1/mycertificates/${userId}`,
  nextLecture: (lectureId: number) =>
    `${BASE_URL}${NEXT_LECTURE.replace('{lectureId}', String(lectureId))}`,
};
