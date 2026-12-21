import express from 'express';
const app = express();
app.get('/spec-only', (r, s) => s.end());
