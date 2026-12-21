import { prisma } from "../lib/prisma";

class UserService {
  async removeUser(id: number) {
    await prisma.$transaction([
      prisma.post.deleteMany({ where: { authorId: id } }),
      prisma.user.delete({ where: { id } }),
    ]);
  }
}

export const userService = new UserService();
