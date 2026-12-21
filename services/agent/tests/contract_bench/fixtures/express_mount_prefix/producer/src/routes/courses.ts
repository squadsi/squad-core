import { Router } from 'express';

const router = Router();
router.get('/short-courses', async (req, res) => {
  res.json([]);
});
export default router;
