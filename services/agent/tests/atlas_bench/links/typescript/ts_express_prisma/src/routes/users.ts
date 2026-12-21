import { Router } from "express";
import { listUsers, createUser } from "../controllers/users.controller";
import userController from "../controllers/user-admin.controller";
import { asyncHandler } from "../lib/async";
import { prisma } from "../lib/prisma";

const router = Router();

router.get("/", listUsers);
router.post("/", asyncHandler(createUser));
router.get("/:id/posts", async (req, res) => {
  const posts = await prisma.post.findMany({ where: { authorId: Number(req.params.id) } });
  res.json(posts);
});
router.delete("/:id", userController.remove);

export default router;
