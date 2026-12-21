import { Router } from 'express';
import { auth } from '../middleware/auth';

const router = Router();

router.get('/', async (req, res) => { res.json([]); });
router.get('/:id', async (req, res) => { res.json({}); });
router.post('/', auth, async (req, res) => { res.status(201).json({}); });
router.route('/:id/avatar')
  .put((req, res) => res.end())
  .delete((req, res) => res.end());
// router.get('/commented', h);

export default router;
