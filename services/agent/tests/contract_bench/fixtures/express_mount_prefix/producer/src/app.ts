import express from 'express';
import coursesRouter from './routes/courses';

const app = express();
app.use('/api', coursesRouter);
export default app;
