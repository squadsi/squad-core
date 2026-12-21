import express from 'express';
import usersRouter from './routes/users';

const app = express();
app.use(express.json());
app.use('/api/users', usersRouter);
app.use('/api/orders', require('./routes/orders'));

app.get('/health', (req, res) => res.send('ok'));
app.set('trust proxy', true);
const env = app.get('env');

app.listen(3000);
