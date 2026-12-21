import { Router } from 'express';
import { z } from 'zod';

const router = Router();
const InviteBody = z.object({
  email: z.string().email(),
  role: z.string().optional(),
});

router.post('/api/invites', async (req, res) => {
  const body = InviteBody.parse(req.body);
  const invite = await invites.create(body);
  res.status(201).json({ id: invite.id });
});

export default router;
