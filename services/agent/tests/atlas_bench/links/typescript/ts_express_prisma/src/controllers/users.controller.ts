import { Request, Response } from "express";
import { prisma } from "../lib/prisma";

export async function listUsers(req: Request, res: Response) {
  const users = await prisma.user.findMany({ take: 50 });
  res.json(users);
}

export const createUser = async (req: Request, res: Response) => {
  const user = await prisma.user.create({ data: req.body });
  res.status(201).json(user);
};
